"""Regression tests for Wave 3: durable resume state and release cleanup rules (#48, #49, #58)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import unpackr.cli as cli
from unpackr.core.archive_processor import ArchiveOutcome
from unpackr.core.config import Config
from unpackr.core.file_handler import FileHandler
from unpackr.core.junk_rules import decide_duplicate_encodes, decide_release_samples, normalized_title
from unpackr.core.video_processor import VideoVerdict
from unpackr.utils.run_state import RunState, default_state_path

# ---------------------------------------------------------------------------
# Issue #48: Dry-run completion must not delete an interrupted live checkpoint
# ---------------------------------------------------------------------------


class TestDryRunPreservesResumeCheckpoint:
    @pytest.mark.parametrize("with_resume", [False, True])
    def test_cli_dry_run_preserves_seeded_checkpoint_bytes(self, tmp_path, monkeypatch, with_resume):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        done_dir = src / "Done.Release"
        todo_dir = src / "Todo.Release"
        done_dir.mkdir(parents=True)
        todo_dir.mkdir(parents=True)
        dst.mkdir()
        (done_dir / "done.mkv").write_bytes(b"\x00" * (2 * 1024 * 1024))
        (todo_dir / "todo.mkv").write_bytes(b"\x00" * (2 * 1024 * 1024))

        state_path = default_state_path(src)
        seeded = RunState(path=state_path)
        seeded.configure(src, dst)
        seeded.mark_completed(done_dir)
        original_bytes = state_path.read_bytes()

        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"log_folder": str(tmp_path / "logs")}), encoding="utf-8")

        argv = [
            "unpackr",
            "--source",
            str(src),
            "--destination",
            str(dst),
            "--config",
            str(cfg_path),
            "--dry-run",
            "--json",
            "--no-color",
        ]
        if with_resume:
            argv.append("--resume")

        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.check_all_tools", lambda _s: {"7z": True})
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.display_tool_status", lambda _s, _t: True)
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.warn_running_processes", lambda _s: True)
        monkeypatch.setattr("unpackr.core.video_processor.VideoProcessor.probe_duration", lambda _s, _p: 3600.0)

        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert state_path.exists(), "Dry-run must never delete .unpackr-state.json"
        assert state_path.read_bytes() == original_bytes

    def test_cli_successful_live_run_clears_checkpoint(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Good.Release"
        rel.mkdir(parents=True)
        dst.mkdir()
        (rel / "movie.mkv").write_bytes(b"\x00" * (2 * 1024 * 1024))

        state_path = default_state_path(src)
        seeded = RunState(path=state_path)
        seeded.configure(src, dst)
        seeded.mark_completed(src / "Earlier.Release")
        assert state_path.exists()

        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"log_folder": str(tmp_path / "logs")}), encoding="utf-8")

        argv = [
            "unpackr",
            "--source",
            str(src),
            "--destination",
            str(dst),
            "--config",
            str(cfg_path),
            "--resume",
            "--json",
            "--no-color",
        ]
        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.check_all_tools", lambda _s: {"7z": True})
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.display_tool_status", lambda _s, _t: True)
        monkeypatch.setattr("unpackr.utils.system_check.SystemCheck.warn_running_processes", lambda _s: True)
        monkeypatch.setattr("unpackr.core.video_processor.VideoProcessor.probe_duration", lambda _s, _p: 3600.0)

        def fake_health(self_vp, _p, check_quality=False):
            self_vp.last_verdict = VideoVerdict(True, "healthy", "video_ok", "3600.0s")
            return True

        monkeypatch.setattr("unpackr.core.video_processor.VideoProcessor.check_video_health", fake_health)

        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert not state_path.exists(), "Clean live completion should clear .unpackr-state.json"


# ---------------------------------------------------------------------------
# Issue #49: Resume must revisit held folders and keep genuinely completed ones skipped
# ---------------------------------------------------------------------------


class TestResumeSkipsOnlyCleanlyCompletedFolders:
    def test_held_archive_folder_is_not_marked_completed_and_is_revisited_on_resume(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        held_dir = src / "01_Held_Archive"
        done_dir = src / "02_Good_Movie"
        held_dir.mkdir(parents=True)
        done_dir.mkdir(parents=True)
        dst.mkdir()

        arc = held_dir / "pack.7z"
        arc.write_bytes(b"7zdata")
        good_vid = done_dir / "good.mkv"
        good_vid.write_bytes(b"\x00" * (2 * 1024 * 1024))

        state_path = default_state_path(src)

        # First live run: 01_Held_Archive hits tool_missing (retryable), 02_Good_Movie succeeds.
        app1 = cli.UnpackrApp(Config())
        app1.run_state = RunState(path=state_path)
        app1.run_state.configure(src, dst)

        def fake_rar_fail(folder: Path, progress_callback=None) -> bool:
            app1.archive_processor.last_outcomes = [
                ArchiveOutcome("pack.7z", "held", "tool_missing", "7-Zip unavailable", [arc])
            ]
            return False

        monkeypatch.setattr(app1.archive_processor, "process_rar_files", fake_rar_fail)
        monkeypatch.setattr(app1.video_processor, "probe_duration", lambda _p: 3600.0)

        def fake_health(_p, check_quality=False):
            app1.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "3600.0s")
            return True

        monkeypatch.setattr(app1.video_processor, "check_video_health", fake_health)

        app1.work_plan = app1.scan_and_plan(src)
        app1.run(src, dst)

        reloaded = RunState.load(state_path)
        assert not reloaded.is_completed(held_dir), "Retryably held archive folder must NOT be marked completed"
        assert reloaded.is_completed(done_dir), "Cleanly completed folder MUST remain marked completed"

        # Second run with --resume: 01_Held_Archive is revisited, 02_Good_Movie is skipped.
        revisited: list[Path] = []
        app2 = cli.UnpackrApp(Config())
        app2.resume_enabled = True
        app2.run_state = RunState.load(state_path)
        app2.work_plan = app2.scan_and_plan(src)
        # Re-create done_dir in work plan manually to prove resume filters it out.
        app2.work_plan.video_folders.append({"path": done_dir, "videos": 0, "rars": 0, "size": 0})
        monkeypatch.setattr(app2, "process_folder", lambda folder, *_a: revisited.append(folder) or 0)
        app2.run(src, dst)

        assert held_dir in revisited
        assert done_dir not in revisited

    def test_partial_success_with_held_still_writing_video_is_not_marked_completed(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Mixed.Release"
        rel.mkdir(parents=True)
        dst.mkdir()

        ready = rel / "01_ready.mkv"
        growing = rel / "02_growing.mkv"
        ready.write_bytes(b"\x00" * (2 * 1024 * 1024))
        growing.write_bytes(b"\x00" * (2 * 1024 * 1024))

        state_path = default_state_path(src)
        app = cli.UnpackrApp(Config())
        app.run_state = RunState(path=state_path)
        app.run_state.configure(src, dst)
        monkeypatch.setattr(app.video_processor, "probe_duration", lambda _p: 3600.0)

        from unpackr.core.write_activity import Activity, FileStamp

        def fake_observe(path: Path, probe=None, **_kwargs):
            if path.name == "02_growing.mkv":
                return Activity("active", "growing", FileStamp(10, 10)), None
            result = probe() if probe else None
            return Activity("settled", "stable", FileStamp(10, 10)), result

        def fake_health(_p, check_quality=False):
            app.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "3600.0s")
            return True

        monkeypatch.setattr(app.video_processor, "check_video_health", fake_health)
        with (
            patch("unpackr.cli.observe", side_effect=fake_observe),
            patch("unpackr.cli.drifted", return_value=False),
        ):
            app.work_plan = app.scan_and_plan(src)
            app.run(src, dst)

        assert (dst / "01_ready.mkv").exists()
        assert growing.exists()
        reloaded = RunState.load(state_path)
        assert not reloaded.is_completed(rel), "Partial folder with held video must not be marked completed"


# ---------------------------------------------------------------------------
# Issue #58: Whole-tree image collections, -CD1/-CD2 dedupe, HDR tag, sample ranking
# ---------------------------------------------------------------------------


class TestReleaseCleanupRules:
    def test_split_image_collection_across_subfolders_is_kept_in_dry_run_and_live(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Trip.Release"
        day1 = rel / "Photos" / "Day1"
        day2 = rel / "Photos" / "Day2"
        day1.mkdir(parents=True)
        day2.mkdir(parents=True)
        dst.mkdir()

        video = rel / "Trip.mkv"
        video.write_bytes(b"\x00" * (2 * 1024 * 1024))
        img_bytes = b"\xff\xd8\xff" + b"\x00" * (3_100_000)  # ~3.1 MB each
        for i in range(9):
            (day1 / f"d1_{i:02d}.jpg").write_bytes(img_bytes)
            (day2 / f"d2_{i:02d}.jpg").write_bytes(img_bytes)

        # Direct FileHandler check across subtree
        fh = FileHandler(Config())
        fh.assume_gone(video)
        assert fh.release_has_image_collection(rel) is True
        assert fh.is_folder_empty_or_removable(rel) is False

        # Dry-run must keep all 18 photos (not mark them folder_cleanup)
        dry_app = cli.UnpackrApp(Config())
        dry_app.dry_run = True
        monkeypatch.setattr(dry_app.video_processor, "probe_duration", lambda _p: 3600.0)
        dry_app.work_plan = dry_app.scan_and_plan(src)
        dry_app.run(src, dst)
        assert len(list(day1.glob("*.jpg"))) == 9
        assert len(list(day2.glob("*.jpg"))) == 9

        # Live run moves the video and keeps every single photo across Day1 and Day2
        live_app = cli.UnpackrApp(Config())
        monkeypatch.setattr(live_app.video_processor, "probe_duration", lambda _p: 3600.0)

        def fake_health(_p, check_quality=False):
            live_app.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "3600.0s")
            return True

        monkeypatch.setattr(live_app.video_processor, "check_video_health", fake_health)
        live_app.work_plan = live_app.scan_and_plan(src)
        live_app.run(src, dst)

        assert (dst / "Trip.mkv").exists()
        assert len(list(day1.glob("*.jpg"))) == 9
        assert len(list(day2.glob("*.jpg"))) == 9

    @pytest.mark.parametrize(
        "p1,p2",
        [
            ("Movie.2001.DVDRip.XviD-CD1.avi", "Movie.2001.DVDRip.XviD-CD2.avi"),
            ("Movie.2001.DVDRip.XviD-DISC1.avi", "Movie.2001.DVDRip.XviD-DISC2.avi"),
            ("Movie.2001.DVDRip.XviD-DISK1.avi", "Movie.2001.DVDRip.XviD-DISK2.avi"),
            ("Movie.2001.DVDRip.XviD-PART1.avi", "Movie.2001.DVDRip.XviD-PART2.avi"),
            ("Movie.2001.CD1.XviD-GRP.avi", "Movie.2001.CD2.XviD-GRP.avi"),
            ("Movie_2001_Part1_1080p.mkv", "Movie_2001_Part2_1080p.mkv"),
        ],
    )
    def test_multipart_files_are_never_deduplicated_against_each_other(self, p1, p2):
        f1, f2 = Path(p1), Path(p2)
        assert normalized_title(f1) != normalized_title(f2)
        decided = decide_duplicate_encodes([f1, f2], {f1: 700_000_000, f2: 650_000_000})
        assert decided == {}

    def test_hdr_and_hdr10plus_tags_normalize_consistently(self):
        base = normalized_title(Path("Film.2020.2160p.WEB-DL-GRP.mkv"))
        assert normalized_title(Path("Film.2020.HDR.2160p.WEB-DL-GRP.mkv")) == base
        assert normalized_title(Path("Film.2020.HDR10.2160p.WEB-DL-GRP.mkv")) == base
        assert normalized_title(Path("Film.2020.HDR10+.2160p.WEB-DL-GRP.mkv")) == base
        assert base == "film 2020"

    def test_sample_ranking_never_mixes_seconds_and_gigabytes(self):
        film = Path("Film.2020.mkv")
        sample = Path("Film.2020.sample.mkv")
        sizes = {film: 4_000_000_000, sample: 15_000_000}

        # Unknown film duration + 30s sample must still rank film as main by size.
        decided_unknown = decide_release_samples([film, sample], {film: None, sample: 30.0}, sizes, Config())
        assert sample in decided_unknown
        assert decided_unknown[sample][0] == "sample_named"
        assert film not in decided_unknown

        # Known durations rank by duration as before.
        decided_known = decide_release_samples([film, sample], {film: 5400.0, sample: 30.0}, sizes, Config())
        assert sample in decided_known
        assert decided_known[sample][0] == "sample_named"
        assert film not in decided_known
