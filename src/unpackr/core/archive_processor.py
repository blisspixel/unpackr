"""
Archive processing for Unpackr.
Handles RAR extraction and PAR2 repair operations.
"""

import logging
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from unpackr.core.config import ConfigSource
from unpackr.core.junk_rules import dangerous_extensions
from unpackr.core.par2_index import (
    Par2FolderAnalysis,
    Par2SetInfo,
    inspect_par2_folder,
    read_sfv_files,
    set_key_for_archive_member,
)
from unpackr.core.remover import Remover, is_internal
from unpackr.core.safety_invariants import InvariantEnforcer
from unpackr.core.tool_evidence import EndReason, ToolEvidence, infer_end_reason
from unpackr.core.write_activity import Activity, FileStamp, file_stamp, observe_many, probe_writer, recheck_many
from unpackr.utils.defensive import StateValidator
from unpackr.utils.error_messages import log_error
from unpackr.utils.filesystem_policy import (
    containment_violation,
    is_linklike,
    normalize_member_path,
)
from unpackr.utils.safety import LoopSafety, ProcessTracker, SafetyLimits, SubprocessSafety
from unpackr.utils.system_check import SystemCheck

_SPLIT_7Z = re.compile(r"^(?P<base>.+\.7z)\.(?P<num>\d{3,5})$", re.IGNORECASE)
# Cap part digits to 5 (<= 99999) so a hostile filename like part999999999.rar cannot OOM.
_RAR_PART = re.compile(r"^(?P<base>.+)\.part(?P<num>\d{1,5})\.rar$", re.IGNORECASE)
_RAR_OLD_VOLUME = re.compile(r"^(?P<base>.+)\.r(?P<num>\d{2,3})$", re.IGNORECASE)
_ZIP_VOLUME = re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,3})$", re.IGNORECASE)
_MAX_RECORDED_GAPS = 200

# Outcomes that leave the archive volumes in place so the user can fix and retry.
HELD_STATUSES = ("held",)
# Held because the download itself is broken, not because of this machine (disk, timeout,
# missing 7-Zip). These sets are junk; machine problems keep the set for a retry.
BROKEN_SET_REASONS = frozenset(
    {"archive_volume_missing", "archive_incomplete", "archive_unlistable", "archive_password"}
)


@dataclass
class ArchiveSet:
    """One logical archive: a single file or a numbered multi-volume set."""

    name: str
    kind: str
    volumes: list[Path] = field(default_factory=list[Path])
    first: Path | None = None
    missing: list[str] = field(default_factory=list[str])


@dataclass
class ArchiveOutcome:
    """What happened to one archive set during a run.

    status is "extracted", "held" (kept for the user to fix and retry),
    "blocked" (unsafe contents) or "failed" (damaged; treated as junk).
    """

    name: str
    status: str
    reason_code: str
    detail: str
    volumes: list[Path] = field(default_factory=list[Path])
    evidence: ToolEvidence | None = None


def _volume_gaps(numbers: list[int], start: int) -> list[int]:
    if not numbers:
        return []
    present = set(numbers)
    high = max(numbers)
    gaps: list[int] = []
    for n in range(start, high + 1):
        if n not in present:
            gaps.append(n)
            if len(gaps) >= _MAX_RECORDED_GAPS:
                break
    return gaps


def find_archive_sets(
    folder: Path,
    *,
    par2_analysis: Par2FolderAnalysis | None = None,
    sfv_names: set[str] | None = None,
) -> list[ArchiveSet]:
    """Group the archive files in a folder into sets and report missing volumes.

    Recognizes plain ``.7z``, ``.rar``, and ``.zip`` files, split 7z sets
    (``.7z.001``), RAR part sets (``.part01.rar``), old-style RAR sets
    (``.rar`` + ``.r00``), and spanned ZIP sets (``.z01`` + ``.zip``). When
    ``par2_analysis`` or ``sfv_names`` is provided, missing volumes—including a
    missing final volume—are also discovered from PAR 2.0 FileDesc packets and
    ``.sfv`` manifests.
    """
    try:
        files = sorted(f for f in folder.iterdir() if f.is_file() and not is_linklike(f))
    except OSError:
        return []

    split_7z: dict[str, dict[int, Path]] = {}
    split_7z_names: dict[str, str] = {}
    rar_parts: dict[str, dict[int, tuple[Path, int]]] = {}
    rar_parts_names: dict[str, str] = {}
    old_rar_volumes: dict[str, dict[int, Path]] = {}
    old_rar_names: dict[str, str] = {}
    plain_rar: dict[str, Path] = {}
    zip_volumes: dict[str, dict[int, Path]] = {}
    zip_vol_names: dict[str, str] = {}
    zip_heads: dict[str, Path] = {}
    sets: list[ArchiveSet] = []

    for f in files:
        name = f.name
        lower = name.lower()
        m = _SPLIT_7Z.match(name)
        if m:
            key = m.group("base").lower()
            split_7z_names.setdefault(key, m.group("base"))
            split_7z.setdefault(key, {})[int(m.group("num"))] = f
            continue
        m = _RAR_PART.match(name)
        if m:
            key = m.group("base").lower()
            rar_parts_names.setdefault(key, m.group("base"))
            rar_parts.setdefault(key, {})[int(m.group("num"))] = (f, len(m.group("num")))
            continue
        m = _RAR_OLD_VOLUME.match(name)
        if m:
            key = m.group("base").lower()
            old_rar_names.setdefault(key, m.group("base"))
            old_rar_volumes.setdefault(key, {})[int(m.group("num"))] = f
            continue
        m = _ZIP_VOLUME.match(name)
        if m:
            key = m.group("base").lower()
            zip_vol_names.setdefault(key, m.group("base"))
            zip_volumes.setdefault(key, {})[int(m.group("num"))] = f
            continue
        if lower.endswith(".zip"):
            zip_heads[name[:-4].lower()] = f
            continue
        if lower.endswith(".7z"):
            sets.append(ArchiveSet(name=name, kind="7z", volumes=[f], first=f))
        elif lower.endswith(".rar"):
            plain_rar[name[:-4].lower()] = f

    for key, vols in split_7z.items():
        base = split_7z_names[key]
        nums = sorted(vols)
        missing = [f"{base}.{n:03d}" for n in _volume_gaps(nums, 1)]
        sets.append(
            ArchiveSet(
                name=base,
                kind="7z-split",
                volumes=[vols[n] for n in nums],
                first=vols.get(1),
                missing=missing,
            )
        )

    for key, parts in rar_parts.items():
        base = rar_parts_names[key]
        nums = sorted(parts)
        width = parts[nums[0]][1]
        start_num = 0 if 0 in parts else 1
        missing = [f"{base}.part{n:0{width}d}.rar" for n in _volume_gaps(nums, start_num)]
        first = parts[start_num][0] if start_num in parts else None
        sets.append(
            ArchiveSet(
                name=f"{base}.rar",
                kind="rar-parts",
                volumes=[parts[n][0] for n in nums],
                first=first,
                missing=missing,
            )
        )

    for key, head in plain_rar.items():
        base = head.name[:-4]
        vols = old_rar_volumes.pop(key, {})
        nums = sorted(vols)
        missing = [f"{base}.r{n:02d}" for n in _volume_gaps(nums, 0)]
        sets.append(
            ArchiveSet(
                name=head.name,
                kind="rar" if not vols else "rar-volumes",
                volumes=[head] + [vols[n] for n in nums],
                first=head,
                missing=missing,
            )
        )

    # Spanned zip: data.z01, data.z02 ... with data.zip as the last volume (7-Zip opens the .zip).
    for key, head in zip_heads.items():
        base = head.name[:-4]
        vols = zip_volumes.pop(key, {})
        nums = sorted(vols)
        missing = [f"{base}.z{n:02d}" for n in _volume_gaps(nums, 1)]
        sets.append(
            ArchiveSet(
                name=head.name,
                kind="zip" if not vols else "zip-spanned",
                volumes=[vols[n] for n in nums] + [head],
                first=head,
                missing=missing,
            )
        )
    for key, vols in zip_volumes.items():
        base = zip_vol_names[key]
        nums = sorted(vols)
        missing = [f"{base}.z{n:02d}" for n in _volume_gaps(nums, 1)] + [f"{base}.zip"]
        sets.append(
            ArchiveSet(name=f"{base}.zip", kind="zip-spanned", volumes=[vols[n] for n in nums], missing=missing)
        )

    # .rNN volumes whose .rar head is missing
    for key, vols in old_rar_volumes.items():
        base = old_rar_names[key]
        nums = sorted(vols)
        missing = [f"{base}.rar"] + [f"{base}.r{n:02d}" for n in _volume_gaps(nums, 0)]
        sets.append(
            ArchiveSet(name=f"{base}.rar", kind="rar-volumes", volumes=[vols[n] for n in nums], missing=missing)
        )

    if par2_analysis is not None or sfv_names:
        disk_names_lower = {f.name.lower() for f in files}
        planned_target_lowers = {
            Path(target).name.lower() for target, _ in (par2_analysis.planned_renames.values() if par2_analysis else ())
        }
        expected_by_key: dict[str, list[str]] = {}
        if par2_analysis is not None:
            for missing_list in par2_analysis.missing_by_set.values():
                for raw_name in missing_list:
                    leaf = Path(raw_name).name
                    key = set_key_for_archive_member(leaf)
                    if key is not None:
                        expected_by_key.setdefault(key, []).append(leaf)
        if sfv_names:
            for raw_name in sorted(sfv_names):
                leaf = Path(raw_name).name
                leaf_lower = leaf.lower()
                if leaf_lower in disk_names_lower or leaf_lower in planned_target_lowers:
                    continue
                key = set_key_for_archive_member(leaf)
                if key is not None:
                    expected_by_key.setdefault(key, []).append(leaf)
        for aset in sets:
            aset_key = aset.name.lower()
            known_lower = {v.name.lower() for v in aset.volumes} | {m.lower() for m in aset.missing}
            for cand_name in expected_by_key.get(aset_key, ()):
                if cand_name.lower() not in known_lower:
                    aset.missing.append(cand_name)
                    known_lower.add(cand_name.lower())

    return sorted(sets, key=lambda s: s.name.lower())


_SEVENZIP_PATH_ECHO_PREFIXES = (
    "extracting archive:",
    "processing archive:",
    "path =",
    "scanning ",
    "type =",
    "physical size =",
    "headers size =",
    "method =",
    "solid =",
    "blocks =",
    "volumes =",
    "multivolume =",
    "volume index =",
    "sub items errors:",
    "archives with errors:",
    "errors:",
)
_SEVENZIP_DIAGNOSTIC_PREFIXES = (
    "error:",
    "warning:",
    "crc failed",
    "data error",
    "headers error",
    "wrong password",
    "can not open",
    "cannot open",
    "cannot find",
    "missing volume",
    "unexpected end of archive",
    "unavailable data",
    "is not archive",
    "there is not enough space",
    "no space left on device",
)
# Matches dated entries ("2024-01-01 00:00:00 ....A ..."), undated entries (19 spaces),
# and entries whose archive omitted attributes (5 spaces in the Attr column).
_SEVENZIP_SEPARATOR_RE = re.compile(r"^-{10}$")
_LOOKS_LIKE_DRIVE_PATH = re.compile(r"^[a-zA-Z]:[\\/]")
_BOMB_RATIO_MIN_UNPACKED_BYTES = 1024 * 1024 * 1024  # 1 GiB


def _slt_link_reason(attrs: str, mode: str, sym_link: str, hard_link: str) -> str | None:
    """Return a rejection reason if 7z -slt metadata describes a symlink, hardlink, or reparse point."""
    if sym_link.strip():
        return f"symlink member in archive ({sym_link.strip()[:120]})"
    if hard_link.strip():
        return f"hardlink member in archive ({hard_link.strip()[:120]})"
    if mode.strip().lower().startswith("l"):
        return f"symlink member in archive (mode {mode.strip()[:40]})"
    for token in attrs.split():
        if token.startswith("l") or "L" in token:
            return f"symlink/reparse member in archive (attr {attrs.strip()[:40]})"
    return None


def _cleanup_stage_dir(stage_dir: Path) -> None:
    """Remove a temporary extraction staging directory, unlinking links and clearing read-only flags."""
    if not os.path.lexists(stage_dir):
        return
    if is_linklike(stage_dir):
        with suppress(OSError):
            os.unlink(stage_dir)
        return
    try:
        with os.scandir(stage_dir) as entries:
            for entry in entries:
                child = Path(entry.path)
                if is_linklike(child):
                    try:
                        os.unlink(child)
                    except OSError:
                        with suppress(OSError):
                            os.rmdir(child)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    _cleanup_stage_dir(child)
                    continue
                try:
                    os.unlink(child)
                except PermissionError:
                    with suppress(OSError):
                        os.chmod(child, stat.S_IWRITE | stat.S_IREAD)
                        os.unlink(child)
                except OSError:
                    pass
    except OSError:
        pass
    try:
        os.rmdir(stage_dir)
    except PermissionError:
        with suppress(OSError):
            os.chmod(stage_dir, 0o700)
            os.rmdir(stage_dir)
    except OSError:
        pass


def _int_config(config: ConfigSource, key: str, default: int) -> int:
    value = config.get(key, default)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _has_dangerous_segment(member_path: str, dangerous: set[str]) -> bool:
    """Return True if the leaf or any directory segment has a dangerous extension (e.g. macOS .app bundle)."""
    normalized = member_path.replace("\\", "/")
    parts = [p.rstrip(". ") for p in normalized.split("/") if p and p not in (".", "..")]
    if not parts:
        return False
    if Path(parts[-1]).suffix.lower() in dangerous:
        return True
    # Directory-based executable bundles (e.g. Movie.app/Contents/MacOS/payload).
    dir_dangerous = dangerous & {".app"}
    return any(Path(part).suffix.lower() in dir_dangerous for part in parts[:-1])


def _looks_like_path_segment(segment: str) -> bool:
    s = segment.strip()
    if not s:
        return True
    if "/" in s or "\\" in s or _LOOKS_LIKE_DRIVE_PATH.match(s):
        return True
    lower = s.lower()
    return " " not in lower and lower.endswith(
        (".rar", ".7z", ".zip", ".par2", ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".mpg", ".mpeg")
    )


def _extract_7z_diagnostics(stdout: str, stderr: str) -> list[str]:
    """Return lowercased 7-Zip diagnostic phrases with archive/member paths stripped."""
    candidate_lines: list[str] = []
    for raw in stderr.splitlines():
        stripped = raw.strip()
        if stripped:
            candidate_lines.append(stripped)
    for raw in stdout.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith(_SEVENZIP_PATH_ECHO_PREFIXES) or low.startswith("- "):
            continue
        if low.startswith(_SEVENZIP_DIAGNOSTIC_PREFIXES):
            candidate_lines.append(stripped)

    diagnostics: list[str] = []
    for line in candidate_lines:
        low = line.lower()
        if low.startswith(_SEVENZIP_PATH_ECHO_PREFIXES) or low.startswith("- "):
            continue
        if low.startswith("error:"):
            line = line[6:].strip()
        elif low.startswith("warning:"):
            line = line[8:].strip()
        if not line:
            continue

        parts = [p.strip() for p in line.split(" : ") if p.strip()]
        if not parts:
            continue
        first = parts[0]
        if not _looks_like_path_segment(first):
            diagnostics.append(first.lower())
            # For OS-level open errors ("Can not open output file : No space left on device : /path"),
            # also include a non-path OS error segment so machine failures stay distinct.
            first_low = first.lower()
            if (
                len(parts) >= 2
                and ("output file" in first_low or "open" in first_low)
                and not _looks_like_path_segment(parts[1])
            ):
                diagnostics.append(parts[1].lower())
        elif len(parts) >= 2 and not _looks_like_path_segment(parts[1]):
            # Archive-level errors ("ERROR: C:\Downloads\bad.rar : Cannot open the file as archive")
            # put the archive path in parts[0] and the diagnostic reason in parts[1].
            diagnostics.append(parts[1].lower())
    return diagnostics


def _extract_7z_system_error(stdout: str, stderr: str) -> str | None:
    """Return a matching 7-Zip OS/machine error line (e.g. System ERROR / errno= / EACCES) if present."""
    combined_lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in stdout.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if stripped and (low.startswith("system error:") or "errno=" in low):
            combined_lines.append(stripped)

    prev_system_error = False
    for line in combined_lines:
        low = line.lower()
        if low.startswith(_SEVENZIP_PATH_ECHO_PREFIXES) or low.startswith("- "):
            prev_system_error = False
            continue
        if low.startswith("system error:"):
            prev_system_error = True
            rest = line[len("system error:") :].strip()
            if rest:
                return line
            continue
        if "errno=" in low:
            return line
        if prev_system_error:
            return line
    return None


def classify_extract_evidence(
    stdout: str,
    stderr: str,
    code: int,
    timeout: int,
    *,
    success: bool = False,
    end_reason: EndReason = "exit",
    duration_s: float = 0.0,
) -> tuple[str, str, str, ToolEvidence]:
    """Map a failed 7z extraction to (status, reason_code, detail, evidence).

    Timeout/cancel/machine failures always return ``held`` with non-damage
    evidence. Only positive 7-Zip diagnostics with paths stripped classify as
    damage (or broken incomplete/password sets).
    """
    combined_low = f"{stdout}\n{stderr}".lower()
    if end_reason == "cancel" or code == 255 or "break signaled" in combined_low:
        ev = ToolEvidence("7z", code, "cancel", "cancelled", "7-Zip stopped on cancel", duration_s)
        return "held", "archive_cancelled", "7-Zip was stopped by user (exit 255)", ev
    if end_reason in ("stall", "cap") or (not success and code == -1):
        matched = "stalled with no progress" if end_reason == "stall" else f"timed out after {timeout}s"
        ev = ToolEvidence("7z", code, end_reason, "machine_failure", matched, duration_s)
        return "held", "archive_timeout", f"Operation timed out after {timeout}s", ev
    if code == 8:
        ev = ToolEvidence("7z", code, end_reason, "machine_failure", "7-Zip ran out of memory (exit 8)", duration_s)
        return "held", "archive_extract_failed", "7-Zip ran out of memory (exit 8)", ev

    diagnostics = _extract_7z_diagnostics(stdout, stderr)
    joined = "\n".join(diagnostics)

    for marker in ("no space left on device", "not enough space", "disk full"):
        if marker in joined:
            ev = ToolEvidence("7z", code, end_reason, "machine_failure", marker, duration_s)
            return "held", "disk_space_low", "Disk full during extraction", ev

    # OS-level permission/I/O errors (System ERROR: / errno=13 / Permission denied) must win
    # over "cannot open the file as archive", which 7-Zip emits alongside EACCES.
    sys_err = _extract_7z_system_error(stdout, stderr)
    if sys_err is not None:
        ev = ToolEvidence("7z", code, end_reason, "machine_failure", sys_err, duration_s)
        return "held", "archive_unreadable", f"Archive file not accessible ({sys_err})", ev

    for marker in ("permission denied", "access is denied", "input/output error", "i/o error"):
        if marker in joined:
            ev = ToolEvidence("7z", code, end_reason, "machine_failure", marker, duration_s)
            return "held", "archive_extract_failed", f"Archive access error ({marker})", ev

    for marker in ("wrong password", "encrypted archive", "enter password"):
        if marker in joined:
            ev = ToolEvidence("7z", code, end_reason, "positive_damage", marker, duration_s)
            return "held", "archive_password", "Archive is password-protected", ev

    for marker in (
        "missing volume",
        "unexpected end of archive",
        "unavailable data",
        "is not archive",
        "can not open the file as archive",
        "cannot open the file as archive",
    ):
        if marker in joined:
            ev = ToolEvidence("7z", code, end_reason, "positive_damage", marker, duration_s)
            return "held", "archive_incomplete", "Archive is incomplete (a volume is missing or cut short)", ev

    for marker in ("crc failed", "data error", "headers error"):
        if marker in joined:
            line = next((d for d in diagnostics if marker in d), marker)
            ev = ToolEvidence("7z", code, end_reason, "positive_damage", line, duration_s)
            return "failed", "archive_corrupt", "Archive data is damaged (CRC or data error)", ev

    for marker in ("cannot find", "can not open file", "cannot open file", "the system cannot find"):
        if marker in joined:
            ev = ToolEvidence("7z", code, end_reason, "machine_failure", marker, duration_s)
            return "held", "archive_unreadable", "Archive file not accessible", ev

    ev = ToolEvidence("7z", code, end_reason, "machine_failure", f"7z returned error code {code}", duration_s)
    return "held", "archive_extract_failed", f"7z returned error code {code}", ev


def classify_extract_failure(
    stdout: str, stderr: str, code: int, timeout: int, *, success: bool = False
) -> tuple[str, str, str]:
    """Map a failed 7z extraction to (status, reason_code, detail)."""
    status, reason_code, detail, _evidence = classify_extract_evidence(stdout, stderr, code, timeout, success=success)
    return status, reason_code, detail


_PAR2_VOLUME = re.compile(r"\.vol\d+[+-]\d+\.par2$", re.IGNORECASE)
# par2cmdline exit codes that indicate missing/damaged data (1 repair possible,
# 2 repair not possible, 5 repair failed). Exit 4 ("insufficient critical data")
# is classified as not_judged rather than positive damage; 3, 6, 7, 8 are tool errors
# and 9 is cancelled.
_PAR2_DAMAGE_CODES = {1, 2, 5}
_PAR2_FAILURE_TEXT = (
    "repair failed",
    "repair is not possible",
    "repair is impossible",
    "cannot repair",
    "could not repair",
    "damaged beyond repair",
    "insufficient",
)
_PAR2_QUOTED_PATH_RE = re.compile(r'"[^"]*"')
_PAR2_FILENAME_ECHO_RE = re.compile(
    r"^((?:loading|opening|target|scanning|file)\s*:?\s*)(.+?)(\s+-\s+.*)?$",
    re.IGNORECASE,
)
_PAR2_MACHINE_ERROR_RE = re.compile(
    r"(could not open\b|permission denied|access is denied|input/output error|i/o error|errno\s*=)",
    re.IGNORECASE,
)


@dataclass
class Par2Outcome:
    """What PAR2 said about a folder: verified, repaired, damaged, error, cancelled, unavailable or none."""

    status: str
    reason_code: str
    detail: str
    evidence: ToolEvidence | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("verified", "repaired", "none")


def par2_set_name(filename: str) -> str:
    """The set a ``.par2`` file belongs to: ``Movie.vol03+04.par2`` -> ``movie``."""
    name = _PAR2_VOLUME.sub("", filename)
    if name.lower().endswith(".par2"):
        name = name[:-5]
    return name.lower()


def par2_set_heads(par2_files: list[Path]) -> list[Path]:
    """One file per PAR2 set to hand to par2: the index file, else the smallest recovery volume."""
    sets: dict[str, list[Path]] = {}
    for f in par2_files:
        sets.setdefault(par2_set_name(f.name), []).append(f)
    heads: list[Path] = []
    for files in sets.values():
        index = [f for f in files if not _PAR2_VOLUME.search(f.name)]
        if index:
            heads.append(sorted(index)[0])
        else:
            heads.append(min(files, key=lambda f: (f.stat().st_size if f.exists() else 0, f.name)))
    return sorted(heads)


def _strip_par2_diagnostic_lines(stdout: str, stderr: str) -> tuple[list[str], str | None]:
    """Return (sanitized lowercased diagnostic lines, machine_error_line or None)."""
    clean_lines: list[str] = []
    machine_error: str | None = None
    for raw in f"{stdout}\n{stderr}".splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if _PAR2_MACHINE_ERROR_RE.search(stripped):
            if machine_error is None:
                machine_error = stripped
            continue
        # Strip quoted file paths before matching diagnostic phrases so filenames
        # like "Insufficient.Evidence.2025.mkv" never trigger failure keywords.
        no_quotes = _PAR2_QUOTED_PATH_RE.sub('""', stripped)
        echo_match = _PAR2_FILENAME_ECHO_RE.match(no_quotes)
        if echo_match:
            prefix = echo_match.group(1)
            suffix = echo_match.group(3) or ""
            no_quotes = f'{prefix}""{suffix}'
        clean_lines.append(no_quotes.lower())
    return clean_lines, machine_error


def classify_par2_evidence(
    stdout: str,
    stderr: str,
    code: int,
    success: bool,
    *,
    end_reason: EndReason = "exit",
    duration_s: float = 0.0,
) -> tuple[str, str, str, ToolEvidence]:
    """Map one ``par2 r`` run to (status, reason_code, detail, evidence)."""
    clean_lines, machine_error = _strip_par2_diagnostic_lines(stdout, stderr)
    clean_text = "\n".join(clean_lines)

    if end_reason == "cancel" or code == 9 or code == 255 or "cancelled." in clean_text:
        ev = ToolEvidence("par2", code, "cancel", "cancelled", "par2 was cancelled", duration_s)
        return "cancelled", "par2_cancelled", "par2 was cancelled", ev

    if end_reason in ("stall", "cap") or (not success and (code == -1 or "timeout" in clean_text)):
        if end_reason in ("stall", "cap") or "timeout" in clean_text or (code == -1 and not clean_text.strip()):
            ev = ToolEvidence("par2", code, end_reason, "machine_failure", "par2 timed out", duration_s)
            return "error", "par2_timeout", "par2 timed out", ev
        detail = f"par2 failed to run: {stderr.strip()[:120]}"
        ev = ToolEvidence("par2", code, "error", "machine_failure", detail, duration_s)
        return "error", "par2_tool_error", detail, ev

    if machine_error is not None:
        ev = ToolEvidence("par2", code, end_reason, "machine_failure", machine_error, duration_s)
        return "error", "par2_tool_error", f"par2 could not read file ({machine_error})", ev

    if code == 4:
        ev = ToolEvidence(
            "par2",
            code,
            end_reason,
            "not_judged",
            "PAR2 files lack sufficient critical data (par2 exit 4)",
            duration_s,
        )
        return "error", "par2_tool_error", "par2 lacked sufficient critical index data (par2 exit 4)", ev

    if code in (3, 6, 7, 8):
        ev = ToolEvidence("par2", code, end_reason, "machine_failure", f"par2 tool error exit {code}", duration_s)
        return "error", "par2_tool_error", f"par2 failed (exit {code}); the data was not judged", ev

    matched_phrase = next((k for k in _PAR2_FAILURE_TEXT if k in clean_text), "")
    if code in _PAR2_DAMAGE_CODES or matched_phrase:
        line = next((ln for ln in clean_lines if matched_phrase and matched_phrase in ln), matched_phrase)
        matched_desc = line or f"par2 damage exit {code}"
        ev = ToolEvidence("par2", code, end_reason, "positive_damage", matched_desc, duration_s)
        return "damaged", "par2_damaged", f"damaged and PAR2 cannot repair it (par2 exit {code})", ev

    if not success or code != 0:
        ev = ToolEvidence("par2", code, end_reason, "machine_failure", f"par2 exit {code}", duration_s)
        return "error", "par2_tool_error", f"par2 failed (exit {code}); the data was not judged", ev

    if "repair complete" in clean_text or "repaired successfully" in clean_text:
        ev = ToolEvidence("par2", code, end_reason, "repairable", "repair complete", duration_s)
        return "repaired", "par2_repaired", "repaired", ev

    ev = ToolEvidence("par2", code, end_reason, "not_judged", "all files correct", duration_s)
    return "verified", "par2_verified", "all files correct", ev


def classify_par2_result(stdout: str, stderr: str, code: int, success: bool) -> tuple[str, str, str]:
    """Map one ``par2 r`` run to (status, reason_code, detail)."""
    status, reason_code, detail, _evidence = classify_par2_evidence(stdout, stderr, code, success)
    return status, reason_code, detail


def is_archive_related(path: Path) -> bool:
    """True for archive volumes and PAR2 files, the only things the archive step may remove."""
    name = path.name
    lower = name.lower()
    return lower.endswith((".rar", ".7z", ".zip", ".par2")) or bool(
        _SPLIT_7Z.match(name) or _RAR_OLD_VOLUME.match(name) or _ZIP_VOLUME.match(name)
    )


def _format_still_writing_detail(held_items: list[tuple[Path, Activity]]) -> str:
    """Format a human-readable detail message for an archive set held due to write activity."""
    names = ", ".join(path.name for path, _ in held_items[:3])
    more = len(held_items) - 3
    if more > 0:
        names = f"{names} and {more} more"
    reasons = {activity.reason for _, activity in held_items}
    if "writer" in reasons:
        detail = f"a process still has {names} open"
    elif "growing" in reasons:
        detail = f"size or modification time changed while checking {names}"
    else:
        detail = f"could not tell whether {names} is still being written"
    return f"{detail}. This check is point-in-time, not a guarantee that every writer was seen"


class ArchiveProcessor:
    """Handles archive extraction and repair operations."""

    def __init__(
        self,
        config: ConfigSource | None = None,
        destination_root: Path | None = None,
        process_tracker: ProcessTracker | None = None,
    ) -> None:
        """Initialize the archive processor.

        Args:
            config: Configuration object
            destination_root: Root destination for safety invariants
            process_tracker: Object with 'active_process' attribute for cancellation support
        """
        self.config: ConfigSource = config or {}
        self.system_check = SystemCheck(config)
        self.process_tracker = process_tracker
        self.enforcer = None
        if destination_root:
            self.enforcer = InvariantEnforcer(destination_root, config)
        self.last_outcomes: list[ArchiveOutcome] = []
        self.last_volume_stamps: dict[Path, FileStamp | None] = {}
        self.last_par2 = Par2Outcome("none", "", "")
        self._last_path_check: str = "archive_unsafe_paths"
        self._last_path_evidence: ToolEvidence | None = None
        self._last_unpacked_bytes: int | None = None
        # Remover (quarantine, trash or permanent delete); nothing is removed without one.
        self.remover: Remover | None = None

    def _stall_seconds(self) -> float:
        getter = getattr(self.config, "get", None)
        raw = getter("tool_stall_seconds", 120) if callable(getter) else getattr(self.config, "tool_stall_seconds", 120)
        if isinstance(raw, bool):
            return 120.0
        if isinstance(raw, (int, float, str)):
            try:
                return max(0.05, float(raw))
            except ValueError:
                return 120.0
        return 120.0

    def _reset_path_check(self) -> None:
        # A method (not an inline assignment) so the type checker does not pin
        # the attribute to this literal across the _validate_archive_paths call.
        self._last_path_check = "archive_unsafe_paths"
        self._last_path_evidence = None
        self._last_unpacked_bytes = None

    @staticmethod
    def describe_missing(missing: list[str], limit: int = 3) -> str:
        shown = ", ".join(missing[:limit])
        more = len(missing) - limit
        return f"{shown} and {more} more" if more > 0 else shown

    def process_rar_files(
        self,
        folder: Path,
        progress_callback: Callable[[int, int, str], None] | None = None,
        *,
        par2_analysis: Par2FolderAnalysis | None = None,
        sfv_names: set[str] | None = None,
        archive_sets: list[ArchiveSet] | None = None,
    ) -> bool:
        """
        Extract RAR files in the given folder.

        Args:
            folder: Path to folder containing RAR files
            progress_callback: Optional callback(current, total, message)

        Returns:
            True if processing completed successfully, False otherwise
        """
        self.last_outcomes = []
        self.last_volume_stamps = {}
        try:
            if archive_sets is None:
                if par2_analysis is None:
                    par2_analysis = inspect_par2_folder(folder)
                if sfv_names is None:
                    sfv_names = read_sfv_files(folder)
                archive_sets = find_archive_sets(folder, par2_analysis=par2_analysis, sfv_names=sfv_names)
            if not archive_sets:
                return True  # No archive files to process

            # Safety: limit number of archive sets
            loop_limit = getattr(self.config, "archive_extraction_loop_limit", 100)
            loop_guard = LoopSafety(loop_limit, "Archive extraction loop")
            success_count = 0
            total_count = len(archive_sets)

            for idx, archive_set in enumerate(archive_sets, 1):
                if progress_callback:
                    progress_callback(idx, total_count, f"Extracting: {archive_set.name[:50]}")

                if not loop_guard.tick():
                    logging.error(f"Archive extraction loop safety triggered in {folder}")
                    for remaining_set in archive_sets[idx - 1 :]:
                        self.last_outcomes.append(
                            ArchiveOutcome(
                                remaining_set.name,
                                "held",
                                "archive_loop_limit",
                                "archive extraction loop limit reached; held for manual review",
                                list(remaining_set.volumes),
                            )
                        )
                    break

                outcome = self._process_archive_set(archive_set, folder)
                if outcome.status == "extracted":
                    stamps = {v: self.last_volume_stamps.get(v) or file_stamp(v) for v in outcome.volumes}
                    held_before_delete = self._recheck_volumes_held(archive_set, folder, stamps)
                    if held_before_delete is not None:
                        outcome = held_before_delete
                self.last_outcomes.append(outcome)
                if outcome.status == "extracted":
                    success_count += 1
                    # Only a set that extracted cleanly is removed; anything else stays for review.
                    self._delete_volumes(outcome.volumes)

            if success_count == 0:
                logging.warning(f"All {total_count} archive extractions failed in {folder}")
                return False
            if success_count < total_count:
                logging.warning(f"Partial extraction: {success_count}/{total_count} archives succeeded in {folder}")
                return True
            logging.info(f"All {total_count} archives extracted successfully in {folder}")
            return True

        except Exception as e:
            log_error(
                what_failed="Archive processing failed",
                reason=str(e),
                action="Check folder permissions and disk space",
                location=folder,
            )
            return False

    def _recheck_volumes_held(
        self,
        archive_set: ArchiveSet,
        folder: Path,
        volume_stamps: dict[Path, FileStamp | None],
    ) -> ArchiveOutcome | None:
        """Recheck archive volumes at a mutation boundary; return a held outcome if any volume is active or changed."""
        if not volume_stamps:
            return None
        activities = recheck_many(volume_stamps)
        held_items = [(v, activities[v]) for v in archive_set.volumes if v in activities and activities[v].held]
        if not held_items:
            return None
        detail = _format_still_writing_detail(held_items)
        log_error(
            what_failed=f"Holding {archive_set.name}",
            reason=detail,
            action="Wait for the writer to finish and run again with --resume",
            location=folder,
        )
        return ArchiveOutcome(archive_set.name, "held", "archive_still_writing", detail, list(archive_set.volumes))

    def preflight_set(
        self,
        archive_set: ArchiveSet,
        folder: Path,
        *,
        par2_analysis: Par2FolderAnalysis | None = None,
    ) -> ArchiveOutcome | None:
        """Read-only checks that decide whether a set can be extracted.

        Returns the outcome for a set that must not be extracted (still being
        written, missing volume, no 7-Zip, password, unreadable, unsafe or
        dangerous contents), or None when extraction can go ahead. Dry runs call
        this too, so the plan holds and blocks the same sets the live run will.
        """

        def outcome(status: str, code: str, detail: str, evidence: ToolEvidence | None = None) -> ArchiveOutcome:
            return ArchiveOutcome(archive_set.name, status, code, detail, list(archive_set.volumes), evidence=evidence)

        volume_stamps: dict[Path, FileStamp | None] = {}
        if archive_set.volumes:
            activities = observe_many(archive_set.volumes)
            volume_stamps = {v: activities[v].stamp for v in archive_set.volumes if v in activities}
            self.last_volume_stamps.update(volume_stamps)
            held_items = [(v, activities[v]) for v in archive_set.volumes if v in activities and activities[v].held]
            if held_items:
                detail = _format_still_writing_detail(held_items)
                log_error(
                    what_failed=f"Holding {archive_set.name}",
                    reason=detail,
                    action="Wait for the writer to finish and run again with --resume",
                    location=folder,
                )
                return outcome("held", "archive_still_writing", detail)

        if archive_set.missing or archive_set.first is None:
            missing = self.describe_missing(archive_set.missing)
            if par2_analysis is not None and self.system_check.get_tool_command("par2"):
                ref_names = {v.name for v in archive_set.volumes} | set(archive_set.missing)
                pset = par2_analysis.set_for_filenames(ref_names)
                if pset is not None and par2_analysis.can_repair_by_set.get(pset.set_id, False):
                    detail = f"missing {missing}; PAR2 has {pset.recovery_blocks} recovery block(s) to repair it"
                    ev = ToolEvidence(
                        "par2", None, "exit", "repairable", f"missing {missing}; repairable by {pset.head_file.name}"
                    )
                    return outcome("held", "par2_repair_expected", detail, ev)
            if archive_set.kind == "7z-split":
                logging.warning(f"Incomplete 7z archive detected in {folder}: {archive_set.name} (missing {missing})")
            log_error(
                what_failed=f"Incomplete archive set: {archive_set.name}",
                reason=f"Missing volume(s): {missing}",
                action="Re-download the missing volume. The volumes already here will be removed",
                location=folder,
            )
            ev = ToolEvidence("preflight", None, "exit", "positive_damage", f"missing {missing}")
            return outcome("held", "archive_volume_missing", f"missing {missing}", ev)

        archive_file = archive_set.first
        sevenzip_cmd = self.system_check.get_tool_command("7z")
        if not sevenzip_cmd:
            logging.error("7-Zip executable unavailable or configured with an unsafe relative path")
            ev = ToolEvidence("7z", None, "error", "machine_failure", "7-Zip unavailable")
            return outcome("held", "tool_missing", "7-Zip unavailable", ev)

        # SECURITY: Check archive contents for path traversal before extraction
        self._reset_path_check()
        try:
            compressed_bytes = sum(v.stat().st_size for v in archive_set.volumes) if archive_set.volumes else None
        except OSError:
            compressed_bytes = None
        if self._validate_archive_paths(archive_file, folder, sevenzip_cmd, compressed_bytes=compressed_bytes):
            return None
        path_ev = self._last_path_evidence
        if self._last_path_check in ("archive_password", "archive_unlistable"):
            held_after = self._recheck_volumes_held(archive_set, folder, volume_stamps)
            if held_after is not None:
                return held_after
        if self._last_path_check == "archive_cancelled":
            return outcome("held", "archive_cancelled", "Archive listing cancelled by user", path_ev)
        if self._last_path_check == "archive_list_timeout":
            log_error(
                what_failed=f"Archive listing timed out: {archive_file.name}",
                reason="7-Zip listing did not finish before timeout",
                action="File kept for retry; check disk/NAS throughput",
                location=archive_file.parent,
            )
            return outcome("held", "archive_list_timeout", "7-Zip listing timed out", path_ev)
        if self._last_path_check in ("archive_unreadable", "archive_list_error"):
            reason_detail = (
                path_ev.matched_line if path_ev and path_ev.matched_line else "7-Zip could not access archive"
            )
            log_error(
                what_failed=f"Could not read {archive_file.name}",
                reason=reason_detail,
                action="Kept for retry; check file permissions or storage health",
                location=archive_file.parent,
            )
            return outcome("held", self._last_path_check, reason_detail, path_ev)
        if self._last_path_check == "archive_password":
            log_error(
                what_failed=f"Could not open {archive_file.name}",
                reason="Archive is password-protected (encrypted headers)",
                action="Re-download an unprotected copy. These volumes will be removed",
                location=archive_file.parent,
            )
            return outcome("held", "archive_password", "Archive is password-protected", path_ev)
        if self._last_path_check == "archive_unlistable":
            log_error(
                what_failed=f"Could not read {archive_file.name}",
                reason="7-Zip could not list the archive (a volume is missing, it is damaged, or it is password-protected)",
                action="Re-download the set. These volumes will be removed",
                location=archive_file.parent,
            )
            return outcome("held", "archive_unlistable", "7-Zip could not list the archive", path_ev)
        if self._last_path_check == "archive_dangerous_member":
            log_error(
                what_failed=f"SECURITY: Blocked {archive_file.name}",
                reason="Archive contains an executable, script or shortcut",
                action="Treat the release as fake; do not extract or run anything from it",
                location=archive_file.parent,
            )
            return outcome("blocked", "archive_dangerous_member", "contains an executable, script or shortcut", path_ev)
        if self._last_path_check == "archive_bomb_limit":
            detail = (
                path_ev.matched_line
                if path_ev and path_ev.matched_line
                else "archive exceeds entry or decompression-ratio safety limits"
            )
            log_error(
                what_failed=f"SECURITY: Blocked {archive_file.name}",
                reason=detail,
                action="Archive exceeds extraction safety limits; inspect manually",
                location=archive_file.parent,
            )
            return outcome("blocked", "archive_bomb_limit", detail, path_ev)
        log_error(
            what_failed=f"SECURITY: Blocked {archive_file.name}",
            reason="Archive contains unsafe paths (path traversal attempt)",
            action="Do not extract this archive - it may be malicious",
            location=archive_file.parent,
        )
        return outcome("blocked", "archive_unsafe_paths", "entries would extract outside the folder", path_ev)

    def _process_archive_set(self, archive_set: ArchiveSet, folder: Path) -> ArchiveOutcome:
        """Extract one archive set and report what happened to it."""

        def outcome(status: str, code: str, detail: str, evidence: ToolEvidence | None = None) -> ArchiveOutcome:
            return ArchiveOutcome(archive_set.name, status, code, detail, list(archive_set.volumes), evidence=evidence)

        archive_file = archive_set.first or folder / archive_set.name
        try:
            held = self.preflight_set(archive_set, folder)
            if held is not None:
                return held
            volume_stamps: dict[Path, FileStamp | None] = {
                v: self.last_volume_stamps.get(v) or file_stamp(v) for v in archive_set.volumes
            }
            self.last_volume_stamps.update(volume_stamps)
            sevenzip_cmd = self.system_check.get_tool_command("7z") or []

            start_time = time.time()
            try:
                file_size_bytes = sum(v.stat().st_size for v in archive_set.volumes)
            except OSError:
                file_size_bytes = 0
            file_size_mb = file_size_bytes / (1024 * 1024)

            # Check disk space before extraction: prefer unpacked size from 7-Zip listing
            # (+10% + 100 MiB margin); fall back to 3x archive size when listing gave no sizes.
            listed_bytes = self._last_unpacked_bytes
            if listed_bytes is not None and listed_bytes > 0:
                required_space_mb = int((listed_bytes / (1024 * 1024)) * 1.1) + 100
            else:
                required_space_mb = int(file_size_mb * 3)
            if not StateValidator.check_disk_space(folder, required_mb=required_space_mb):
                available = shutil.disk_usage(folder).free / (1024 * 1024)
                log_error(
                    what_failed=f"Cannot extract {archive_file.name}",
                    reason=f"Disk full (need {required_space_mb}MB, have {int(available)}MB)",
                    action="Free up space or skip this file",
                    location=folder,
                )
                return outcome("held", "disk_space_low", f"need {required_space_mb}MB")

            extraction_timeout = SafetyLimits.calculate_rar_timeout(file_size_bytes)
            if extraction_timeout > SafetyLimits.RAR_EXTRACTION_TIMEOUT:
                logging.info(f"Using extended timeout {extraction_timeout}s for large archive ({file_size_mb:.1f}MB)")

            # Extract into a sibling staging directory inside folder so partial output
            # from a failed extraction is never validated, moved, or left clobbering files.
            stage_dir = Path(tempfile.mkdtemp(prefix=".unpackr-x-", dir=folder))
            try:
                stall_seconds = self._stall_seconds()
                SubprocessSafety.clear_last_meta()
                success, stdout, stderr, code = SubprocessSafety.run_with_timeout(
                    sevenzip_cmd
                    + ["x", f"-o{stage_dir}", "-aoa", "-p-", "-y", "-snl-", "-bsp1", "--", str(archive_file.resolve())],
                    timeout=extraction_timeout,
                    cwd=folder,
                    operation=f"Archive extraction: {archive_file.name}",
                    use_temp_files=True,
                    process_tracker=self.process_tracker,
                    stall_seconds=stall_seconds,
                    watch_dir=stage_dir,
                )
                elapsed = time.time() - start_time
                meta = SubprocessSafety.get_last_meta()

                if success:
                    stage_issue = self._inspect_staged_tree(stage_dir, folder)
                    if stage_issue is not None:
                        reason_code, detail = stage_issue
                        log_error(
                            what_failed=f"SECURITY: Blocked extracted output from {archive_file.name}",
                            reason=detail,
                            action="Staged extraction discarded; inspect the archive manually",
                            location=archive_file.parent,
                        )
                        return outcome("blocked", reason_code, detail)
                    held_after = self._recheck_volumes_held(archive_set, folder, volume_stamps)
                    if held_after is not None:
                        return held_after
                    self._promote_staged_tree(
                        stage_dir, folder, protected_names={v.name.lower() for v in archive_set.volumes}
                    )
                    speed_mbps = file_size_mb / elapsed if elapsed > 0 else 0
                    logging.info(
                        f"Extracted {archive_file.name} ({file_size_mb:.1f}MiB in {elapsed:.1f}s, {speed_mbps:.1f}MiB/s)"
                    )
                    return outcome("extracted", "archive_extracted", f"{file_size_mb:.1f}MiB in {elapsed:.1f}s")
            finally:
                _cleanup_stage_dir(stage_dir)

            end_reason = infer_end_reason(
                self.process_tracker,
                code=code,
                success=success,
                meta_end_reason=meta.end_reason if meta is not None else None,
            )
            call_duration = meta.duration_s if meta is not None and meta.duration_s > 0 else elapsed
            status, reason_code, reason, evidence = classify_extract_evidence(
                stdout or "",
                stderr or "",
                code,
                extraction_timeout,
                success=success,
                end_reason=end_reason,
                duration_s=call_duration,
            )
            if status == "failed" or reason_code in BROKEN_SET_REASONS:
                held_after = self._recheck_volumes_held(archive_set, folder, volume_stamps)
                if held_after is not None:
                    return held_after
            log_error(
                what_failed=f"Failed to extract {archive_file.name}",
                reason=reason,
                action="Check if archive is complete, not password-protected, and not corrupted",
                location=archive_file.parent,
                details=stderr[:300] if stderr else None,
            )
            return outcome(status, reason_code, reason, evidence)

        except Exception as e:
            log_error(
                what_failed=f"Unexpected error extracting {archive_file.name}",
                reason=str(e),
                action="Check archive file is accessible and not locked by another process",
                location=archive_file.parent,
            )
            return outcome("held", "archive_extract_error", str(e)[:200])

    def _inspect_staged_tree(self, stage_dir: Path, target_folder: Path) -> tuple[str, str] | None:
        """Verify extracted staged output contains no symlinks, hardlinks, internal paths, dangerous files, or destination conflicts."""
        dangerous = set(dangerous_extensions(self.config))
        stage_root = stage_dir.resolve()
        for current, dirs, files in os.walk(stage_dir, topdown=True, followlinks=False):
            current_path = Path(current)
            for name in list(dirs) + list(files):
                entry = current_path / name
                rel = entry.relative_to(stage_dir)
                if is_linklike(entry):
                    return "archive_unsafe_paths", f"archive extracted a symlink or reparse point ({rel})"
                if is_internal(rel):
                    return "archive_unsafe_paths", f"archive extracted an internal state path ({rel})"
                violation = containment_violation(rel.as_posix(), target_folder)
                if violation:
                    return "archive_unsafe_paths", violation
                try:
                    entry.resolve(strict=False).relative_to(stage_root)
                except ValueError:
                    return "archive_unsafe_paths", f"staged entry escapes extraction root ({rel})"
                if _has_dangerous_segment(rel.as_posix(), dangerous):
                    return "archive_dangerous_member", f"archive extracted dangerous member ({rel})"
                if name in files:
                    try:
                        if entry.lstat().st_nlink > 1:
                            return "archive_unsafe_paths", f"archive extracted a hardlink ({rel})"
                    except OSError:
                        return "archive_unsafe_paths", f"cannot inspect staged file ({rel})"
                # Check destination collisions BEFORE promotion touches target_folder.
                dest = target_folder / rel
                if os.path.lexists(dest):
                    if name in dirs and (is_linklike(dest) or not dest.is_dir()):
                        return "archive_unsafe_paths", f"destination path conflicts with staged directory ({rel})"
                    if name in files and (is_linklike(dest) or dest.is_dir()):
                        return "archive_unsafe_paths", f"destination path conflicts with staged file ({rel})"
        return None

    @staticmethod
    def _promote_staged_tree(stage_dir: Path, target_folder: Path, *, protected_names: set[str] | None = None) -> None:
        """Move verified extracted entries from ``stage_dir`` into ``target_folder`` safely."""
        _ = protected_names
        for entry in list(stage_dir.iterdir()):
            if is_linklike(entry) or is_internal(Path(entry.name)):
                continue
            dest = target_folder / entry.name
            if entry.is_dir() and not is_linklike(entry):
                if os.path.lexists(dest) and dest.is_dir() and not is_linklike(dest):
                    ArchiveProcessor._promote_staged_tree(entry, dest)
                    entry.rmdir()
                else:
                    if os.path.lexists(dest) and (is_linklike(dest) or not dest.is_dir()):
                        raise RuntimeError(f"Refusing to overwrite non-directory or link at {dest}")
                    shutil.move(str(entry), str(dest))
            else:
                if os.path.lexists(dest):
                    if is_linklike(dest) or dest.is_dir():
                        raise RuntimeError(f"Refusing to overwrite existing directory or link at {dest}")
                    # Preserve pre-existing files (including archive volumes and sibling releases).
                    stem, suffix = dest.stem, dest.suffix
                    counter = 1
                    while os.path.lexists(dest):
                        dest = target_folder / f"{stem}.extracted{counter}{suffix}"
                        counter += 1
                shutil.move(str(entry), str(dest))

    def _delete_volumes(self, volumes: list[Path]) -> None:
        """Remove the volumes of one set that extracted cleanly."""
        for volume in volumes:
            self._delete_path(volume, extraction_verified=True)

    def process_par2_files(self, folder: Path) -> bool:
        """Verify, and repair if needed, every PAR2 set in ``folder``.

        PAR2 never removes anything: a set it cannot verify (damaged, obfuscated
        beyond matching, tool error, par2 not installed) still goes on to
        extraction, where 7-Zip checks every file's CRC. The ``.par2`` files are
        removed later by :meth:`remove_par2_files`, once the content is out.

        Every file in the folder is offered to par2 (``*``, expanded by par2
        itself on every OS), so volumes renamed by an obfuscated post are matched
        and renamed back before extraction.

        Returns True when every set verified or was repaired (or there are none);
        :attr:`last_par2` says what happened.
        """
        self.last_par2 = Par2Outcome("none", "", "")
        try:
            par2_files = sorted(
                f for f in folder.iterdir() if f.is_file() and not is_linklike(f) and f.suffix.lower() == ".par2"
            )
        except OSError as e:
            self.last_par2 = Par2Outcome("error", "par2_tool_error", f"could not list folder: {e}")
            return False
        if not par2_files:
            return True

        par2_cmd = self.system_check.get_tool_command("par2")
        if not par2_cmd:
            logging.warning("par2 is not installed; 7-Zip's CRC check will be the only integrity check")
            self.last_par2 = Par2Outcome("unavailable", "par2_unavailable", "par2 not installed; not verified")
            return False

        analysis = inspect_par2_folder(folder)
        work_items: list[tuple[Path, Par2SetInfo | None]] = []
        covered_par2: set[Path] = set()
        for set_info in analysis.sets:
            work_items.append((set_info.head_file, set_info))
            covered_par2.update(set_info.par2_files)
        uncovered_par2 = [f for f in par2_files if f not in covered_par2]
        for head in par2_set_heads(uncovered_par2):
            work_items.append((head, None))

        before_files: set[str] = set()
        with suppress(OSError):
            before_files = {
                f.name for f in folder.iterdir() if not is_linklike(f) and f.is_file() and not is_internal(Path(f.name))
            }

        results = [
            self._run_par2_set(main, par2_cmd, folder, set_info=set_info, analysis=analysis)
            for main, set_info in work_items
        ]
        repaired = any(r.status == "repaired" for r in results)
        if repaired and self.remover is not None:
            with suppress(OSError):
                for entry in sorted(folder.iterdir()):
                    if (
                        entry.name not in before_files
                        and not is_linklike(entry)
                        and entry.is_file()
                        and not is_internal(Path(entry.name))
                        and entry.suffix.lower() != ".par2"
                    ):
                        self.remover.record_generated(entry, "par2_repaired_output")
        bad = [r for r in results if r.status not in ("verified", "repaired")]
        if bad:
            # Damage outranks a tool error: it is the one the user can act on (re-download).
            worst = next((r for r in bad if r.status == "damaged"), bad[0])
            self.last_par2 = worst
            return False
        self.last_par2 = Par2Outcome(
            "repaired" if repaired else "verified",
            "par2_repaired" if repaired else "par2_verified",
            f"{len(results)} PAR2 set(s)",
        )
        return True

    def _run_par2_set(
        self,
        main: Path,
        par2_cmd: list[str],
        folder: Path,
        *,
        set_info: Par2SetInfo | None = None,
        analysis: Par2FolderAnalysis | None = None,
    ) -> Par2Outcome:
        """Verify first. Only a repairable set can start a mutating pass."""
        use_candidates = False
        target_args: list[str] = ["*"]
        try:
            all_files = [f for f in folder.iterdir() if f.is_file() and not is_internal(Path(f.name))]
            if set_info is not None:
                set_files = [f for f in set_info.par2_files if f.exists()]
                cands = analysis.candidates_by_set.get(set_info.set_id, ()) if analysis is not None else ()
                existing_cands = [f for f in cands if f.exists()]
                if analysis is not None and analysis.all_unidentified_accounted and existing_cands:
                    main_stem = par2_set_name(main.name)
                    extra_names: list[str] = []
                    seen_names: set[str] = {main.name}
                    for pf in set_files:
                        if pf.name not in seen_names and par2_set_name(pf.name) != main_stem:
                            seen_names.add(pf.name)
                            extra_names.append(pf.name)
                    for cand in existing_cands:
                        if cand.name not in seen_names:
                            seen_names.add(cand.name)
                            extra_names.append(cand.name)
                    if extra_names:
                        target_args = extra_names
                        use_candidates = True
                if use_candidates:
                    protected_bytes = sum(f.stat().st_size for f in set_files) + sum(
                        f.stat().st_size for f in existing_cands
                    )
                else:
                    protected_bytes = sum(f.stat().st_size for f in all_files)
            else:
                set_files = [
                    f
                    for f in all_files
                    if f.suffix.lower() == ".par2" and par2_set_name(f.name) == par2_set_name(main.name)
                ]
                # PAR2 reads every protected target file (and recovery blocks), so timeout scales
                # with the folder's data rather than the parity files alone.
                protected_bytes = sum(f.stat().st_size for f in all_files)
            if not use_candidates and any(is_linklike(entry) for entry in folder.iterdir()):
                explicit = [f.name for f in sorted(all_files) if not is_linklike(f) and f.name != main.name]
                if explicit:
                    target_args = explicit
        except OSError:
            set_files, protected_bytes = [main], 0
        par2_timeout = SafetyLimits.calculate_par2_timeout(protected_bytes)
        logging.info(
            f"PAR2 verify/repair: {main.name} ({len(set_files)} par2 files, {protected_bytes / 1048576:.1f}MiB data)"
        )

        # A repair command can rename damaged volumes before writing replacements.
        # Keep verification read-only and charge both passes to the same deadline.
        started = time.monotonic()
        budget = float(par2_timeout)

        def invoke(mode: str, seconds: float) -> tuple[bool, str, str, int, EndReason]:
            SubprocessSafety.clear_last_meta()
            ok, out, err, rc = SubprocessSafety.run_with_timeout(
                par2_cmd + [mode, "--", main.name, *target_args],
                timeout=seconds,
                cwd=folder,
                operation=f"PAR2 {'verify' if mode == 'v' else 'repair'}: {main.name}",
                use_temp_files=True,
                process_tracker=self.process_tracker,
                stall_seconds=self._stall_seconds(),
            )

            meta = SubprocessSafety.get_last_meta()
            reason = infer_end_reason(
                self.process_tracker,
                code=rc,
                success=ok,
                meta_end_reason=meta.end_reason if meta is not None else None,
            )
            return ok, out, err, rc, reason

        success, stdout, stderr, code, end_reason = invoke("v", budget)
        if code == 1 and end_reason == "exit":
            lines, machine_error = _strip_par2_diagnostic_lines(stdout, stderr)
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                end_reason = "cap"
            elif machine_error is None and "cancelled." not in "\n".join(lines):
                success, stdout, stderr, code, end_reason = invoke("r", remaining)
        elapsed = time.monotonic() - started
        status, reason_code, detail, evidence = classify_par2_evidence(
            stdout or "",
            stderr or "",
            code,
            success,
            end_reason=end_reason,
            duration_s=elapsed,
        )
        if status in ("verified", "repaired"):
            logging.info(f"PAR2 {status} {main.name} in {elapsed:.1f}s")
        else:
            log_error(
                what_failed=f"PAR2 could not verify {main.name}",
                reason=detail,
                action="Check the source set for partial repairs. Extraction still checks each file with 7-Zip.",
                location=folder,
                details=f"Exit code: {code}\nStdout: {(stdout or '')[-300:]}\nStderr: {(stderr or '')[:300]}",
            )
        return Par2Outcome(status, reason_code, f"{main.name}: {detail}", evidence=evidence)

    def remove_par2_files(self, folder: Path) -> None:
        """Remove a folder's ``.par2`` files once its content has been verified and extracted."""
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            return
        for file in entries:
            if file.is_file() and not is_linklike(file) and file.suffix.lower() == ".par2":
                self._delete_path(file, extraction_verified=True)

    def _delete_path(self, file: Path, extraction_verified: bool) -> None:
        """Remove one archive-related file through the run's Remover, with lock retries.

        ``extraction_verified`` must be True only when the set's content has been
        extracted (or, for ``.par2`` files, the content was verified and is out).
        Without a Remover nothing is removed: a library caller that forgot to set
        one must not fall back to a silent permanent unlink.
        """
        if not extraction_verified or not is_archive_related(file):
            logging.error(f"Refusing to remove {file}: its content has not been extracted and verified")
            return
        if self.enforcer:
            try:
                if not self.enforcer.enforce_delete(file, extraction_verified=extraction_verified):
                    return
            except Exception as e:
                logging.error(f"Safety check prevented deletion of {file}: {e}")
                return
        if self.remover is None:
            logging.error(f"Refusing to remove {file}: no remover configured for this run")
            return
        if file.exists():
            writer = probe_writer(file)
            if writer.status == "active":
                logging.warning(f"Refusing to remove {file}: active writer detected ({writer.reason})")
                return

        for attempt in range(3):
            try:
                self.remover.remove(file, "archive_cleanup")
                logging.info(f"Removed file: {file}")
                return
            except PermissionError:
                if attempt < 2:
                    logging.warning(f"File locked (attempt {attempt + 1}/3): {file}")
                    time.sleep(1)
                else:
                    logging.error(f"Could not {self.remover.mode} locked file {file} after 3 attempts")
            except Exception as e:
                logging.error(f"Failed to remove file {file}: {e}")
                return

    def _validate_archive_paths(
        self,
        archive_file: Path,
        target_folder: Path,
        sevenzip_cmd: list[str],
        *,
        compressed_bytes: int | None = None,
    ) -> bool:
        """
        Validate all paths in archive to prevent path traversal attacks.

        SECURITY: Checks that all files in the archive would extract to within target_folder.
        Rejects archives containing:
        - Absolute paths (C:\\, /, etc.)
        - Parent directory references (../)
        - Symbolic links pointing outside target

        Args:
            archive_file: Archive file to validate
            target_folder: Intended extraction directory
            sevenzip_cmd: 7z command to use for listing
            compressed_bytes: Total compressed size across archive volumes for ratio checks

        Returns:
            True if archive is safe to extract, False if malicious paths detected
        """
        try:
            # SECURITY: Stream the full `7z l -slt` technical listing so link
            # metadata (`Symbolic Link`, `Hard Link`, POSIX `Mode`, and `Attributes`)
            # is always inspected before extraction and no entry hidden in the middle
            # of a multi-megabyte listing can be missed.
            target_folder_resolved = target_folder.resolve()
            unsafe: dict[str, str] = {}
            unsafe_password: dict[str, str] = {}
            dangerous = set(dangerous_extensions(self.config))
            saw_separator = [False]
            current_record: dict[str, str] = {}
            unpacked_state: dict[str, int] = {"bytes": 0, "entries": 0}
            max_entries = _int_config(self.config, "max_archive_entries", 50000)
            max_ratio = _int_config(self.config, "max_decompression_ratio", 100)
            archive_size_bytes = compressed_bytes if compressed_bytes is not None and compressed_bytes > 0 else 0
            if archive_size_bytes <= 0:
                with suppress(OSError):
                    archive_size_bytes = archive_file.stat().st_size

            def flush_record() -> bool:
                if not current_record:
                    return True
                rec = dict(current_record)
                current_record.clear()

                file_path = rec.get("Path")
                if file_path is None or not file_path:
                    unsafe["reason"] = "malformed 7z technical listing: archive entry missing Path"
                    return False

                link_reason = _slt_link_reason(
                    rec.get("Attributes", ""),
                    rec.get("Mode", ""),
                    rec.get("Symbolic Link", ""),
                    rec.get("Hard Link", ""),
                )
                if link_reason:
                    unsafe["reason"] = link_reason
                    return False

                unpacked_state["entries"] += 1
                if max_entries > 0 and unpacked_state["entries"] > max_entries:
                    unsafe["reason"] = (
                        f"archive entry count exceeds safety limit ({unpacked_state['entries']} > {max_entries})"
                    )
                    unsafe["bomb"] = "1"
                    return False

                size_text = rec.get("Size", "").strip()
                if size_text:
                    if not size_text.isdigit():
                        unsafe["reason"] = f"malformed 7z entry size ({size_text[:40]})"
                        return False
                    unpacked_state["bytes"] += int(size_text)
                    if (
                        max_ratio > 0
                        and archive_size_bytes > 0
                        and unpacked_state["bytes"] > _BOMB_RATIO_MIN_UNPACKED_BYTES
                        and (unpacked_state["bytes"] / archive_size_bytes) > max_ratio
                    ):
                        ratio = unpacked_state["bytes"] / archive_size_bytes
                        unsafe["reason"] = (
                            f"archive decompression ratio {ratio:.1f}x exceeds safety limit ({max_ratio}x)"
                        )
                        unsafe["bomb"] = "1"
                        return False

                reason = containment_violation(file_path, target_folder_resolved)
                if reason:
                    unsafe["reason"] = reason
                    return False
                normalized_rel = normalize_member_path(file_path)
                if normalized_rel and is_internal(Path(normalized_rel)):
                    unsafe["reason"] = f"internal state path {file_path}"
                    return False
                if _has_dangerous_segment(file_path, dangerous):
                    unsafe["reason"] = f"dangerous member {file_path}"
                    unsafe["dangerous"] = "1"
                    return False
                return True

            def check_line(line: str) -> bool:
                raw = line.rstrip("\r\n")
                stripped = raw.strip()
                low = stripped.lower()
                if not saw_separator[0]:
                    if "wrong password" in low or "encrypted archive" in low:
                        unsafe_password["seen"] = "1"
                    if _SEVENZIP_SEPARATOR_RE.match(raw):
                        saw_separator[0] = True
                        current_record.clear()
                    return True

                if not stripped or _SEVENZIP_SEPARATOR_RE.match(raw):
                    return flush_record()

                if "wrong password" in low or "encrypted archive" in low:
                    unsafe_password["seen"] = "1"

                if " = " in raw:
                    key, val = raw.split(" = ", 1)
                elif raw.endswith(" ="):
                    key, val = raw[:-2], ""
                else:
                    if not current_record and low.startswith(
                        ("warnings:", "errors:", "sub items errors:", "archives with errors:")
                    ):
                        return True
                    unsafe["reason"] = f"malformed 7z technical listing line ({stripped[:120]})"
                    return False

                key = key.strip()
                if not key:
                    unsafe["reason"] = f"malformed 7z technical listing key ({stripped[:120]})"
                    return False
                if key in current_record:
                    if key == "Path":
                        if not flush_record():
                            return False
                    else:
                        unsafe["reason"] = f"malformed 7z technical listing: duplicate field {key}"
                        return False
                current_record[key] = val
                return True

            list_start = time.time()
            SubprocessSafety.clear_last_meta()
            success, stderr_sample, code = SubprocessSafety.run_with_line_handler(
                sevenzip_cmd + ["l", "-slt", "-p-", "--", str(archive_file.resolve())],
                timeout=30,  # Listing should be fast
                line_handler=check_line,
                operation=f"Archive path validation: {archive_file.name}",
                process_tracker=self.process_tracker,
                stall_seconds=min(30.0, self._stall_seconds()),
            )
            list_elapsed = time.time() - list_start
            meta = SubprocessSafety.get_last_meta()

            if not unsafe:
                flush_record()
            if success and code == 0 and not unsafe and not unsafe_password and not saw_separator[0]:
                unsafe["reason"] = "malformed 7z technical listing: missing member separator"

            if unsafe:
                logging.error(f"SECURITY: Archive contains {unsafe['reason']}")
                if unsafe.get("bomb"):
                    self._last_path_check = "archive_bomb_limit"
                elif unsafe.get("dangerous"):
                    self._last_path_check = "archive_dangerous_member"
                self._last_path_evidence = ToolEvidence(
                    "7z", code, "exit", "not_judged", unsafe["reason"], list_elapsed
                )
                return False

            end_reason = infer_end_reason(
                self.process_tracker,
                code=code,
                success=success,
                meta_end_reason=meta.end_reason if meta is not None else None,
            )
            stderr_text = stderr_sample or ""
            stderr_lower = stderr_text.lower()

            if end_reason == "cancel" or code == 255 or "break signaled" in stderr_lower:
                logging.warning(f"Archive listing cancelled for {archive_file.name}")
                self._last_path_check = "archive_cancelled"
                self._last_path_evidence = ToolEvidence(
                    "7z", code, "cancel", "cancelled", "7-Zip listing stopped on cancel", list_elapsed
                )
                return False

            if end_reason in ("stall", "cap") or (not success and code == -1):
                logging.warning(f"Archive listing timed out for {archive_file.name}")
                self._last_path_check = "archive_list_timeout"
                self._last_path_evidence = ToolEvidence(
                    "7z", code, end_reason, "machine_failure", "7-Zip listing timed out", list_elapsed
                )
                return False

            sys_err = _extract_7z_system_error("", stderr_text)
            if sys_err is not None or any(
                m in stderr_lower for m in ("permission denied", "access is denied", "input/output error")
            ):
                detail = sys_err or stderr_text.strip()[:160]
                logging.warning(f"Archive listing hit OS/permission error for {archive_file.name}: {detail}")
                self._last_path_check = "archive_unreadable"
                self._last_path_evidence = ToolEvidence("7z", code, end_reason, "machine_failure", detail, list_elapsed)
                return False

            if any(k in stderr_lower for k in ("wrong password", "encrypted archive", "enter password")):
                unsafe_password["seen"] = "1"
            if unsafe_password:
                logging.warning(f"{archive_file.name} is password-protected (encrypted headers) - not extracting")
                self._last_path_check = "archive_password"
                self._last_path_evidence = ToolEvidence(
                    "7z", code, end_reason, "positive_damage", "Archive is password-protected", list_elapsed
                )
                return False

            if not success or code != 0:
                list_diags = _extract_7z_diagnostics("", stderr_text)
                list_joined = "\n".join(list_diags)
                damage_marker = next(
                    (
                        m
                        for m in (
                            "can not open the file as archive",
                            "cannot open the file as archive",
                            "is not archive",
                            "unexpected end of archive",
                            "headers error",
                            "missing volume",
                            "data error",
                            "crc failed",
                        )
                        if m in list_joined or m in stderr_lower
                    ),
                    "",
                )
                if damage_marker:
                    logging.warning(f"Could not list archive contents for {archive_file.name} - not extracting")
                    self._last_path_check = "archive_unlistable"
                    self._last_path_evidence = ToolEvidence(
                        "7z", code, end_reason, "positive_damage", damage_marker, list_elapsed
                    )
                else:
                    detail = stderr_text.strip()[:160] or f"7z listing exited {code} without archive error"
                    logging.warning(f"Archive listing failed without damage evidence for {archive_file.name}: {detail}")
                    self._last_path_check = "archive_list_error"
                    self._last_path_evidence = ToolEvidence("7z", code, end_reason, "not_judged", detail, list_elapsed)
                return False

            if unpacked_state["entries"] > 0:
                self._last_unpacked_bytes = unpacked_state["bytes"]

            # Every line in the full (untruncated) listing passed validation.
            return True

        except Exception as e:
            logging.error(f"Error validating archive paths for {archive_file.name}: {e}")
            self._last_path_check = "archive_list_error"
            self._last_path_evidence = ToolEvidence("7z", None, "error", "machine_failure", str(e)[:160])
            return False  # Fail closed on errors
