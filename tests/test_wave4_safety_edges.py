"""Focused unit tests for SubprocessSafety helpers and edge branches."""

from __future__ import annotations

import io
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from unpackr.utils import safety
from unpackr.utils.safety import SubprocessSafety


def test_terminate_active_edges() -> None:
    assert SubprocessSafety.terminate_active(None) is False
    tracker = SimpleNamespace(active_process=None)
    assert SubprocessSafety.terminate_active(tracker) is False

    events: list[str] = []

    class FakeProc:
        def terminate(self) -> None:
            events.append("terminate")

        def kill(self) -> None:
            events.append("kill")

    tracker.active_process = FakeProc()
    assert SubprocessSafety.terminate_active(tracker, force=False) is True
    assert SubprocessSafety.terminate_active(tracker, force=True) is True
    assert events == ["terminate", "kill"]

    class BrokenProc:
        def terminate(self) -> None:
            raise OSError("dead")

        def kill(self) -> None:
            raise OSError("dead")

    tracker.active_process = BrokenProc()
    assert SubprocessSafety.terminate_active(tracker) is False


def test_watch_dir_signature_drain_stream_and_io_total(tmp_path: Path) -> None:
    assert safety._watch_dir_signature(None) == (0, 0, 0)
    assert safety._watch_dir_signature(tmp_path / "missing") == (0, 0, 0)

    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.bin").write_bytes(b"12345")
    count, total, mtime = safety._watch_dir_signature(tmp_path)
    assert count == 1
    assert total == 5
    assert mtime > 0

    lock = threading.Lock()
    safety._drain_stream(None, [], [0], lock)
    text_chunks: list[str] = []
    text_bytes = [0]
    safety._drain_stream(io.StringIO("line1\nline2\n"), text_chunks, text_bytes, lock)
    assert "".join(text_chunks) == "line1\nline2\n"
    assert text_bytes[0] > 0

    raw_chunks: list[str] = []
    raw_bytes = [0]
    wrapper = io.TextIOWrapper(io.BytesIO(b"hello utf8"), encoding="utf-8")
    safety._drain_stream(wrapper, raw_chunks, raw_bytes, lock)
    assert "".join(raw_chunks) == "hello utf8"
    assert raw_bytes[0] == len(b"hello utf8")

    assert safety._sample_io_total(None) == 0
    assert safety._sample_io_total(0) == 0
    assert safety._sample_io_total(999_999_999) == 0


def test_run_with_line_handler_early_stop_expected_codes_and_timeout(tmp_path: Path, monkeypatch) -> None:
    seen: list[str] = []

    def stop_on_second(line: str) -> bool:
        seen.append(line)
        return len(seen) < 2

    ok, _stderr, code = SubprocessSafety.run_with_line_handler(
        [sys.executable, "-c", "print('one'); print('two'); print('three')"],
        timeout=10,
        line_handler=stop_on_second,
        cwd=tmp_path,
        operation="line-stop",
    )
    assert ok is True
    assert code == 0
    assert seen == ["one", "two"]

    ok_expected, _stderr2, code2 = SubprocessSafety.run_with_line_handler(
        [sys.executable, "-c", "import sys; sys.exit(2)"],
        timeout=10,
        line_handler=lambda _l: True,
        expected_codes=[2],
        operation="expected-nonzero",
    )
    assert ok_expected is False
    assert code2 == 2

    ok_timeout, stderr_timeout, code_timeout = SubprocessSafety.run_with_line_handler(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout=0.1,
        line_handler=lambda _l: True,
        operation="short-cap",
    )
    assert ok_timeout is False
    assert code_timeout == -1
    assert "timeout" in stderr_timeout.lower()

    def boom(*_args, **_kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "Popen", boom)
    ok_err, err_msg, code_err = SubprocessSafety.run_with_line_handler(
        ["nonexistent"],
        timeout=5,
        line_handler=lambda _l: True,
        operation="popen-error",
    )
    assert ok_err is False
    assert code_err == -1
    assert "spawn failed" in err_msg
