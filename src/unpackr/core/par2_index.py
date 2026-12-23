"""Pure-Python PAR 2.0 index and SFV reader from the PAR 2.0 specification.

Reads packet headers, Main, FileDesc, UniFileN, and RecvSlic metadata with
per-packet MD5 verification and strict bounds so Unpackr can predict PAR2
repairs, identify renamed obfuscated files by 16 KiB MD5, detect missing
final archive volumes, and narrow multi-set par2 repair candidate lists.

PAR2 remains the actual repair engine (External Tool Boundary); damaged,
unrecognized, or untrusted packets are ignored safely and fall back to ``*``.
"""

from __future__ import annotations

import hashlib
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from unpackr.utils.filesystem_policy import (
    containment_violation,
    contains_control_characters,
    has_parent_traversal,
    is_absolute_member_path,
    is_linklike,
    normalize_member_path,
)

PAR2_MAGIC = b"PAR2\x00PKT"
_HEADER_STRUCT = struct.Struct("<8sQ16s16s16s")
_HEADER_SIZE = _HEADER_STRUCT.size  # 64 bytes
_TYPE_MAIN = b"PAR 2.0\x00Main\x00\x00\x00\x00"
_TYPE_FILEDESC = b"PAR 2.0\x00FileDesc"
_TYPE_UNIFILEN = b"PAR 2.0\x00UniFileN"
_TYPE_RECVSLIC = b"PAR 2.0\x00RecvSlic"

_MAX_PACKET_BYTES = 256 * 1024 * 1024
_MAX_METADATA_BODY_BYTES = 1024 * 1024
_MAX_PACKETS_PER_FILE = 100_000
_MAX_FILES_PER_SET = 10_000
_MAX_RESYNC_SEEKS = 512
_CHUNK_BYTES = 64 * 1024
_HASH_16K_BYTES = 16 * 1024
_MAX_SFV_BYTES = 1024 * 1024
_PAR2_VOL_RE = re.compile(r"\.vol\d+[+-]\d+\.par2$", re.IGNORECASE)
_SFV_CRC_RE = re.compile(r"^[0-9a-fA-F]{8}$")


@dataclass(frozen=True)
class Par2FileEntry:
    """One file described by a PAR 2.0 recovery set."""

    file_id: bytes
    name: str
    length: int
    md5_16k: bytes
    md5_full: bytes
    is_recovery: bool = True


@dataclass(frozen=True)
class Par2SetInfo:
    """Validated PAR 2.0 recovery set parsed from one or more ``.par2`` files."""

    set_id: bytes
    head_file: Path
    par2_files: tuple[Path, ...]
    slice_size: int
    files: tuple[Par2FileEntry, ...]
    recovery_blocks: int


@dataclass(frozen=True)
class Par2FolderAnalysis:
    """Folder-level completeness, rename matching, and repairability from PAR2 indexes."""

    sets: tuple[Par2SetInfo, ...] = ()
    planned_renames: dict[Path, tuple[str, Par2SetInfo]] = field(default_factory=dict[Path, tuple[str, Par2SetInfo]])
    missing_by_set: dict[bytes, tuple[str, ...]] = field(default_factory=dict[bytes, tuple[str, ...]])
    needed_blocks_by_set: dict[bytes, int] = field(default_factory=dict[bytes, int])
    can_repair_by_set: dict[bytes, bool] = field(default_factory=dict[bytes, bool])
    candidates_by_set: dict[bytes, tuple[Path, ...]] = field(default_factory=dict[bytes, tuple[Path, ...]])
    all_unidentified_accounted: bool = False

    def set_for_filenames(self, names: set[str]) -> Par2SetInfo | None:
        """Return the Par2SetInfo protecting any filename in ``names`` (case-insensitive)."""
        lows = {n.lower() for n in names}
        for s in self.sets:
            if any(f.name.lower() in lows or Path(f.name).name.lower() in lows for f in s.files):
                return s
        return None


@dataclass
class _MutableSetState:
    set_id: bytes
    par2_files: list[Path] = field(default_factory=list[Path])
    slice_size: int = 0
    recovery_file_ids: tuple[bytes, ...] = ()
    non_recovery_file_ids: tuple[bytes, ...] = ()
    file_descs: dict[bytes, tuple[str, int, bytes, bytes]] = field(
        default_factory=dict[bytes, tuple[str, int, bytes, bytes]]
    )
    unicode_names: dict[bytes, str] = field(default_factory=dict[bytes, str])
    recovery_exponents: set[int] = field(default_factory=set[int])


def _safe_rel_name(raw_name: str, folder: Path) -> str | None:
    cleaned = (raw_name or "").rstrip("\x00").strip()
    if not cleaned or contains_control_characters(cleaned):
        return None
    if is_absolute_member_path(cleaned) or has_parent_traversal(cleaned):
        return None
    if containment_violation(cleaned, folder) is not None:
        return None
    normalized = normalize_member_path(cleaned).lstrip("./")
    if not normalized or normalized == ".":
        return None
    return normalized


def _md5_16k(path: Path) -> bytes | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(_HASH_16K_BYTES)
        return hashlib.md5(data, usedforsecurity=False).digest()
    except OSError:
        return None


def _resync_magic(fh: BinaryIO, start_pos: int, file_size: int) -> int | None:
    """Scan forward from ``start_pos`` for the next ``PAR2\\x00PKT`` header."""
    seek_fn = fh.seek
    read_fn = fh.read
    pos = start_pos
    overlap = len(PAR2_MAGIC) - 1
    while pos < file_size:
        seek_fn(pos)
        buf = read_fn(_CHUNK_BYTES)
        if not buf:
            return None
        idx = buf.find(PAR2_MAGIC)
        if idx != -1:
            return pos + idx
        if len(buf) < _CHUNK_BYTES:
            return None
        pos += _CHUNK_BYTES - overlap
    return None


def _verify_and_read_body(
    fh: BinaryIO,
    packet_md5: bytes,
    set_id: bytes,
    packet_type: bytes,
    body_len: int,
    *,
    stream_only: bool,
) -> tuple[bool, bytes]:
    read_fn = fh.read
    digest = hashlib.md5(set_id + packet_type, usedforsecurity=False)
    if not stream_only:
        body = read_fn(body_len)
        if len(body) != body_len:
            return False, b""
        digest.update(body)
        return digest.digest() == packet_md5, body

    # For RecvSlic packets: read only the 4-byte exponent, stream-hash remaining body.
    head_bytes = b""
    remaining = body_len
    if remaining >= 4:
        head_bytes = read_fn(4)
        if len(head_bytes) != 4:
            return False, b""
        digest.update(head_bytes)
        remaining -= 4
    while remaining > 0:
        chunk = read_fn(min(_CHUNK_BYTES, remaining))
        if not chunk:
            return False, b""
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.digest() == packet_md5, head_bytes


def _scan_par2_file(par2_path: Path, folder: Path, sets: dict[bytes, _MutableSetState]) -> bool:
    """Parse valid packets in one ``.par2`` file into ``sets``."""
    try:
        if is_linklike(par2_path) or not par2_path.is_file():
            return False
        file_size = par2_path.stat().st_size
    except OSError:
        return False

    if file_size < _HEADER_SIZE:
        return False

    parsed_any = False
    packets_seen = 0
    resyncs = 0
    try:
        with par2_path.open("rb") as fh:
            pos = 0
            while pos + _HEADER_SIZE <= file_size and packets_seen < _MAX_PACKETS_PER_FILE:
                fh.seek(pos)
                hdr = fh.read(_HEADER_SIZE)
                if len(hdr) != _HEADER_SIZE:
                    break
                magic, length, pkt_md5, set_id, pkt_type = _HEADER_STRUCT.unpack(hdr)
                if magic != PAR2_MAGIC:
                    resyncs += 1
                    if resyncs > _MAX_RESYNC_SEEKS:
                        break
                    nxt = _resync_magic(fh, pos + 1, file_size)
                    if nxt is None:
                        break
                    pos = nxt
                    continue

                if length < _HEADER_SIZE or length % 4 != 0 or length > _MAX_PACKET_BYTES or pos + length > file_size:
                    resyncs += 1
                    if resyncs > _MAX_RESYNC_SEEKS:
                        break
                    nxt = _resync_magic(fh, pos + 8, file_size)
                    if nxt is None:
                        break
                    pos = nxt
                    continue

                body_len = length - _HEADER_SIZE
                stream_only = pkt_type == _TYPE_RECVSLIC or body_len > _MAX_METADATA_BODY_BYTES
                ok, body = _verify_and_read_body(fh, pkt_md5, set_id, pkt_type, body_len, stream_only=stream_only)
                if not ok:
                    resyncs += 1
                    if resyncs > _MAX_RESYNC_SEEKS:
                        break
                    nxt = _resync_magic(fh, pos + 8, file_size)
                    if nxt is None:
                        break
                    pos = nxt
                    continue

                packets_seen += 1
                parsed_any = True
                pos += length

                state = sets.get(set_id)
                if state is None:
                    state = _MutableSetState(set_id=set_id)
                    sets[set_id] = state
                if par2_path not in state.par2_files:
                    state.par2_files.append(par2_path)

                if pkt_type == _TYPE_MAIN and len(body) >= 12:
                    slice_size, rec_count = struct.unpack_from("<QI", body, 0)
                    rem = len(body) - 12
                    if slice_size > 0 and slice_size % 4 == 0 and rem % 16 == 0:
                        total_ids = rem // 16
                        if rec_count <= total_ids <= _MAX_FILES_PER_SET:
                            all_ids = tuple(body[12 + i * 16 : 12 + (i + 1) * 16] for i in range(total_ids))
                            state.slice_size = slice_size
                            state.recovery_file_ids = all_ids[:rec_count]
                            state.non_recovery_file_ids = all_ids[rec_count:]
                elif pkt_type == _TYPE_FILEDESC and len(body) > 56:
                    file_id = body[0:16]
                    md5_full = body[16:32]
                    md5_16k = body[32:48]
                    file_len = struct.unpack_from("<Q", body, 48)[0]
                    raw_name = body[56:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                    safe_name = _safe_rel_name(raw_name, folder)
                    if safe_name is not None and len(state.file_descs) < _MAX_FILES_PER_SET:
                        state.file_descs[file_id] = (safe_name, file_len, md5_16k, md5_full)
                elif pkt_type == _TYPE_UNIFILEN and len(body) > 16:
                    file_id = body[0:16]
                    raw_u = body[16:].decode("utf-16-le", errors="replace").split("\x00", 1)[0]
                    safe_u = _safe_rel_name(raw_u, folder)
                    if safe_u is not None:
                        state.unicode_names[file_id] = safe_u
                elif pkt_type == _TYPE_RECVSLIC and body_len > 4 and len(body) == 4:
                    (exponent,) = struct.unpack_from("<I", body, 0)
                    state.recovery_exponents.add(exponent)
    except OSError:
        return parsed_any
    return parsed_any


def _pick_head_file(par2_files: list[Path]) -> Path:
    index = sorted(f for f in par2_files if not _PAR2_VOL_RE.search(f.name))
    if index:
        return index[0]
    return min(par2_files, key=lambda f: (f.stat().st_size if f.exists() else 0, f.name))


def inspect_par2_folder(
    folder: Path,
    *,
    unrecognised: list[Path] | None = None,
) -> Par2FolderAnalysis:
    """Inspect all ``.par2`` indexes in ``folder`` and cross-reference disk files."""
    try:
        entries = sorted(
            f for f in folder.iterdir() if f.is_file() and not is_linklike(f) and not f.name.startswith(".unpackr-")
        )
    except OSError:
        return Par2FolderAnalysis()

    par2_files = [f for f in entries if f.suffix.lower() == ".par2"]
    if not par2_files:
        return Par2FolderAnalysis()

    raw_sets: dict[bytes, _MutableSetState] = {}
    for pf in par2_files:
        _scan_par2_file(pf, folder, raw_sets)

    built_sets: list[Par2SetInfo] = []
    for state in raw_sets.values():
        if state.slice_size <= 0 or not state.par2_files or not state.file_descs:
            continue
        ordered_ids: list[bytes] = []
        seen_ids: set[bytes] = set()
        for fid in (*state.recovery_file_ids, *state.non_recovery_file_ids, *state.file_descs.keys()):
            if fid not in seen_ids and fid in state.file_descs:
                seen_ids.add(fid)
                ordered_ids.append(fid)
        rec_set = set(state.recovery_file_ids)
        file_entries: list[Par2FileEntry] = []
        for fid in ordered_ids:
            ascii_name, length, md5_16k, md5_full = state.file_descs[fid]
            final_name = state.unicode_names.get(fid, ascii_name)
            file_entries.append(
                Par2FileEntry(
                    file_id=fid,
                    name=final_name,
                    length=length,
                    md5_16k=md5_16k,
                    md5_full=md5_full,
                    is_recovery=(fid in rec_set) or not state.recovery_file_ids,
                )
            )
        head = _pick_head_file(state.par2_files)
        built_sets.append(
            Par2SetInfo(
                set_id=state.set_id,
                head_file=head,
                par2_files=tuple(sorted(state.par2_files)),
                slice_size=state.slice_size,
                files=tuple(file_entries),
                recovery_blocks=len(state.recovery_exponents),
            )
        )

    if not built_sets:
        return Par2FolderAnalysis()

    built_sets.sort(key=lambda s: s.head_file.name.lower())

    non_par2_files = [f for f in entries if f.suffix.lower() != ".par2"]
    by_name_exact: dict[str, Path] = {f.name: f for f in non_par2_files}
    by_name_lower: dict[str, Path] = {f.name.lower(): f for f in non_par2_files}
    size_index: dict[int, list[Path]] = {}
    for f in non_par2_files:
        with_size = -1
        try:
            with_size = f.stat().st_size
        except OSError:
            continue
        size_index.setdefault(with_size, []).append(f)

    # Index target entries by exact size to hash only potential matches by 16 KiB MD5.
    md5_cache: dict[Path, bytes | None] = {}
    matched_direct: set[Path] = set()
    planned_renames: dict[Path, tuple[str, Par2SetInfo]] = {}
    missing_by_set: dict[bytes, tuple[str, ...]] = {}
    needed_blocks_by_set: dict[bytes, int] = {}
    can_repair_by_set: dict[bytes, bool] = {}
    candidates_by_set: dict[bytes, tuple[Path, ...]] = {}

    def _find_on_disk(rel_name: str) -> Path | None:
        direct = folder / rel_name
        try:
            cur = direct
            while cur != folder:
                if is_linklike(cur):
                    return None
                parent = cur.parent
                if parent == cur:
                    return None
                cur = parent
            if direct.is_file():
                return direct
        except OSError:
            pass
        leaf = Path(rel_name).name
        if leaf in by_name_exact:
            return by_name_exact[leaf]
        return by_name_lower.get(leaf.lower())

    for s in built_sets:
        missing_names: list[str] = []
        needed_blocks = 0
        candidates: list[Path] = []
        seen_cands: set[Path] = set()

        for fentry in s.files:
            on_disk = _find_on_disk(fentry.name)
            if on_disk is not None:
                matched_direct.add(on_disk)
                if on_disk not in seen_cands:
                    seen_cands.add(on_disk)
                    candidates.append(on_disk)
                try:
                    actual_size = on_disk.stat().st_size
                except OSError:
                    actual_size = -1
                if fentry.is_recovery and actual_size >= 0 and actual_size != fentry.length:
                    missing_names.append(fentry.name)
                    if s.slice_size > 0:
                        delta = abs(fentry.length - actual_size)
                        needed_blocks += max(1, (delta + s.slice_size - 1) // s.slice_size)
                continue

            # Look for an obfuscated/renamed file matching (length, md5_16k).
            matched_obf: Path | None = None
            for cand in size_index.get(fentry.length, ()):
                if cand in planned_renames:
                    continue
                if cand not in md5_cache:
                    md5_cache[cand] = _md5_16k(cand)
                if md5_cache[cand] == fentry.md5_16k:
                    matched_obf = cand
                    break

            if matched_obf is not None:
                planned_renames[matched_obf] = (fentry.name, s)
                if matched_obf not in seen_cands:
                    seen_cands.add(matched_obf)
                    candidates.append(matched_obf)
            else:
                if not fentry.is_recovery:
                    continue
                missing_names.append(fentry.name)
                if fentry.length > 0 and s.slice_size > 0:
                    needed_blocks += (fentry.length + s.slice_size - 1) // s.slice_size

        missing_by_set[s.set_id] = tuple(missing_names)
        needed_blocks_by_set[s.set_id] = needed_blocks
        can_repair_by_set[s.set_id] = (
            bool(missing_names) and s.recovery_blocks >= needed_blocks and s.recovery_blocks > 0
        )
        candidates_by_set[s.set_id] = tuple(candidates)

    if unrecognised is not None:
        all_accounted = all(f in planned_renames or f in matched_direct for f in unrecognised)
    else:
        remaining = [
            f
            for f in non_par2_files
            if f not in matched_direct and f not in planned_renames and f.suffix.lower() != ".sfv"
        ]
        all_accounted = not remaining

    return Par2FolderAnalysis(
        sets=tuple(built_sets),
        planned_renames=planned_renames,
        missing_by_set=missing_by_set,
        needed_blocks_by_set=needed_blocks_by_set,
        can_repair_by_set=can_repair_by_set,
        candidates_by_set=candidates_by_set,
        all_unidentified_accounted=all_accounted,
    )


def read_sfv_files(folder: Path) -> set[str]:
    """Return expected volume/file names listed in valid ``.sfv`` files in ``folder``."""
    names: set[str] = set()
    try:
        sfvs = sorted(
            f
            for f in folder.iterdir()
            if f.is_file() and not is_linklike(f) and f.suffix.lower() == ".sfv" and not f.name.startswith(".unpackr-")
        )
    except OSError:
        return names

    for sfv in sfvs:
        try:
            if sfv.stat().st_size > _MAX_SFV_BYTES:
                continue
            text = sfv.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(";"):
                continue
            parts = line.rsplit(maxsplit=1)
            if len(parts) != 2 or not _SFV_CRC_RE.match(parts[1]):
                continue
            safe = _safe_rel_name(parts[0], folder)
            if safe is not None:
                names.add(Path(safe).name)
    return names


def set_key_for_archive_member(name: str) -> str | None:
    """Return normalized archive base key for matching missing PAR2/SFV members to ArchiveSet."""
    lower = name.lower()
    if m := re.match(r"^(?P<base>.+\.7z)\.\d{3}$", lower):
        return m.group("base")
    if m := re.match(r"^(?P<base>.+)\.part\d{1,5}\.rar$", lower):
        return f"{m.group('base')}.rar"
    if m := re.match(r"^(?P<base>.+)\.r\d{2}$", lower):
        return f"{m.group('base')}.rar"
    if m := re.match(r"^(?P<base>.+)\.z\d{2}$", lower):
        return f"{m.group('base')}.zip"
    if lower.endswith((".7z", ".rar", ".zip")):
        return lower
    return None
