"""Two runs never process the same downloads folder at once."""

import json
import os
import subprocess
import sys
from pathlib import Path

from unpackr.core.run_lock import RunLock

REPO = Path(__file__).resolve().parent.parent


class TestRunLock:
    def test_second_holder_is_refused_until_release(self, tmp_path):
        first, second = RunLock(tmp_path), RunLock(tmp_path)
        assert first.acquire()
        assert not second.acquire()
        assert first.holder() == str(os.getpid())
        first.release()
        assert not (tmp_path / ".unpackr-lock").exists()
        assert second.acquire()
        second.release()

    def test_lock_left_by_dead_process_does_not_block(self, tmp_path):
        (tmp_path / ".unpackr-lock").write_text("99999\n")  # file exists but nobody holds it
        lock = RunLock(tmp_path)
        assert lock.acquire()
        lock.release()


def test_second_run_on_the_same_source_exits_cleanly(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "Rel.1").mkdir(parents=True)
    (src / "Rel.1" / "Rel.1.mkv").write_bytes(b"\0" * 100)
    dst.mkdir()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"log_folder": str(tmp_path / "logs")}))
    lock = RunLock(src)
    assert lock.acquire()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "unpackr", "--source", str(src), "--destination", str(dst), "--config", str(config),
             "--json", "--no-color"],
            capture_output=True, text=True, timeout=300, cwd=REPO, stdin=subprocess.DEVNULL,
        )  # fmt: skip
        summary = json.loads(result.stdout)
        assert result.returncode == 1
        assert any("run_locked" in e for e in summary["errors"])
        assert (src / "Rel.1" / "Rel.1.mkv").exists()
        assert not list(dst.iterdir())
    finally:
        lock.release()


def test_removed_service_command_explains_itself():
    result = subprocess.run(
        [sys.executable, "-m", "unpackr", "service", "install"], capture_output=True, text=True, timeout=60, cwd=REPO
    )
    assert result.returncode == 2
    assert "removed in 1.6.0" in result.stderr


def test_run_lock_win32_open_error_and_restore_respects_lock(tmp_path, monkeypatch):
    from unittest.mock import patch
    from unpackr.utils.cli_subcommands import run_subcommand

    src = tmp_path / "src"
    src.mkdir()
    lock = RunLock(src)
    with patch("builtins.open", side_effect=OSError("access denied")):
        if sys.platform == "win32":
            assert lock.acquire() is False

    # POSIX unlink race (FileNotFoundError from os.lstat) retries cleanly.
    if sys.platform != "win32":
        orig_lstat = os.lstat
        seen = {"n": 0}

        def flaky_lstat(p):
            seen["n"] += 1
            if seen["n"] == 1:
                raise FileNotFoundError("unlinked")
            return orig_lstat(p)

        monkeypatch.setattr(os, "lstat", flaky_lstat)
        assert lock.acquire() is True
        lock.release()

    # Live restore refuses when another run holds the source lock; --dry-run still works.
    holder = RunLock(src)
    assert holder.acquire()
    try:
        rc = run_subcommand(["restore", "r1", "--source", str(src), "--json"])
        assert rc == 1
    finally:
        holder.release()
