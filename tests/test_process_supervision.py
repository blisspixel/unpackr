"""Tests for Wave 3 (#70): progress-based subprocess supervision, process-group ownership, and Ctrl+C cancel safety."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

psutil = pytest.importorskip("psutil")

import unpackr.cli as unpackr_cli
from unpackr.core.archive_processor import ArchiveSet
from unpackr.core.config import Config
from unpackr.core.remover import Remover
from unpackr.core.video_processor import VideoProcessor
from unpackr.utils.safety import SubprocessSafety


class _Tracker:
    def __init__(self) -> None:
        self.active_process = None
        self.cancellation_requested = False


def test_stalled_subprocess_killed_within_stall_window(tmp_path: Path) -> None:
    """A child that stops producing output or I/O is stopped once stall_seconds elapses."""
    script = tmp_path / "hang.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    started = time.monotonic()
    ok, _out, err, code = SubprocessSafety.run_with_timeout(
        [sys.executable, "-u", str(script)],
        timeout=60,
        operation="Hung child",
        use_temp_files=True,
        stall_seconds=0.7,
    )
    elapsed = time.monotonic() - started
    meta = SubprocessSafety.get_last_meta()

    assert ok is False
    assert code == -1
    assert "stall" in err.lower()
    assert meta is not None and meta.end_reason == "stall"
    assert elapsed < 5.0


def test_slow_progressing_subprocess_outlives_stall_window_and_completes(tmp_path: Path) -> None:
    """A slow child emitting progress continuously finishes past stall_seconds (both temp-file and pipe modes)."""
    script = tmp_path / "slow_ok.py"
    script.write_text(
        "import sys, time\nfor i in range(8):\n    sys.stdout.write(f'tick {i}\\n')\n    sys.stdout.flush()\n    time.sleep(0.25)\n",
        encoding="utf-8",
    )

    for use_temp in (True, False):
        ok, out, _err, code = SubprocessSafety.run_with_timeout(
            [sys.executable, "-u", str(script)],
            timeout=30,
            operation="Slow healthy child",
            use_temp_files=use_temp,
            stall_seconds=1.0,
        )
        meta = SubprocessSafety.get_last_meta()
        assert ok is True
        assert code == 0
        assert "tick 7" in out
        assert meta is not None and meta.end_reason == "exit"


def test_watch_dir_file_growth_keeps_silent_extraction_alive(tmp_path: Path) -> None:
    """Silent child writing bytes to stage watch_dir resets stall timer and finishes cleanly."""
    stage = tmp_path / "stage"
    stage.mkdir()
    script = tmp_path / "silent_writer.py"
    script.write_text(
        f"""import time
from pathlib import Path
p = Path({repr(str(stage / "out.bin"))})
with p.open("wb") as f:
    for _ in range(8):
        f.write(b"x" * 1024)
        f.flush()
        time.sleep(0.25)
""",
        encoding="utf-8",
    )

    ok, _out, _err, code = SubprocessSafety.run_with_timeout(
        [sys.executable, str(script)],
        timeout=30,
        operation="Silent stage writer",
        use_temp_files=True,
        stall_seconds=1.0,
        watch_dir=stage,
    )
    meta = SubprocessSafety.get_last_meta()
    assert ok is True
    assert code == 0
    assert meta is not None and meta.end_reason == "exit"


def test_terminate_active_kills_child_and_descendants_leaving_zero_orphans(tmp_path: Path) -> None:
    """Cancelling via SubprocessSafety.terminate_active terminates both direct child and spawned grandchild."""
    pid_file = tmp_path / "grandchild.pid"
    child_script = tmp_path / "spawner.py"
    child_script.write_text(
        f"""import subprocess, sys, time
from pathlib import Path
grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path({repr(str(pid_file))}).write_text(str(grand.pid), encoding="utf-8")
time.sleep(60)
""",
        encoding="utf-8",
    )

    tracker = _Tracker()
    result_box: list[tuple[bool, str, str, int]] = []
    meta_box: list[object] = []

    def worker() -> None:
        res = SubprocessSafety.run_with_timeout(
            [sys.executable, str(child_script)],
            timeout=60,
            operation="Tracked spawner",
            use_temp_files=True,
            process_tracker=tracker,
            stall_seconds=30,
        )
        result_box.append(res)
        meta_box.append(SubprocessSafety.get_last_meta())

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    deadline = time.monotonic() + 10.0
    while (not pid_file.exists() or tracker.active_process is None) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists() and tracker.active_process is not None
    grand_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert psutil.pid_exists(grand_pid)

    tracker.cancellation_requested = True
    assert SubprocessSafety.terminate_active(tracker) is True
    t.join(timeout=8.0)
    assert not t.is_alive()

    meta = meta_box[0] if meta_box else None
    assert meta is not None and getattr(meta, "end_reason", None) == "cancel"
    assert result_box and result_box[0][0] is False

    # Grandchild must not linger after group/job termination.
    cleanup_deadline = time.monotonic() + 5.0
    while psutil.pid_exists(grand_pid) and time.monotonic() < cleanup_deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(grand_pid)


def test_cancel_during_archive_listing_par2_extract_and_demux_never_deletes(tmp_path: Path) -> None:
    """Simulated Ctrl+C across all 4 tool steps holds every file and produces zero damaged deletions."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    rel = src / "Release.Cancel"
    rel.mkdir(parents=True)
    dst.mkdir()

    vol = rel / "movie.7z"
    par = rel / "movie.par2"
    vid = rel / "movie.mkv"
    vol.write_bytes(b"7zdata")
    par.write_bytes(b"par2data")
    vid.write_bytes(b"v" * (2 * 1024 * 1024))

    # Fake long-running tool shim
    shim = tmp_path / "sleep_tool.py"
    shim.write_text("import sys, time\ntime.sleep(30)\n", encoding="utf-8")

    # 1. Cancel during archive listing
    app = unpackr_cli.UnpackrApp(Config())
    app.remover = Remover("quarantine", source_root=src, run_id="cancel-list")
    app.file_handler.remover = app.remover
    app.archive_processor.remover = app.remover
    app.archive_processor.system_check.get_tool_command = lambda key: [sys.executable, str(shim)]

    def cancel_soon() -> None:
        deadline = time.monotonic() + 5.0
        while app.active_process is None and time.monotonic() < deadline:
            time.sleep(0.02)
        app.cancellation_requested = True
        SubprocessSafety.terminate_active(app)

    threading.Thread(target=cancel_soon, daemon=True).start()
    app.process_folder(rel, dst, 1, 1)

    assert vol.exists() and par.exists() and vid.exists()
    assert app.damaged == []
    assert app.stats["videos_corrupt"] == 0
    assert not list((dst).iterdir())

    # 2. Cancel during video demux holds video as video_cancelled (not corrupt)
    app2 = unpackr_cli.UnpackrApp(Config())
    app2.remover = Remover("quarantine", source_root=src, run_id="cancel-vid")
    app2.file_handler.remover = app2.remover
    vp = VideoProcessor(Config(), process_tracker=app2)

    meta_script = tmp_path / "ffmpeg_shim.py"
    meta_script.write_text(
        """import sys, time
if "-progress" in sys.argv:
    time.sleep(30)
sys.stderr.write("Duration: 00:05:00.00, bitrate: 2000 kb/s\\nStream #0:0: Video: h264, 1920x1080\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    vp.system_check.get_tool_command = lambda key: [sys.executable, str(meta_script)]

    def cancel_demux() -> None:
        deadline = time.monotonic() + 5.0
        while app2.active_process is None and time.monotonic() < deadline:
            time.sleep(0.02)
        # Wait briefly until demux (2nd call) starts if 1st already ran
        time.sleep(0.15)
        app2.cancellation_requested = True
        SubprocessSafety.terminate_active(app2)

    threading.Thread(target=cancel_demux, daemon=True).start()
    assert vp.check_video_health(vid) is False
    assert vp.last_verdict is not None
    assert vp.last_verdict.category == "held"
    assert vp.last_verdict.reason_code == "video_cancelled"
    assert vid.exists()

    # 3. Cancel during PAR2 repair holds as par2_cancelled
    app3 = unpackr_cli.UnpackrApp(Config())
    app3.archive_processor.system_check.get_tool_command = lambda key: [sys.executable, str(shim)]

    def cancel_app(target_app: unpackr_cli.UnpackrApp) -> None:
        deadline = time.monotonic() + 5.0
        while target_app.active_process is None and time.monotonic() < deadline:
            time.sleep(0.02)
        target_app.cancellation_requested = True
        SubprocessSafety.terminate_active(target_app)

    threading.Thread(target=cancel_app, args=(app3,), daemon=True).start()
    assert app3.archive_processor.process_par2_files(rel) is False
    assert app3.archive_processor.last_par2.status == "cancelled"
    assert app3.archive_processor.last_par2.reason_code == "par2_cancelled"

    # 4. Cancel during 7z extraction holds as archive_cancelled and cleans staging dir
    app4 = unpackr_cli.UnpackrApp(Config())
    app4.archive_processor.system_check.get_tool_command = lambda key: [sys.executable, str(shim)]
    app4.archive_processor._validate_archive_paths = lambda *_a, **_k: True  # type: ignore[method-assign]
    threading.Thread(target=cancel_app, args=(app4,), daemon=True).start()
    out4 = app4.archive_processor._process_archive_set(ArchiveSet("movie.7z", "7z", [vol], first=vol), rel)
    assert (out4.status, out4.reason_code) == ("held", "archive_cancelled")
    assert vol.exists()
    assert not any(p.name.startswith(".unpackr-x-") for p in rel.iterdir())


def test_config_validates_tool_stall_seconds() -> None:
    ok, _ = Config.validate_dict({"tool_stall_seconds": 120})
    assert ok is True
    bad, errs = Config.validate_dict({"tool_stall_seconds": 1})
    assert bad is False
    assert any("tool_stall_seconds" in e for e in errs)
    assert Config().tool_stall_seconds == 120
