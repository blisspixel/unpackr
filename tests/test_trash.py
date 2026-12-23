"""Cross-platform unit tests for utils/trash.py safety guards and collision handling."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from unpackr.utils import trash


def _fake_ctypes_for_windows(*, drive_type: int = 3, op_result: int = 0, aborted: bool = False):
    calls: list[dict[str, object]] = []

    class _Structure:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)
            self._kwargs = kwargs

    class _FakeKernel32:
        def GetDriveTypeW(self, root: str) -> int:
            calls.append({"drive_root": root, "drive_type": drive_type})
            return drive_type

    class _FakeShell32:
        def SHFileOperationW(self, op_ref):
            op = op_ref._obj
            op.fAnyOperationsAborted = aborted
            calls.append({"pFrom": op.pFrom, "fFlags": op.fFlags, "wFunc": op.wFunc})
            return op_result

    wintypes = SimpleNamespace(
        HWND=object,
        UINT=object,
        LPCWSTR=object,
        BOOL=object,
    )
    fake_ctypes = SimpleNamespace(
        Structure=_Structure,
        c_uint16=object,
        c_void_p=object,
        sizeof=lambda _t: 8,
        byref=lambda obj: SimpleNamespace(_obj=obj),
        windll=SimpleNamespace(kernel32=_FakeKernel32(), shell32=_FakeShell32()),
        wintypes=wintypes,
    )
    return fake_ctypes, calls


def test_send_to_trash_missing_path_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        trash.send_to_trash(tmp_path / "missing.txt")


def test_windows_recycle_guards_unc_wildcards_remote_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "video.mkv"
    target.write_bytes(b"v")

    with pytest.raises(trash.TrashError, match="NUL or wildcard"):
        trash._windows_recycle(tmp_path / "bad*.mkv")

    fake_ctypes_unc, _ = _fake_ctypes_for_windows(drive_type=3)

    class _FakeUncAbs:
        anchor = r"\\nas\share\\"

        def __str__(self) -> str:
            return r"\\nas\share\video.mkv"

    with monkeypatch.context() as m:
        m.setitem(sys.modules, "ctypes", fake_ctypes_unc)
        m.setattr(Path, "absolute", lambda _s: _FakeUncAbs())
        with pytest.raises(trash.TrashError, match="UNC"):
            trash._windows_recycle(target)

    # Removable / remote drives refused so SHFileOperationW never silently nukes them.
    class _FakeDriveAbs:
        anchor = "Z:\\"

        def __init__(self, orig: Path) -> None:
            self._orig = orig

        def __str__(self) -> str:
            return str(self._orig)

    for bad_drive in (2, 4, 5, 6):
        fake_c, calls = _fake_ctypes_for_windows(drive_type=bad_drive)
        with monkeypatch.context() as m:
            m.setitem(sys.modules, "ctypes", fake_c)
            m.setattr(Path, "absolute", lambda s: _FakeDriveAbs(s))
            with pytest.raises(trash.TrashError, match="non-fixed drive"):
                trash._windows_recycle(target)
        assert len(calls) == 1 and "pFrom" not in calls[0]

    # Nonzero shell32 return raises TrashError.
    fake_fail, _ = _fake_ctypes_for_windows(drive_type=3, op_result=1223, aborted=False)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "ctypes", fake_fail)
        with pytest.raises(trash.TrashError, match="code 1223"):
            trash._windows_recycle(target)

    # Fixed drive success: remove file inside fake SHFileOperationW so os.path.lexists becomes False.
    fake_ok, ok_calls = _fake_ctypes_for_windows(drive_type=3, op_result=0, aborted=False)

    def _delete_in_sh(op_ref):
        target.unlink()
        op = op_ref._obj
        ok_calls.append({"pFrom": op.pFrom})
        return 0

    fake_ok.windll.shell32.SHFileOperationW = _delete_in_sh
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "ctypes", fake_ok)
        res = trash.send_to_trash(target, platform="win32")
    assert res == Path("$Recycle.Bin") / "video.mkv"
    assert not target.exists()


def test_freedesktop_trash_home_cross_device_retry_and_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src" / "movie.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"abc")
    xdg_data = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setattr(trash, "_posix_uid", lambda: 1000)

    # Mock st_dev/st_uid/st_mode cleanly across platforms including Windows.
    def fake_stat(path_obj, follow_symlinks=True):
        return SimpleNamespace(st_dev=10, st_uid=1000, st_mode=0o700)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(
        Path, "stat", lambda _self, follow_symlinks=True: SimpleNamespace(st_dev=10, st_uid=1000, st_mode=0o700)
    )
    monkeypatch.setattr(Path, "lstat", lambda _self: SimpleNamespace(st_dev=10, st_uid=1000, st_mode=0o700))

    # First O_EXCL collides, second succeeds.
    orig_open = os.open
    attempts = {"n": 0}

    def retrying_open(path_arg, flags, mode=0o777):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise FileExistsError("race")
        return orig_open(path_arg, flags, mode)

    monkeypatch.setattr(os, "open", retrying_open)
    dest = trash.send_to_trash(src, platform="linux")
    assert attempts["n"] == 2
    assert dest.read_bytes() == b"abc"
    assert not src.exists()

    # Cross-device branch + rollback on rename failure
    ext_file = tmp_path / "mount" / "sub" / "clip.mkv"
    ext_file.parent.mkdir(parents=True)
    ext_file.write_bytes(b"ext")
    mount_root = tmp_path / "mount"

    def dev_for(p: Path) -> int:
        p_str = str(p)
        return 20 if str(mount_root) in p_str else 10

    monkeypatch.setattr(
        os, "stat", lambda p, follow_symlinks=True: SimpleNamespace(st_dev=dev_for(Path(p)), st_uid=1000, st_mode=0o700)
    )
    monkeypatch.setattr(
        Path, "stat", lambda s, follow_symlinks=True: SimpleNamespace(st_dev=dev_for(s), st_uid=1000, st_mode=0o700)
    )
    monkeypatch.setattr(Path, "lstat", lambda s: SimpleNamespace(st_dev=dev_for(s), st_uid=1000, st_mode=0o700))
    monkeypatch.setattr(os, "open", orig_open)

    def fail_rename(_a, _b):
        raise OSError("rename failed")

    monkeypatch.setattr(os, "rename", fail_rename)
    with pytest.raises(trash.TrashError):
        trash.send_to_trash(ext_file, platform="linux")
    assert ext_file.exists()
    # Unlinked orphaned .trashinfo
    assert list((mount_root / ".Trash-1000" / "info").glob("*.trashinfo")) == []


def test_macos_trash_creates_home_trash_and_avoids_collisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(trash, "_posix_uid", lambda: 501)
    monkeypatch.setattr(
        os, "stat", lambda _p, follow_symlinks=True: SimpleNamespace(st_dev=7, st_uid=501, st_mode=0o700)
    )
    monkeypatch.setattr(
        Path, "stat", lambda _s, follow_symlinks=True: SimpleNamespace(st_dev=7, st_uid=501, st_mode=0o700)
    )
    monkeypatch.setattr(Path, "lstat", lambda _s: SimpleNamespace(st_dev=7, st_uid=501, st_mode=0o700))

    f1 = tmp_path / "clip.mkv"
    f1.write_bytes(b"one")
    dst1 = trash.send_to_trash(f1, platform="darwin")
    assert dst1 == fake_home / ".Trash" / "clip.mkv"
    assert dst1.read_bytes() == b"one"

    f2 = tmp_path / "clip.mkv"
    f2.write_bytes(b"two")
    dst2 = trash.send_to_trash(f2, platform="darwin")
    assert dst2 == fake_home / ".Trash" / "clip 2.mkv"
    assert dst2.read_bytes() == b"two"


def test_assert_safe_posix_trash_dir_rejects_wrong_owner_and_group_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "trashdir"
    d.mkdir()
    monkeypatch.setattr(Path, "lstat", lambda _s: SimpleNamespace(st_uid=999, st_mode=0o700))
    with pytest.raises(trash.TrashError, match="not owned"):
        trash._assert_safe_posix_trash_dir(d, 1000)
    monkeypatch.setattr(Path, "lstat", lambda _s: SimpleNamespace(st_uid=1000, st_mode=0o777))
    with pytest.raises(trash.TrashError, match="group/world writable"):
        trash._assert_safe_posix_trash_dir(d, 1000)
