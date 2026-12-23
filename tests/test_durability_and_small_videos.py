"""Regression tests for Wave 1: crash-safe directory fsyncs (#73), durable cross-device moves (#74), and valid small videos (#67)."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from unpackr.core.config import Config
from unpackr.core.remover import QUARANTINE_DIR, Remover, RunJournal, restore_run
from unpackr.core.video_processor import VideoProcessor
from unpackr.utils.defensive import ErrorRecovery
from unpackr.utils.filesystem_policy import fsync_dir
from unpackr.utils.run_state import RunState

FFMPEG = shutil.which("ffmpeg")


def test_prepare_syncs_the_pending_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #73 check: RunJournal.prepare() syncs the directory on POSIX."""
    if os.name == "nt":
        pytest.skip("Windows cannot open a directory for os.fsync")
    synced: list[bool] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    RunJournal(tmp_path, "20261222-000000Z").prepare({"op": "quarantined", "src": "a", "dst": "b"})
    assert True in synced


def test_journal_and_run_state_call_fsync_dir_on_posix_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercises directory fsync call sequence on POSIX across prepare, complete, append, and RunState."""
    import types

    calls: list[str] = []
    fake_os = types.SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=0,
        open=lambda path, flags: 99,
        fsync=lambda fd: calls.append(f"fsync:{fd}"),
        close=lambda fd: calls.append(f"close:{fd}"),
    )
    monkeypatch.setattr("unpackr.utils.filesystem_policy.os", fake_os)

    journal = RunJournal(tmp_path, "20261222-000000Z")
    action_id = journal.prepare({"op": "quarantined", "src": "a.nfo", "dst": "q/a.nfo"})
    assert len(calls) >= 2
    before_complete = len(calls)
    journal.complete(action_id, {"op": "quarantined", "src": "a.nfo", "dst": "q/a.nfo"})
    # complete() writes sidecar + creates .jsonl (both trigger directory fsync)
    assert len(calls) >= before_complete + 4

    before_state = len(calls)
    state = RunState(path=tmp_path / ".unpackr-state.json")
    state.mark_completed(tmp_path / "Done")
    assert len(calls) >= before_state + 2


def test_fsync_dir_ignores_unsupported_filesystem_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unpackr.utils.filesystem_policy.os.name", "posix")
    monkeypatch.setattr("unpackr.utils.filesystem_policy.os.open", lambda _p, _f: 123)
    closed: list[int] = []
    monkeypatch.setattr("unpackr.utils.filesystem_policy.os.close", lambda fd: closed.append(fd))

    def fail_einval(_fd: int) -> None:
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr("unpackr.utils.filesystem_policy.os.fsync", fail_einval)
    fsync_dir(tmp_path)  # Should warn/debug and return cleanly
    assert closed == [123]


def test_cross_device_move_syncs_the_copy_before_deleting_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #74 check: cross-device move syncs copied bytes before unlinking source."""
    src = tmp_path / "in" / "v.mkv"
    src.parent.mkdir()
    src.write_bytes(b"x" * 4096)
    (tmp_path / "lib").mkdir()
    events: list[object] = []
    real_rename, real_fsync, real_unlink = os.rename, os.fsync, os.unlink

    def rename(a: object, b: object, *args: object, **kwargs: object) -> None:
        if os.fspath(a) == os.fspath(src):  # type: ignore[arg-type]
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(a, b, *args, **kwargs)  # type: ignore[arg-type]

    def fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def unlink(path: object, *args: object, **kwargs: object) -> None:
        events.append(("unlink", os.fspath(path)))  # type: ignore[arg-type]
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "unlink", unlink)
    dst = tmp_path / "lib" / "v.mkv"
    assert ErrorRecovery.safe_move(src, dst)
    assert "fsync" in events
    assert events.index("fsync") < events.index(("unlink", os.fspath(src)))
    assert not src.exists()
    assert dst.read_bytes() == b"x" * 4096


def test_restore_run_uses_durable_cross_device_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #74: restore_run syncs cross-device copies before unlinking destination/quarantine."""
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    orig = src_dir / "movie.mkv"
    moved = dst_dir / "movie.mkv"
    moved.write_bytes(b"video-bytes" * 200)

    remover = Remover("quarantine", source_root=src_dir, run_id="20261222-000001Z")
    st = moved.stat()
    assert remover.journal is not None
    remover.journal.write(
        {
            "op": "moved",
            "src": str(orig),
            "dst": str(moved),
            "reason": "video_moved",
            "bytes": st.st_size,
            "mtime": st.st_mtime,
        }
    )

    events: list[object] = []
    real_rename, real_fsync, real_unlink = os.rename, os.fsync, os.unlink

    def rename(a: object, b: object, *args: object, **kwargs: object) -> None:
        if os.fspath(a) == os.fspath(moved):  # type: ignore[arg-type]
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(a, b, *args, **kwargs)  # type: ignore[arg-type]

    def fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def unlink(path: object, *args: object, **kwargs: object) -> None:
        events.append(("unlink", os.fspath(path)))  # type: ignore[arg-type]
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "unlink", unlink)

    res = restore_run(src_dir, "20261222-000001Z")
    assert res.restored == [str(orig)]
    assert "fsync" in events
    assert events.index("fsync") < events.index(("unlink", os.fspath(moved)))
    assert orig.read_bytes() == b"video-bytes" * 200
    assert not moved.exists()
    assert not (src_dir / QUARANTINE_DIR / "20261222-000001Z").exists()


def test_real_small_valid_video_under_1mb_moves_end_to_end(tmp_path: Path) -> None:
    """Issue #67: a real valid video under 1 MiB passes ffmpeg validation and moves cleanly."""
    if FFMPEG is None:
        pytest.skip("ffmpeg not available")
    src = tmp_path / "src"
    rel = src / "Small.Film.2024"
    dst = tmp_path / "dst"
    rel.mkdir(parents=True)
    dst.mkdir()
    clip = rel / "Small.Film.2024.mp4"
    proc = subprocess.run(
        [
            FFMPEG,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x240:r=10",
            "-t",
            "15",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "35",
            str(clip),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not clip.is_file():
        pytest.skip(f"ffmpeg could not encode test clip: {proc.stderr[:200]}")
    assert clip.stat().st_size < 1024 * 1024

    vp = VideoProcessor(Config())
    assert vp.check_video_health(clip) is True
    assert vp.last_verdict is not None
    assert vp.last_verdict.reason_code == "video_ok"

    run = subprocess.run(
        [sys.executable, "-m", "unpackr", "--source", str(src), "--destination", str(dst), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert (dst / "Small.Film.2024.mp4").is_file()
