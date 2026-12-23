"""
Send files to the desktop trash without third-party dependencies.

- Linux and other freedesktop systems: the XDG Trash specification
  (https://specifications.freedesktop.org/trash-spec/latest/), home trash when
  the file is on the same device, otherwise ``$topdir/.Trash-$uid``.
- macOS: ``~/.Trash`` on the boot volume, ``<volume>/.Trashes/<uid>`` elsewhere.
- Windows: the Recycle Bin through ``SHFileOperationW`` with ``FOF_ALLOWUNDO``.

Every function moves the path (file or directory) and returns where it went.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote


class TrashError(OSError):
    """Raised when a path could not be moved to the trash."""


def _posix_uid() -> int:
    """User id for per-volume trash directories. Windows never reaches this."""
    getuid = cast(Callable[[], int] | None, getattr(os, "getuid", None))
    if getuid is None:
        raise TrashError("a POSIX user id is required for this trash directory")
    return getuid()


def _mount_point(path: Path) -> Path:
    path = path.resolve()
    device = path.stat().st_dev
    while path.parent != path and path.parent.stat().st_dev == device:
        path = path.parent
    return path


def _unique_name(directory: Path, name: str) -> str:
    candidate = name
    stem, dot, suffix = name.partition(".")
    counter = 2
    while os.path.lexists(directory / candidate) or os.path.lexists(
        directory.parent / "info" / f"{candidate}.trashinfo"
    ):
        candidate = f"{stem}.{counter}{dot}{suffix}" if dot else f"{name}.{counter}"
        counter += 1
    return candidate


def _assert_safe_posix_trash_dir(directory: Path, uid: int) -> None:
    """Ensure a POSIX trash directory is not a symlink and is owned by the current user."""
    if directory.is_symlink():
        raise TrashError(f"Refusing symlinked trash directory: {directory}")
    st = directory.lstat()
    if st.st_uid != uid:
        raise TrashError(f"Trash directory not owned by current user: {directory}")
    if st.st_mode & 0o022:
        raise TrashError(f"Trash directory is group/world writable: {directory}")


def _freedesktop_trash(path: Path) -> Path:
    path = path.absolute()
    xdg_raw = os.environ.get("XDG_DATA_HOME", "")
    xdg_path = Path(xdg_raw) if xdg_raw else None
    data_home = xdg_path if (xdg_path is not None and xdg_path.is_absolute()) else (Path.home() / ".local" / "share")
    home_trash = data_home / "Trash"
    home_trash.mkdir(parents=True, exist_ok=True, mode=0o700)
    uid = _posix_uid()
    use_home = os.stat(path, follow_symlinks=False).st_dev == home_trash.stat().st_dev
    if use_home:
        _assert_safe_posix_trash_dir(home_trash, uid)
        trash_root = home_trash
        info_path_value = str(path)
    else:
        resolved_parent = path.parent.resolve()
        topdir = _mount_point(resolved_parent)
        trash_root = topdir / f".Trash-{uid}"
        trash_root.mkdir(exist_ok=True, mode=0o700)
        _assert_safe_posix_trash_dir(trash_root, uid)
        info_path_value = str((resolved_parent / path.name).relative_to(topdir))
    files_dir = trash_root / "files"
    info_dir = trash_root / "info"
    files_dir.mkdir(exist_ok=True, mode=0o700)
    info_dir.mkdir(exist_ok=True, mode=0o700)
    _assert_safe_posix_trash_dir(files_dir, uid)
    _assert_safe_posix_trash_dir(info_dir, uid)

    deletion_date = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    content = f"[Trash Info]\nPath={quote(info_path_value)}\nDeletionDate={deletion_date}\n"
    # The spec requires the info file to be created atomically before the move; retry O_EXCL races.
    name = ""
    info_file: Path | None = None
    fd = -1
    for _ in range(32):
        name = _unique_name(files_dir, path.name)
        candidate_info = info_dir / f"{name}.trashinfo"
        try:
            fd = os.open(candidate_info, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            info_file = candidate_info
            break
        except FileExistsError:
            continue
    if fd < 0 or info_file is None:
        raise TrashError(f"Could not allocate unique .trashinfo entry for {path}")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    target = files_dir / name
    try:
        os.rename(path, target)
    except OSError:
        info_file.unlink(missing_ok=True)
        raise
    return target


def _macos_trash(path: Path) -> Path:
    path = path.absolute()
    uid = _posix_uid()
    home_trash = Path.home() / ".Trash"
    if not home_trash.exists() and not home_trash.is_symlink():
        with contextlib.suppress(OSError):
            home_trash.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (
        home_trash.exists()
        and not home_trash.is_symlink()
        and os.stat(path, follow_symlinks=False).st_dev == home_trash.stat().st_dev
    ):
        _assert_safe_posix_trash_dir(home_trash, uid)
        trash_dir = home_trash
    else:
        trash_dir = _mount_point(path.parent) / ".Trashes" / str(uid)
        trash_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _assert_safe_posix_trash_dir(trash_dir, uid)
    target = trash_dir / path.name
    counter = 2
    while os.path.lexists(target):
        target = trash_dir / f"{path.stem} {counter}{path.suffix}"
        counter += 1
    os.rename(path, target)
    return target


def _windows_recycle(path: Path) -> Path:
    import ctypes
    from ctypes import wintypes

    shfileop_fields: list[tuple[str, Any]] = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = shfileop_fields

    class _SHFILEOPSTRUCTW_PACK1(ctypes.Structure):
        _pack_ = 1
        _fields_ = shfileop_fields

    abs_str = str(path.absolute())
    if any(ch in abs_str for ch in ("\x00", "*", "?")):
        raise TrashError(f"Refusing Recycle Bin call with NUL or wildcard in path: {path!r}")
    if abs_str.startswith("\\\\"):
        raise TrashError(f"Refusing Recycle Bin call on UNC/network path (would permanently delete): {path}")

    windll = getattr(ctypes, "windll", None)
    shell32 = cast(Any, getattr(windll, "shell32", None))
    kernel32 = cast(Any, getattr(windll, "kernel32", None))
    if shell32 is None:
        raise TrashError("Recycle Bin is only available on Windows")

    get_drive_type = cast(Callable[[str], int] | None, getattr(kernel32, "GetDriveTypeW", None))
    anchor = path.absolute().anchor
    if get_drive_type is not None and anchor:
        drive_type = int(get_drive_type(anchor))
        # 2=DRIVE_REMOVABLE, 4=DRIVE_REMOTE, 5=DRIVE_CDROM, 6=DRIVE_RAMDISK
        if drive_type in (2, 4, 5, 6):
            raise TrashError(
                f"Refusing Recycle Bin on non-fixed drive ({anchor}, type {drive_type}); would permanently delete"
            )

    fo_delete = 0x0003
    flags = 0x0040 | 0x0010 | 0x0400 | 0x0004  # ALLOWUNDO | NOCONFIRMATION | NOERRORUI | SILENT
    struct_cls: type[ctypes.Structure] = (
        _SHFILEOPSTRUCTW_PACK1 if ctypes.sizeof(ctypes.c_void_p) == 4 else _SHFILEOPSTRUCTW
    )
    operation = struct_cls(
        hwnd=None,
        wFunc=fo_delete,
        pFrom=abs_str + "\0\0",
        pTo=None,
        fFlags=flags,
        fAnyOperationsAborted=False,
        hNameMappings=None,
        lpszProgressTitle=None,
    )
    result = shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted or os.path.lexists(path):
        raise TrashError(f"Recycle Bin refused {path} (code {result})")
    return Path("$Recycle.Bin") / path.name


def send_to_trash(path: Path, platform: str | None = None) -> Path:
    """Move ``path`` to the desktop trash and return its new location."""
    platform = platform or sys.platform
    if not os.path.lexists(path):
        raise FileNotFoundError(str(path))
    try:
        if platform.startswith("win"):
            return _windows_recycle(path)
        if platform == "darwin":
            return _macos_trash(path)
        return _freedesktop_trash(path)
    except TrashError:
        raise
    except OSError as e:
        raise TrashError(f"Could not move {path} to the trash: {e}") from e
