"""
Filesystem quirk policy for cross-platform safety.

Encodes the operator-facing rules for case sensitivity, symlink farms,
non-ASCII paths, and containment checks so destructive paths stay boring
and portable across local disks and NAS mounts.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import stat
import tempfile
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

type NormalizationForm = Literal["NFC", "NFD", "NFKC", "NFKD"]
_REPARSE_FLAG: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)

# Matches both absolute (C:\foo, C:/foo) and drive-relative (C:foo) Windows paths.
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# C0 controls, DEL, C1 controls, and Unicode Bidi direction-override controls.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)


@dataclass(frozen=True)
class FilesystemProbe:
    """Measured characteristics of a working directory."""

    path: str
    case_sensitive: bool
    supports_symlinks: bool
    supports_non_ascii_names: bool
    platform: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_member_path(member: str) -> str:
    """
    Normalize an archive or relative member path for safety checks.

    Converts Windows separators to POSIX, strips redundant dots, and keeps
    the original intent for absolute/drive detection.
    """
    value = (member or "").replace("\\", "/").strip()
    while "//" in value:
        value = value.replace("//", "/")
    return value


def is_absolute_member_path(member: str) -> bool:
    """Return True for POSIX absolute, Windows drive, or UNC-style members."""
    normalized = normalize_member_path(member)
    if not normalized:
        return False
    if normalized.startswith("/") or normalized.startswith("//"):
        return True
    if _WINDOWS_DRIVE_RE.match(normalized):
        return True
    try:
        return Path(normalized).is_absolute() or Path(member).is_absolute()
    except OSError, ValueError:
        return True


def has_parent_traversal(member: str) -> bool:
    """Return True when a member path contains parent-directory references."""
    normalized = normalize_member_path(member)
    if not normalized:
        return False
    return ".." in Path(normalized).parts


def contains_control_characters(value: str) -> bool:
    """Return True when a path/name contains ASCII control characters."""
    return bool(_CONTROL_CHARS_RE.search(value or ""))


def normalize_unicode_name(name: str, *, form: NormalizationForm = "NFC") -> str:
    """
    Normalize Unicode filenames to a stable form.

    NFC is preferred for cross-platform interchange (especially macOS NFD vs
    Linux NFC). Callers that rewrite files should still run Windows-hostile
    character sanitization separately.
    """
    if not name:
        return name
    return unicodedata.normalize(form, name)


def sanitize_windows_reserved_name(name: str) -> str:
    """Append an underscore to a Windows reserved device stem (CON, COM1, etc.)."""
    if not name:
        return name
    stem, dot, rest = name.partition(".")
    if stem.rstrip(". ").casefold() in _WINDOWS_RESERVED_NAMES:
        return f"{stem}_{dot}{rest}" if dot else f"{stem}_"
    return name


def looks_like_case_collision(left: str, right: str) -> bool:
    """
    Return True when two names collide under case-insensitive comparison
    but are not identical on a case-sensitive volume.
    """
    if left == right:
        return False
    return left.casefold() == right.casefold()


def find_case_collisions(names: list[str]) -> list[tuple[str, str]]:
    """Return pairs of names that would collide on case-insensitive volumes."""
    collisions: list[tuple[str, str]] = []
    seen: dict[str, str] = {}
    for name in names:
        key = name.casefold()
        prior = seen.get(key)
        if prior is not None and prior != name:
            collisions.append((prior, name))
        else:
            seen[key] = name
    return collisions


def _direntry_is_linklike(entry: os.DirEntry[str]) -> bool:
    """Return True when a DirEntry is a symlink, junction, or reparse point (fail-closed)."""
    try:
        if entry.is_symlink() or entry.is_junction():
            return True
        if _REPARSE_FLAG:
            st = entry.stat(follow_symlinks=False)
            if getattr(st, "st_file_attributes", 0) & _REPARSE_FLAG:
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def is_linklike(path: Path) -> bool:
    """Return True for symlinks and other reparse-point-like entries.

    Uses a single ``lstat`` call so hot-path checks avoid redundant syscalls.
    A path that does not exist (``FileNotFoundError`` on ``lstat``) is not
    linklike; a dangling symlink still exists to ``lstat`` and is caught via
    ``S_ISLNK``.
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True

    mode = getattr(st, "st_mode", 0)
    if isinstance(mode, int) and stat.S_ISLNK(mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(_REPARSE_FLAG and isinstance(attrs, int) and attrs & _REPARSE_FLAG)


def tree_contains_linklike(root: Path, *, max_entries: int = 10_000) -> bool:
    """
    Walk a tree without following links and report whether any linklike entry exists.

    Uses ``os.scandir`` to reuse directory-entry metadata without redundant ``lstat``
    calls. Bounded by ``max_entries`` to keep preflight cheap on huge folders.
    """
    root = Path(root)
    if is_linklike(root):
        return True

    seen = 0
    stack: list[str] = [os.fspath(root)]
    try:
        while stack:
            current = stack.pop()
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return True
                    if _direntry_is_linklike(entry):
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logging.warning(f"Could not fully inspect tree for linklike entries at {root}: {exc}")
        return True
    return False


def probe_filesystem(path: Path | None = None) -> FilesystemProbe:
    """
    Probe case sensitivity, symlink support, and non-ASCII filename support.

    Uses a temporary subdirectory under ``path`` (or the process temp dir).
    """
    import sys

    base = Path(path) if path is not None else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)

    case_sensitive = True
    supports_symlinks = False
    supports_non_ascii = False

    with tempfile.TemporaryDirectory(prefix=".unpackr-fsprobe-", dir=str(base)) as tmp:
        root = Path(tmp)
        lower = root / "caseprobe.txt"
        lower.write_text("probe", encoding="utf-8")
        upper = root / "CASEPROBE.TXT"
        try:
            upper.write_text("other", encoding="utf-8")
            # Case-sensitive volumes keep both values; case-insensitive volumes overwrite.
            case_sensitive = (
                lower.read_text(encoding="utf-8") == "probe" and upper.read_text(encoding="utf-8") == "other"
            )
        except OSError:
            case_sensitive = False

        link = root / "link-probe"
        target = root / "link-target"
        target.write_text("t", encoding="utf-8")
        try:
            link.symlink_to(target)
            supports_symlinks = link.is_symlink()
        except OSError:
            supports_symlinks = False

        unicode_name = root / "café-тест.txt"
        try:
            unicode_name.write_text("ok", encoding="utf-8")
            supports_non_ascii = unicode_name.is_file() and unicode_name.read_text(encoding="utf-8") == "ok"
        except OSError:
            supports_non_ascii = False

    return FilesystemProbe(
        path=str(base.resolve()),
        case_sensitive=case_sensitive,
        supports_symlinks=supports_symlinks,
        supports_non_ascii_names=supports_non_ascii,
        platform=sys.platform,
    )


def _delete_dir_scandir(dir_path: str) -> None:
    with os.scandir(dir_path) as it:
        entries = list(it)
    for entry in entries:
        if _direntry_is_linklike(entry):
            raise OSError(f"Refusing to traverse symlink or junction: {entry.path}")
        if entry.is_dir(follow_symlinks=False):
            _delete_dir_scandir(entry.path)
        else:
            os.unlink(entry.path)
    os.rmdir(dir_path)


def delete_tree_safely(root: Path) -> None:
    """Recursively delete ``root`` without ever traversing symlinks or NTFS junctions."""
    if is_linklike(root):
        raise OSError(f"Refusing to delete symlink or junction: {root}")
    try:
        st = root.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        root.unlink()
        return
    _delete_dir_scandir(os.fspath(root))


def containment_violation(member: str, target_folder: Path) -> str | None:
    """
    Return a reason string when extracting ``member`` would escape ``target_folder``.

    Returns None when the member is safe.
    """
    if contains_control_characters(member):
        return f"control characters in path: {member!r}"
    if is_absolute_member_path(member):
        return f"absolute path: {member}"
    if has_parent_traversal(member):
        return f"parent directory reference: {member}"

    normalized = normalize_member_path(member)
    if not normalized:
        return None
    # Reject NTFS Alternate Data Streams (e.g. video.mp4:evil:$DATA) or drive colons in segments.
    if ":" in normalized:
        return f"colon/stream syntax in path: {member}"
    # Reject Windows reserved device names (CON, NUL, PRN, AUX, COM1-9, LPT1-9) in any segment.
    for part in Path(normalized).parts:
        base_stem = part.rstrip(". ").split(".", 1)[0].casefold()
        if base_stem in _WINDOWS_RESERVED_NAMES:
            return f"reserved Windows device name in path: {member}"

    try:
        target_resolved = target_folder.resolve()
        would_extract_to = (target_folder / Path(normalized)).resolve()
        would_extract_to.relative_to(target_resolved)
    except ValueError:
        return f"would extract outside target: {member}"
    except OSError as exc:
        return f"path validation error for {member}: {exc}"
    return None


_IGNORED_DIR_FSYNC_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        errno.EBADF,
        errno.EPERM,
        errno.EROFS,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if isinstance(code, int)
)


def fsync_dir(path: Path) -> None:
    """Flush directory metadata on POSIX so renames and creates survive power loss.

    Windows does not allow opening a directory handle with ``os.open`` for
    ``os.fsync``, so this is a no-op on Windows. Filesystems that reject
    directory ``fsync`` with ``EINVAL``/``ENOTSUP``/``EROFS`` log a debug note
    and continue; unexpected I/O errors are raised to the caller.
    """
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in _IGNORED_DIR_FSYNC_ERRNOS:
            logging.debug(f"Directory fsync unsupported for {path}: {exc}")
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in _IGNORED_DIR_FSYNC_ERRNOS:
            logging.debug(f"Directory fsync ignored for {path}: {exc}")
            return
        raise
    finally:
        os.close(fd)
