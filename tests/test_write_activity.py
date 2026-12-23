"""Point-in-time write checks and deterministic paused-writer tests.

Covers:
- Three-state writer probes (``active``, ``no_writer``, ``unknown``) across
  Windows ``CreateFileW``, Linux ``/proc``, and macOS/POSIX ``psutil``.
- Unconditional writer checks regardless of mtime age (paused writers with old
  mtimes are never treated as settled).
- End-to-end archive hold/release, sibling archive progress, mid-flight delete
  boundaries, broken-set and sample-video guards, and mutation-boundary latency.
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import time
import types
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import psutil
import pytest

from unpackr.cli import EXIT_COMPLETED_WITH_ERRORS, UnpackrApp
from unpackr.core.archive_processor import ArchiveOutcome, ArchiveProcessor, ArchiveSet
from unpackr.core.config import Config
from unpackr.core.file_handler import FileHandler
from unpackr.core.remover import Remover
from unpackr.core.video_processor import VideoVerdict
from unpackr.core.write_activity import (
    RECENT_SECONDS,
    WINDOW_SECONDS,
    WRITER_SCAN_SECONDS,
    Activity,
    FileStamp,
    WriterProbe,
    _probe_linux_proc,
    _probe_psutil,
    _probe_windows,
    drifted,
    file_stamp,
    observe,
    observe_many,
    probe_writer,
    probe_writers,
    recheck,
    recheck_many,
    writer_visible,
)
from unpackr.utils.platform_support import resolve_first_available_tool
from unpackr.utils.run_state import RunState, default_state_path

_PRODUCER_SCRIPT = """
import os, sys, zipfile

target = sys.argv[1]
member_name = sys.argv[2]
payload = sys.argv[3].encode("utf-8")
age_seconds = float(sys.argv[4])
mode = sys.argv[5]

if mode == "create_zip":
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(member_name, payload)
elif mode == "create_raw":
    with open(target, "wb") as out:
        out.write(payload)

with open(target, "r+b") as handle:
    if age_seconds > 0:
        old = os.stat(target).st_mtime - age_seconds
        os.utime(target, (old, old))
    sys.stdout.write("READY\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        if line.strip() == "RELEASE":
            break
"""


class _PausedFileProducer:
    """Deterministic subprocess that keeps a file open in write mode until signaled to release."""

    def __init__(
        self,
        target: Path,
        *,
        member_name: str = "payload.txt",
        payload: str = "archive-payload",
        age_seconds: float = 3600.0,
        mode: str = "create_zip",
    ) -> None:
        self.target = target
        self.member_name = member_name
        self.payload = payload
        self.age_seconds = age_seconds
        self.mode = mode
        self._proc: subprocess.Popen[str] | None = None

    def start(self) -> _PausedFileProducer:
        self._proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _PRODUCER_SCRIPT,
                str(self.target),
                self.member_name,
                self.payload,
                str(self.age_seconds),
                self.mode,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self._proc.stdout is not None
        ready = self._proc.stdout.readline().strip()
        if ready != "READY":
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            self.close()
            raise RuntimeError(f"Producer failed to reach READY (got {ready!r}): {stderr}")
        return self

    def release(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("RELEASE\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def close(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def __enter__(self) -> _PausedFileProducer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _age(path: Path, seconds: float) -> None:
    stamp = path.stat().st_mtime - seconds
    os.utime(path, (stamp, stamp))


def _create_closed_zip(path: Path, member_name: str, payload: bytes, *, age_seconds: float = 3600.0) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(member_name, payload)
    if age_seconds > 0:
        _age(path, age_seconds)


def _install_zip_backed_7z_mocks(monkeypatch: pytest.MonkeyPatch, processor: ArchiveProcessor) -> None:
    """Stub 7z listing/extraction with stdlib zipfile so end-to-end tests work without external binaries."""
    monkeypatch.setattr(processor.system_check, "get_tool_command", lambda key: ["fake-7z"] if key == "7z" else None)

    def fake_line_handler(cmd: list[str], timeout: int, line_handler, operation: str = "", **_kwargs):
        del timeout, operation
        archive_path = Path(cmd[-1])
        with zipfile.ZipFile(archive_path, "r") as zf:
            line_handler("   Date      Time    Attr         Size   Compressed  Name")
            line_handler("------------------- ----- ------------ ------------  ------------------------")
            for info in zf.infolist():
                line = f"2026-01-01 00:00:00 ....A {info.file_size:>12d} {info.compress_size:>12d}  {info.filename}"
                if not line_handler(line):
                    return True, "", 0
            line_handler("------------------- ----- ------------ ------------  ------------------------")
        return True, "", 0

    def fake_run_with_timeout(cmd: list[str], **_kwargs):
        out_flag = next(arg for arg in cmd if arg.startswith("-o"))
        out_dir = Path(out_flag[2:])
        archive_path = Path(cmd[-1])
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(out_dir)
        return True, "Everything is Ok", "", 0

    monkeypatch.setattr("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", fake_line_handler)
    monkeypatch.setattr("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", fake_run_with_timeout)
    monkeypatch.setattr("unpackr.core.archive_processor.StateValidator.check_disk_space", lambda *_a, **_k: True)


# ---------------------------------------------------------------------------
# Baseline unit tests (existing contract)
# ---------------------------------------------------------------------------


def test_old_unchanged_file_is_settled_without_extra_sleep(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"old")
    _age(video, 3600)
    slept: list[float] = []
    activity, result = observe(video, probe=lambda: "probed", sleep=slept.append, writers=lambda _path: False)
    assert result == "probed"
    assert activity.state == "settled"
    assert activity.reason == "mtime"
    assert activity.writer_status == "no_writer"
    assert slept == []


def test_growing_file_is_active(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"a")

    def probe() -> str:
        video.write_bytes(b"ab")
        return "grew"

    activity, result = observe(video, probe=probe, writers=lambda _path: False, sleep=lambda _seconds: None)
    assert result == "grew"
    assert activity.state == "active"
    assert activity.reason == "growing"
    assert activity.held


def test_recent_unchanged_file_waits_out_the_window(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"fresh")
    slept: list[float] = []

    def clock() -> float:
        return video.stat().st_mtime + 0.2

    activity, _result = observe(
        video,
        writers=lambda _path: False,
        sleep=slept.append,
        clock=clock,
        monotonic=lambda: 0.0,
        window=WINDOW_SECONDS,
    )
    assert activity.state == "settled"
    assert activity.reason == "window"
    assert activity.writer_status == "no_writer"
    assert slept and abs(slept[0] - WINDOW_SECONDS) < 0.001


def test_visible_writer_holds_before_the_probe(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"open")
    called = {"probe": 0}

    def probe() -> None:
        called["probe"] += 1

    activity, _result = observe(video, probe=probe, writers=lambda _path: True, sleep=lambda _seconds: None)
    assert activity.state == "active"
    assert activity.reason == "writer"
    assert activity.writer_status == "active"
    assert called["probe"] == 0


def test_unreadable_file_is_inconclusive(tmp_path: Path):
    missing = tmp_path / "gone.mkv"
    activity, result = observe(missing, probe=lambda: None, writers=lambda _path: False)
    assert result is None
    assert activity == Activity("inconclusive", "unreadable", None)
    assert activity.held


def test_drifted_catches_a_change_after_the_check(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"before")
    earlier = file_stamp(video)
    assert earlier is not None
    assert drifted(video, earlier, writers=lambda _path: False) is False
    video.write_bytes(b"after-more")
    assert drifted(video, earlier, writers=lambda _path: False) is True


def test_drifted_holds_when_the_stamp_was_never_read(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"x")
    assert drifted(video, None) is True


def test_writer_check_finishes_quickly_for_a_closed_file(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"closed")
    started = time.perf_counter()
    seen = writer_visible(video)
    assert time.perf_counter() - started < 2
    assert seen is not True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reports an open write handle as a sharing violation")
def test_open_handle_is_a_visible_writer(tmp_path: Path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"open")
    if sys.platform != "darwin":
        with video.open("rb"):
            assert writer_visible(video) is False
    with video.open("r+b"):
        assert writer_visible(video) is True


# ---------------------------------------------------------------------------
# Deterministic paused-writer rendezvous tests (Issue #65)
# ---------------------------------------------------------------------------


def test_paused_writer_with_old_mtime_is_held_at_observe_and_mutation_boundary(tmp_path: Path):
    archive = tmp_path / "paused.zip"
    with _PausedFileProducer(archive, member_name="clip.txt", payload="held", age_seconds=3600.0) as producer:
        assert time.time() - archive.stat().st_mtime > RECENT_SECONDS * 100

        probe = probe_writer(archive)
        assert probe.status == "active"
        assert writer_visible(archive) is True

        slept: list[float] = []
        activity, _ = observe(archive, sleep=slept.append)
        assert activity.held is True
        assert activity.state == "active"
        assert activity.reason == "writer"
        assert activity.writer_status == "active"
        assert slept == []

        stamp = file_stamp(archive)
        assert stamp is not None
        boundary = recheck(archive, stamp)
        assert boundary.held is True
        assert boundary.state == "active"
        assert boundary.reason == "writer"
        assert boundary.writer_status == "active"
        assert drifted(archive, stamp) is True

        batched_obs = observe_many([archive], sleep=slept.append)
        assert batched_obs[archive].held is True
        assert batched_obs[archive].reason == "writer"

        batched_recheck = recheck_many({archive: stamp})
        assert batched_recheck[archive].held is True
        assert batched_recheck[archive].reason == "writer"

        producer.release()

    # After release, the same old-mtime archive settles with zero extra sleep.
    slept_after: list[float] = []
    probe_after = probe_writer(archive)
    assert probe_after.status != "active"
    if sys.platform == "win32":
        assert probe_after.status == "no_writer"
        assert probe_after.reason == "no_open_handle"

    activity_after, _ = observe(archive, sleep=slept_after.append)
    assert activity_after.held is False
    assert activity_after.state == "settled"
    assert slept_after == []

    boundary_after = recheck(archive, stamp)
    assert boundary_after.held is False
    assert boundary_after.state == "settled"
    assert drifted(archive, stamp) is False


def test_end_to_end_paused_archive_held_while_settled_sibling_extracts_then_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    release = src / "Mixed.Archive.Release"
    release.mkdir(parents=True)
    dst.mkdir()

    paused_zip = release / "paused.zip"
    settled_zip = release / "settled.zip"
    _create_closed_zip(settled_zip, "settled_movie.mkv", b"settled-video-bytes", age_seconds=3600.0)

    def make_app(*, dry_run: bool = False, resume: bool = False, state: RunState | None = None) -> UnpackrApp:
        app = UnpackrApp(Config())
        app.dry_run = dry_run
        app.resume_enabled = resume
        app.run_state = state
        _install_zip_backed_7z_mocks(monkeypatch, app.archive_processor)
        monkeypatch.setattr(app.video_processor, "probe_duration", lambda _p: 3600.0)

        def fake_health(_p: Path, check_quality: bool = False) -> bool:
            del check_quality
            app.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "3600.0s")
            return True

        monkeypatch.setattr(app.video_processor, "check_video_health", fake_health)
        return app

    state_path = default_state_path(src)

    with _PausedFileProducer(
        paused_zip, member_name="paused_movie.mkv", payload="paused-video-bytes", age_seconds=3600.0
    ) as producer:
        # 1. Dry-run predicts archive_still_writing for paused.zip and leaves both untouched.
        dry_app = make_app(dry_run=True)
        dry_app.work_plan = dry_app.scan_and_plan(src)
        dry_app.run(src, dst)
        dry_errors, _ = dry_app.finish_issues()
        assert any("[archive_still_writing]" in err and "paused.zip" in err for err in dry_errors)
        assert dry_app.file_handler.held_reason(paused_zip) == "archive_still_writing"
        assert paused_zip.exists() and settled_zip.exists()

        # 2. Live run holds paused.zip (exit 3 semantics) while settled.zip extracts & moves cleanly.
        run1_state = RunState(path=state_path)
        run1_state.configure(src, dst)
        app1 = make_app(dry_run=False, state=run1_state)
        app1.work_plan = app1.scan_and_plan(src)
        app1.run(src, dst)
        errors1, _ = app1.finish_issues()

        assert paused_zip.exists(), "paused.zip must remain untouched while writer holds it"
        assert not settled_zip.exists(), "settled.zip must extract and be cleaned up"
        assert (dst / "settled_movie.mkv").exists(), "settled.zip video must progress to destination"
        assert not (dst / "paused_movie.mkv").exists(), "paused.zip must not extract while held"
        assert release.exists(), "folder containing held archive must not be deleted"
        assert app1.file_handler.held_reason(paused_zip) == "archive_still_writing"
        assert any("[archive_still_writing]" in err and "paused.zip" in err for err in errors1)
        assert release in app1.incomplete_folders
        assert not RunState.load(state_path).is_completed(release)
        # Live run exit code contract: non-empty run_errors -> exit 3
        live_exit_code = EXIT_COMPLETED_WITH_ERRORS if errors1 else 0
        assert live_exit_code == 3

        # 3. Release the writer cleanly.
        producer.release()

    # 4. Re-run with --resume: paused.zip now extracts, moves its video, and cleans up cleanly.
    run2_state = RunState.load(state_path)
    app2 = make_app(dry_run=False, resume=True, state=run2_state)
    app2.work_plan = app2.scan_and_plan(src)
    app2.run(src, dst)
    errors2, _ = app2.finish_issues()

    assert errors2 == []
    assert not paused_zip.exists()
    assert (dst / "paused_movie.mkv").exists()
    assert not release.exists()


def test_end_to_end_real_7z_paused_archive_hold_and_release(tmp_path: Path):
    sevenzip = resolve_first_available_tool("7z")
    if not sevenzip:
        if os.environ.get("UNPACKR_REQUIRE_REAL_TOOLS") == "1":
            pytest.fail("7z executable was expected when UNPACKR_REQUIRE_REAL_TOOLS=1")
        pytest.skip("optional external extractor absent on this host")

    folder = tmp_path / "Real7z.Release"
    folder.mkdir()
    paused_zip = folder / "paused.zip"
    settled_zip = folder / "settled.zip"
    _create_closed_zip(settled_zip, "settled.txt", b"ok-from-settled", age_seconds=3600.0)

    processor = ArchiveProcessor(Config())
    processor.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="real-7z-run1")

    with _PausedFileProducer(paused_zip, member_name="paused.txt", payload="ok-from-paused", age_seconds=3600.0) as p:
        assert processor.process_rar_files(folder) is True
        outcomes = {o.name: o for o in processor.last_outcomes}
        assert outcomes["paused.zip"].status == "held"
        assert outcomes["paused.zip"].reason_code == "archive_still_writing"
        assert outcomes["settled.zip"].status == "extracted"
        assert paused_zip.exists()
        assert not (folder / "paused.txt").exists()
        assert not settled_zip.exists()
        assert (folder / "settled.txt").read_bytes() == b"ok-from-settled"
        p.release()

    processor2 = ArchiveProcessor(Config())
    processor2.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="real-7z-run2")
    assert processor2.process_rar_files(folder) is True
    assert [o.status for o in processor2.last_outcomes] == ["extracted"]
    assert not paused_zip.exists()
    assert (folder / "paused.txt").read_bytes() == b"ok-from-paused"


def test_midflight_and_post_extract_delete_boundaries_refuse_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "Midflight.Release"
    folder.mkdir()
    archive = folder / "midflight.zip"
    _create_closed_zip(archive, "inner.txt", b"hello", age_seconds=3600.0)

    # Case 1: Writer opens the archive mid-flight during extraction (keeping exact same old mtime).
    processor = ArchiveProcessor(Config())
    processor.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="midflight-1")
    _install_zip_backed_7z_mocks(monkeypatch, processor)

    producer = _PausedFileProducer(archive, age_seconds=0.0, mode="hold_existing")
    real_run = __import__(
        "unpackr.core.archive_processor", fromlist=["SubprocessSafety"]
    ).SubprocessSafety.run_with_timeout

    def run_and_open_writer(cmd: list[str], **kwargs):
        result = real_run(cmd, **kwargs)
        producer.start()
        return result

    monkeypatch.setattr("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", run_and_open_writer)
    try:
        assert processor.process_rar_files(folder) is False
        assert len(processor.last_outcomes) == 1
        assert processor.last_outcomes[0].status == "held"
        assert processor.last_outcomes[0].reason_code == "archive_still_writing"
        assert archive.exists(), "mid-flight writer must prevent volume deletion"
        assert not (folder / "inner.txt").exists(), "staged output must not be promoted when writer is active"
    finally:
        producer.release()

    # Case 2: Extraction and promotion succeed, then writer opens archive right before _delete_volumes.
    processor2 = ArchiveProcessor(Config())
    processor2.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="midflight-2")
    _install_zip_backed_7z_mocks(monkeypatch, processor2)

    producer2 = _PausedFileProducer(archive, age_seconds=0.0, mode="hold_existing")
    orig_promote = ArchiveProcessor._promote_staged_tree

    def promote_then_open(stage_dir: Path, target_folder: Path, *, protected_names=None) -> None:
        orig_promote(stage_dir, target_folder, protected_names=protected_names)
        producer2.start()

    monkeypatch.setattr(ArchiveProcessor, "_promote_staged_tree", staticmethod(promote_then_open))
    try:
        assert processor2.process_rar_files(folder) is False
        assert len(processor2.last_outcomes) == 1
        assert processor2.last_outcomes[0].status == "held"
        assert processor2.last_outcomes[0].reason_code == "archive_still_writing"
        assert archive.exists(), "delete-boundary recheck must refuse deleting actively held archive"
    finally:
        producer2.release()

    # Case 3: Direct _delete_path refuses removal when an active writer holds the file.
    with _PausedFileProducer(archive, age_seconds=0.0, mode="hold_existing"):
        processor2._delete_path(archive, extraction_verified=True)
        assert archive.exists()


def test_broken_set_removal_and_sample_and_video_boundaries_hold_active_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    folder = tmp_path / "Boundaries.Release"
    dst = tmp_path / "dst"
    folder.mkdir()
    dst.mkdir()

    # 1. _remove_broken_set refuses to delete an archive held open with old mtime.
    broken_zip = folder / "broken.zip"
    with _PausedFileProducer(broken_zip, member_name="x.txt", payload="broken", age_seconds=3600.0):
        app = UnpackrApp(Config())
        app.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="broken-guard")
        app.file_handler.remover = app.remover
        outcome = ArchiveOutcome("broken.zip", "failed", "archive_corrupt", "CRC error", [broken_zip])
        app._remove_broken_set(folder, outcome)
        assert broken_zip.exists()
        assert app.file_handler.held_reason(broken_zip) == "archive_still_writing"
        assert any("[archive_still_writing]" in e for e in app.run_errors)

    # 2. _remove_sample_videos holds a sample-named video that still has an active writer.
    sample = folder / "movie.sample.mkv"
    full = folder / "movie.1080p.mkv"
    full.write_bytes(b"f" * (5 * 1024 * 1024))
    _age(full, 3600.0)
    with _PausedFileProducer(sample, payload="s" * 4096, age_seconds=3600.0, mode="create_raw"):
        app_sample = UnpackrApp(Config())
        monkeypatch.setattr(app_sample.video_processor, "probe_duration", lambda _p: 30.0)
        remaining = app_sample._remove_sample_videos([sample, full])
        assert remaining == [full]
        assert sample.exists(), "actively written sample video must not be deleted"
        assert app_sample.stats["videos_sample"] == 0
        assert app_sample.file_handler.held_reason(sample) == "video_still_writing"
        assert any("[video_still_writing]" in e for e in app_sample.run_errors)

    # 3. _handle_video mutation boundary reports "writer" (not "growing") when writer opens before move.
    video = folder / "episode.mkv"
    video.write_bytes(b"v" * 4096)
    _age(video, 3600.0)
    app_video = UnpackrApp(Config())
    producer_video = _PausedFileProducer(video, age_seconds=0.0, mode="hold_existing")

    def fake_health(_p: Path, check_quality: bool = False) -> bool:
        del check_quality
        app_video.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "120.0s")
        return True

    orig_plan = app_video._plan_destination

    def plan_then_open(v: Path, d: Path) -> tuple[Path, str]:
        result = orig_plan(v, d)
        producer_video.start()
        return result

    monkeypatch.setattr(app_video.video_processor, "check_video_health", fake_health)
    monkeypatch.setattr(app_video, "_plan_destination", plan_then_open)
    try:
        moved = app_video._handle_video(video, dst)
        assert moved is False
        assert video.exists()
        assert not (dst / "episode.mkv").exists()
        assert app_video.file_handler.held_reason(video) == "video_still_writing"
        assert any("a process still has this file open" in e for e in app_video.run_errors)
    finally:
        producer_video.release()


def test_unrelated_writer_does_not_hold_target_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "Release"
    folder.mkdir()
    unrelated = folder / "unrelated.bin"
    target = folder / "target.zip"
    _create_closed_zip(target, "good.txt", b"target-ok", age_seconds=3600.0)

    with _PausedFileProducer(unrelated, payload="busy-elsewhere", age_seconds=3600.0, mode="create_raw"):
        probe = probe_writer(target)
        assert probe.status != "active"
        activity, _ = observe(target)
        assert activity.held is False

        processor = ArchiveProcessor(Config())
        processor.remover = Remover(mode="quarantine", source_root=tmp_path, run_id="unrelated-writer")
        _install_zip_backed_7z_mocks(monkeypatch, processor)
        assert processor.process_rar_files(folder) is True
        assert [o.status for o in processor.last_outcomes] == ["extracted"]
        assert not target.exists()
        assert (folder / "good.txt").read_bytes() == b"target-ok"
        assert unrelated.exists()


# ---------------------------------------------------------------------------
# Cross-platform 3-state probe semantics: Windows, Linux /proc, macOS psutil
# ---------------------------------------------------------------------------


def _fake_win_ctypes(*, handle_value: int, last_error_code: int):
    closed: list[int] = []

    class _Handle:
        def __init__(self, val: int) -> None:
            self.value = val

    wintypes = types.SimpleNamespace(
        LPCWSTR=object,
        DWORD=object,
        LPVOID=object,
        HANDLE=_Handle,
        BOOL=object,
    )

    class _Kernel:
        def __init__(self) -> None:
            self.CreateFileW = Mock(return_value=handle_value)
            self.CloseHandle = Mock(side_effect=lambda handle: closed.append(handle) or 1)

    fake_ctypes = types.SimpleNamespace(
        WinDLL=lambda _name, use_last_error=True: _Kernel(),
        get_last_error=lambda: last_error_code,
        wintypes=wintypes,
    )
    return fake_ctypes, closed


def test_windows_probe_three_states_and_unknown_observe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "win.zip"
    target.write_bytes(b"zip")
    _age(target, 3600.0)
    monkeypatch.setattr("unpackr.core.write_activity.is_windows", lambda: True)

    # 1. ERROR_SHARING_VIOLATION (32) -> active
    fake_active, _ = _fake_win_ctypes(handle_value=-1, last_error_code=32)
    with patch.dict(sys.modules, {"ctypes": fake_active}):
        p_active = _probe_windows(target)
        assert p_active.status == "active"
        assert p_active.reason == "sharing_violation"

    # 2. ERROR_ACCESS_DENIED (5) -> unknown (permission_limited), observe explicitly reports "unknown"
    fake_denied, _ = _fake_win_ctypes(handle_value=-1, last_error_code=5)
    with patch.dict(sys.modules, {"ctypes": fake_denied}):
        p_denied = probe_writer(target)
        assert p_denied.status == "unknown"
        assert p_denied.reason == "permission_limited"
        assert writer_visible(target) is None
        act, _ = observe(target)
        assert act.state == "settled"
        assert act.writer_status == "unknown"
        assert act.reason == "unknown"
        rec = recheck(target, file_stamp(target))
        assert rec.state == "settled"
        assert rec.writer_status == "unknown"
        assert rec.reason == "unknown"

    # 3. Other OS error (e.g. 2) -> unknown (os_error)
    fake_err, _ = _fake_win_ctypes(handle_value=-1, last_error_code=2)
    with patch.dict(sys.modules, {"ctypes": fake_err}):
        p_err = _probe_windows(target)
        assert p_err.status == "unknown"
        assert p_err.reason == "os_error"

    # 4. OSError raised by CreateFileW -> unknown (os_error)
    fake_raise, _ = _fake_win_ctypes(handle_value=1, last_error_code=0)
    fake_raise.WinDLL = lambda _name, use_last_error=True: types.SimpleNamespace(
        CreateFileW=Mock(side_effect=OSError("kernel error")),
        CloseHandle=Mock(),
    )
    with patch.dict(sys.modules, {"ctypes": fake_raise}):
        p_exc = _probe_windows(target)
        assert p_exc.status == "unknown"
        assert p_exc.reason == "os_error"

    # 5. Valid handle -> no_writer and CloseHandle called
    fake_ok, closed = _fake_win_ctypes(handle_value=42, last_error_code=0)
    with patch.dict(sys.modules, {"ctypes": fake_ok}):
        p_ok = _probe_windows(target)
        assert p_ok.status == "no_writer"
        assert p_ok.reason == "no_open_handle"
        assert closed == [42]

    # 6. Missing WinDLL -> unknown (probe_unavailable)
    fake_missing = types.SimpleNamespace()
    with patch.dict(sys.modules, {"ctypes": fake_missing}):
        p_unavail = _probe_windows(target)
        assert p_unavail.status == "unknown"
        assert p_unavail.reason == "probe_unavailable"

    # 7. Budget exhausted (budget=0.0) -> unknown (budget_exceeded)
    assert probe_writer(target, budget=0.0).reason == "budget_exceeded"
    assert probe_writers([target], budget=0.0)[target].reason == "budget_exceeded"
    assert probe_writers([]) == {}


class _FakeScandirCtx:
    def __init__(self, entries: list[object]) -> None:
        self._entries = entries

    def __enter__(self) -> list[object]:
        return self._entries

    def __exit__(self, *_exc: object) -> None:
        return None


def _dir_entry(name: str, path: str) -> object:
    return types.SimpleNamespace(name=name, path=path)


def test_linux_proc_probe_permission_limited_budget_and_no_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "linux.zip"
    target.write_bytes(b"zip")
    _age(target, 3600.0)
    target_str = str(target.resolve())

    monkeypatch.setattr("unpackr.core.write_activity.is_windows", lambda: False)
    monkeypatch.setattr("unpackr.core.write_activity.is_linux", lambda: True)

    # Helper to patch os.scandir, os.readlink, and fdinfo open
    def run_linux_scenario(
        proc_pids: list[str],
        fd_map: dict[str, list[tuple[str, str]] | BaseException],
        fdinfo_map: dict[str, str | BaseException] | None = None,
        *,
        budget: float = WRITER_SCAN_SECONDS,
        monotonic_values: list[float] | None = None,
    ) -> dict[Path, WriterProbe]:
        fdinfo_map = fdinfo_map or {}
        real_open = builtins.open
        ticks = iter(monotonic_values) if monotonic_values is not None else None
        last_tick = [0.0]

        def fake_monotonic() -> float:
            if ticks is None:
                return time.monotonic()
            val = next(ticks, last_tick[0])
            last_tick[0] = val
            return val

        def fake_scandir(path):
            p_str = str(path)
            if p_str in ("/proc", str(Path("/proc"))):
                return _FakeScandirCtx([_dir_entry(pid, f"/proc/{pid}") for pid in proc_pids])
            for pid, spec in fd_map.items():
                if p_str == os.path.join(f"/proc/{pid}", "fd"):
                    if isinstance(spec, BaseException):
                        raise spec
                    return _FakeScandirCtx([_dir_entry(fd, os.path.join(p_str, fd)) for fd, _ in spec])
            raise FileNotFoundError(p_str)

        links: dict[str, str] = {}
        for pid, spec in fd_map.items():
            if not isinstance(spec, BaseException):
                for fd, dest in spec:
                    links[os.path.join(f"/proc/{pid}", "fd", fd)] = dest

        def fake_readlink(path: str) -> str:
            if path in links:
                return links[path]
            raise FileNotFoundError(path)

        def fake_open(file, *args, **kwargs):
            key = str(file)
            if key in fdinfo_map:
                entry = fdinfo_map[key]
                if isinstance(entry, BaseException):
                    raise entry
                import io

                return io.StringIO(entry)
            return real_open(file, *args, **kwargs)

        with (
            patch("unpackr.core.write_activity.os.scandir", side_effect=fake_scandir),
            patch("unpackr.core.write_activity.os.readlink", side_effect=fake_readlink),
            patch("builtins.open", side_effect=fake_open),
        ):
            return _probe_linux_proc([target], budget=budget, monotonic=fake_monotonic)

    # 1. Permission-limited: inspected > 0 AND denied > 0 -> unknown (permission_limited)
    res_partial = run_linux_scenario(
        ["100", "200", "self"],
        {"100": [("3", "/tmp/other.txt")], "200": PermissionError("EACCES")},
    )
    assert res_partial[target].status == "unknown"
    assert res_partial[target].reason == "permission_limited"
    assert res_partial[target].inspected_processes == 1
    assert res_partial[target].denied_processes == 1

    # 2. Permission-limited: inspected == 0 AND denied > 0 -> unknown (permission_limited)
    res_all_denied = run_linux_scenario(
        ["100", "200"],
        {"100": PermissionError("EACCES"), "200": PermissionError("EACCES")},
    )
    assert res_all_denied[target].status == "unknown"
    assert res_all_denied[target].reason == "permission_limited"
    assert res_all_denied[target].inspected_processes == 0
    assert res_all_denied[target].denied_processes == 2

    # 3. No writer: inspected > 0 AND denied == 0 -> no_writer (no_open_handle)
    res_clean = run_linux_scenario(
        ["100", "101"],
        {"100": [("3", "/tmp/other.txt")], "101": []},
    )
    assert res_clean[target].status == "no_writer"
    assert res_clean[target].reason == "no_open_handle"
    assert res_clean[target].inspected_processes == 2
    assert res_clean[target].denied_processes == 0

    # 4. O_RDONLY fd on Linux does NOT falsely hold the file!
    fdinfo_100_4 = os.path.join("/proc/100", "fdinfo", "4")
    res_ro = run_linux_scenario(
        ["100"],
        {"100": [("4", target_str)]},
        {fdinfo_100_4: "pos:\t0\nflags:\t0100000\nmnt_id:\t23\n"},
    )
    assert res_ro[target].status == "no_writer"
    assert res_ro[target].reason == "no_open_handle"

    # 5. O_WRONLY (0100001), O_RDWR (0100002), missing flags line, bad octal, unreadable fdinfo -> active
    for raw_entry in (
        "flags:\t0100001\n",
        "flags:\t0100002\n",
        "pos:\t0\n",
        "flags:\tnot_octal\n",
        PermissionError("cannot read fdinfo"),
    ):
        res_wr = run_linux_scenario(
            ["100"],
            {"100": [("4", f"{target_str} (deleted)")]},
            {fdinfo_100_4: raw_entry},
        )
        assert res_wr[target].status == "active"
        assert res_wr[target].reason == "open_file_handle"

    # 5b. Basename + (st_dev, st_ino) fallback match when readlink returns an alternate mount path
    target_stat = os.stat(target)
    real_stat = os.stat
    fd_4_path = os.path.join("/proc/100", "fd", "4")
    alt_mount_path = f"/mnt/bind/{target.name}"

    def fake_stat_with_inode(path, *args, **kwargs):
        if str(path) == fd_4_path:
            return target_stat
        return real_stat(path, *args, **kwargs)

    with patch("unpackr.core.write_activity.os.stat", side_effect=fake_stat_with_inode):
        res_inode = run_linux_scenario(
            ["100"],
            {"100": [("4", alt_mount_path)]},
            {fdinfo_100_4: "flags:\t0100002\n"},
        )
        assert res_inode[target].status == "active"
        assert res_inode[target].reason == "open_file_handle"

    # 5c. /proc root PermissionError / OSError and empty path list
    assert _probe_linux_proc([]) == {}
    with patch("unpackr.core.write_activity.os.scandir", side_effect=PermissionError("no /proc")):
        res_proc_denied = _probe_linux_proc([target])
        assert res_proc_denied[target].status == "unknown"
        assert res_proc_denied[target].reason == "permission_limited"
    with patch("unpackr.core.write_activity.os.scandir", side_effect=FileNotFoundError("no /proc")):
        res_proc_missing = _probe_linux_proc([target])
        assert res_proc_missing[target].status == "unknown"
        assert res_proc_missing[target].reason == "probe_unavailable"

    # 6. Budget exceeded -> unknown (budget_exceeded)
    res_budget = run_linux_scenario(
        ["100", "200"],
        {"100": [("3", "/tmp/a")], "200": [("3", "/tmp/b")]},
        budget=0.1,
        monotonic_values=[0.0, 0.2, 0.2],
    )
    assert res_budget[target].status == "unknown"
    assert res_budget[target].reason == "budget_exceeded"

    # 7. observe() surfaces "unknown" when Linux probe is permission-limited, and "no_writer" when clean
    slept: list[float] = []
    act_unknown, _ = observe(
        target,
        writer_probe=lambda _p: WriterProbe("unknown", "permission_limited", 0.01, 1, 2),
        sleep=slept.append,
    )
    assert act_unknown.state == "settled"
    assert act_unknown.writer_status == "unknown"
    assert act_unknown.reason == "unknown"
    assert slept == []

    act_clean, _ = observe(
        target,
        writer_probe=lambda _p: WriterProbe("no_writer", "no_open_handle", 0.01, 2, 0),
        sleep=slept.append,
    )
    assert act_clean.state == "settled"
    assert act_clean.writer_status == "no_writer"
    assert act_clean.reason == "mtime"
    assert slept == []


def test_macos_psutil_probe_permission_limited_budget_no_writer_and_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = tmp_path / "mac.zip"
    target.write_bytes(b"zip")
    _age(target, 3600.0)
    resolved = str(target.resolve())

    monkeypatch.setattr("unpackr.core.write_activity.is_windows", lambda: False)
    monkeypatch.setattr("unpackr.core.write_activity.is_linux", lambda: False)

    def proc_with(paths: list[str] | BaseException):
        proc = Mock()
        if isinstance(paths, BaseException):
            proc.open_files.side_effect = paths
        else:
            proc.open_files.return_value = [types.SimpleNamespace(path=p) for p in paths]
        return proc

    # 1. Permission-limited: inspected > 0, denied > 0
    with patch("psutil.process_iter", return_value=[proc_with(["/tmp/a"]), proc_with(psutil.AccessDenied())]):
        res = probe_writer(target)
        assert res.status == "unknown"
        assert res.reason == "permission_limited"
        assert res.inspected_processes == 1
        assert res.denied_processes == 1

    # 2. Permission-limited: inspected == 0, denied > 0
    with patch(
        "psutil.process_iter", return_value=[proc_with(psutil.AccessDenied()), proc_with(psutil.AccessDenied())]
    ):
        res = probe_writer(target)
        assert res.status == "unknown"
        assert res.reason == "permission_limited"
        assert res.inspected_processes == 0
        assert res.denied_processes == 2

    # 3. Clean no-writer: inspected > 0, denied == 0
    with patch("psutil.process_iter", return_value=[proc_with(["/tmp/a"]), proc_with([])]):
        res = probe_writer(target)
        assert res.status == "no_writer"
        assert res.reason == "no_open_handle"
        assert res.inspected_processes == 2
        assert res.denied_processes == 0

    # 4. Budget exceeded
    ticks = iter([0.0, 0.5, 0.5])
    with patch("psutil.process_iter", return_value=[proc_with(["/tmp/a"])]):
        res_map = _probe_psutil([target], budget=0.1, monotonic=lambda: next(ticks, 0.5))
        assert res_map[target].status == "unknown"
        assert res_map[target].reason == "budget_exceeded"

    # 5. Symlink prefix normalization (e.g. /var -> /private/var) matches open writer
    alias_path = f"/var/folders/tmp/{target.name}"
    real_realpath = os.path.realpath

    def fake_realpath(p: str | os.PathLike[str], *, strict: bool = False) -> str:
        if str(p) == alias_path:
            return resolved
        return real_realpath(p, strict=strict)

    with (
        patch(
            "psutil.process_iter",
            return_value=[proc_with([""]), proc_with(psutil.NoSuchProcess(999)), proc_with([alias_path])],
        ),
        patch("unpackr.core.write_activity.os.path.realpath", side_effect=fake_realpath),
    ):
        res_match = probe_writer(target)
        assert res_match.status == "active"
        assert res_match.reason == "open_file_handle"

    # 6. Empty input, psutil.Error, and ImportError -> probe_unavailable
    assert _probe_psutil([]) == {}
    with patch("psutil.process_iter", side_effect=psutil.Error("boom")):
        res_err = _probe_psutil([target])
        assert res_err[target].status == "unknown"
        assert res_err[target].reason == "probe_unavailable"
    with patch.dict(sys.modules, {"psutil": None}):
        res_imp = _probe_psutil([target])
        assert res_imp[target].status == "unknown"
        assert res_imp[target].reason == "probe_unavailable"


def test_observe_many_and_recheck_many_edge_cases(tmp_path: Path):
    assert observe_many([]) == {}
    assert recheck_many({}) == {}

    missing = tmp_path / "missing.zip"
    assert observe_many([missing])[missing] == Activity("inconclusive", "unreadable", None, "unknown")

    # observe: file disappears during probe -> inconclusive/unreadable
    vanishing = tmp_path / "vanish.zip"
    vanishing.write_bytes(b"v")
    _age(vanishing, 3600.0)
    act_vanish, _ = observe(
        vanishing,
        probe=lambda: vanishing.unlink(),
        writers=lambda _p: None,
    )
    assert act_vanish.state == "inconclusive"
    assert act_vanish.reason == "unreadable"
    assert act_vanish.writer_status == "unknown"

    # observe with writers returning WriterProbe directly
    steady = tmp_path / "steady.zip"
    steady.write_bytes(b"s")
    _age(steady, 3600.0)
    act_probe, _ = observe(steady, writers=lambda _p: WriterProbe("no_writer", "no_open_handle"))
    assert act_probe.state == "settled"
    assert act_probe.writer_status == "no_writer"

    # observe_many: recent file sleeps once, growing file is active, disappearing file is inconclusive
    fresh = tmp_path / "fresh.zip"
    growing = tmp_path / "growing.zip"
    disappearing = tmp_path / "disappearing.zip"
    fresh.write_bytes(b"f")
    growing.write_bytes(b"g")
    disappearing.write_bytes(b"d")
    slept: list[float] = []

    def mutate_during_sleep(secs: float) -> None:
        slept.append(secs)
        growing.write_bytes(b"grew-more")
        disappearing.unlink()

    obs = observe_many(
        [fresh, growing, disappearing, missing],
        writers=lambda paths: {p: WriterProbe("no_writer", "no_open_handle") for p in paths},
        sleep=mutate_during_sleep,
        monotonic=lambda: 0.0,
        window=WINDOW_SECONDS,
    )
    assert len(slept) == 1
    assert obs[fresh].state == "settled" and obs[fresh].reason == "window"
    assert obs[growing].state == "active" and obs[growing].reason == "growing"
    assert obs[disappearing].state == "inconclusive" and obs[disappearing].reason == "unreadable"
    assert obs[missing].state == "inconclusive" and obs[missing].reason == "unreadable"

    # recheck and recheck_many: None stamp, missing file, growing file, unknown writer
    assert recheck(fresh, None).reason == "unreadable"
    assert recheck(missing, FileStamp(1, 1)).reason == "unreadable"
    fresh_stamp = file_stamp(fresh)
    assert fresh_stamp is not None
    growing_stamp = file_stamp(growing)
    assert growing_stamp is not None
    growing.write_bytes(b"grew-again")
    rec_map = recheck_many(
        {
            missing: FileStamp(1, 1),
            disappearing: None,
            growing: growing_stamp,
            fresh: fresh_stamp,
        },
        writers=lambda paths: {p: WriterProbe("unknown", "permission_limited") for p in paths},
    )
    assert rec_map[missing].reason == "unreadable"
    assert rec_map[disappearing].reason == "unreadable"
    assert rec_map[growing].reason == "growing"
    assert rec_map[fresh].state == "settled" and rec_map[fresh].reason == "unknown"
    assert rec_map[fresh].writer_status == "unknown"


def test_wait_for_file_release_uses_probe_writer_on_windows_without_psutil_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    video = tmp_path / "locked.mkv"
    video.write_bytes(b"data")
    handler = FileHandler(Config())

    monkeypatch.setattr("unpackr.core.file_handler.is_windows", lambda: True)
    monkeypatch.setattr("unpackr.core.file_handler.time.sleep", lambda _s: None)
    psutil_called = Mock(side_effect=AssertionError("must not fall through to psutil.process_iter on Windows"))
    monkeypatch.setattr("unpackr.core.file_handler.psutil.process_iter", psutil_called)

    # 1. Unknown status must NOT fall through to psutil.process_iter
    with patch(
        "unpackr.core.write_activity.probe_writer",
        return_value=WriterProbe("unknown", "permission_limited"),
    ):
        assert handler.wait_for_file_release(str(video), max_attempts=2, delay=1) is False
    psutil_called.assert_not_called()

    # 2. Active then no_writer succeeds cleanly without calling psutil.process_iter
    with patch(
        "unpackr.core.write_activity.probe_writer",
        side_effect=[WriterProbe("active", "sharing_violation"), WriterProbe("no_writer", "no_open_handle")],
    ):
        assert handler.wait_for_file_release(str(video), max_attempts=2, delay=1) is True
    psutil_called.assert_not_called()


# ---------------------------------------------------------------------------
# Mutation-boundary latency and single-pass batch verification
# ---------------------------------------------------------------------------


def test_mutation_boundary_probe_cost_and_single_pass_batching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    single = tmp_path / "single.zip"
    _create_closed_zip(single, "a.txt", b"one", age_seconds=3600.0)
    volumes = [tmp_path / f"movie.7z.{i:03d}" for i in range(1, 21)]
    for vol in volumes:
        vol.write_bytes(b"vol-data")
        _age(vol, 3600.0)

    single_stamp = file_stamp(single)
    vol_stamps = {v: file_stamp(v) for v in volumes}
    assert single_stamp is not None

    # Measure real host mutation-boundary cost on 1 archive and 20-volume archive set.
    t0 = time.perf_counter()
    single_probe = probe_writer(single)
    single_recheck = recheck(single, single_stamp)
    single_elapsed = time.perf_counter() - t0

    t1 = time.perf_counter()
    batch_probes = probe_writers(volumes)
    batch_recheck = recheck_many(vol_stamps)
    batch_elapsed = time.perf_counter() - t1

    assert single_probe.status != "active"
    assert single_recheck.held is False
    assert len(batch_probes) == 20
    assert all(not act.held for act in batch_recheck.values())
    # Tight bounded overhead: both probes and rechecks stay well within the budget.
    assert single_elapsed < WRITER_SCAN_SECONDS * 2.5
    assert batch_elapsed < WRITER_SCAN_SECONDS * 2.5

    # Verify POSIX batching runs ONE walk for a 20-volume set instead of 20 walks.
    # 1) macOS / psutil single walk
    monkeypatch.setattr("unpackr.core.write_activity.is_windows", lambda: False)
    monkeypatch.setattr("unpackr.core.write_activity.is_linux", lambda: False)
    psutil_walks = {"count": 0}
    proc = Mock()
    proc.open_files.return_value = []

    def counting_iter(*_args, **_kwargs):
        psutil_walks["count"] += 1
        return [proc]

    with patch("psutil.process_iter", side_effect=counting_iter):
        batch_mac = probe_writers(volumes)
    assert psutil_walks["count"] == 1
    assert all(p.status == "no_writer" for p in batch_mac.values())

    # 2) Linux /proc single walk
    monkeypatch.setattr("unpackr.core.write_activity.is_linux", lambda: True)
    proc_walks = {"count": 0}

    def counting_scandir(path):
        p_str = str(path)
        if p_str in ("/proc", str(Path("/proc"))):
            proc_walks["count"] += 1
            return _FakeScandirCtx([_dir_entry("100", "/proc/100")])
        if p_str == os.path.join("/proc/100", "fd"):
            return _FakeScandirCtx([])
        raise FileNotFoundError(p_str)

    with patch("unpackr.core.write_activity.os.scandir", side_effect=counting_scandir):
        batch_lin = probe_writers(volumes)
    assert proc_walks["count"] == 1
    assert all(p.status == "no_writer" for p in batch_lin.values())
