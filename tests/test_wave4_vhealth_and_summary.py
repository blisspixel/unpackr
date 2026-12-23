"""Regression tests for Wave 4: vhealth safety overhaul and run summary/recovery details (#54, #59)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from unpackr.core.config import Config
from unpackr.core.remover import Remover, list_runs, new_run_id, purge_quarantine, restore_run
from unpackr.core.video_processor import VideoVerdict
from unpackr.utils.presentation import format_bytes, receipt_lines
from unpackr.vhealth import VideoHealthChecker, _run

# ---------------------------------------------------------------------------
# Issue #54: vhealth safety overhaul
# ---------------------------------------------------------------------------


class TestVHealthSafety:
    def test_complete_film_is_never_deleted_when_broken_copy_exists(self, tmp_path, monkeypatch):
        """Repro #54: Movie.mkv (healthy) + Movie (1).mkv (corrupt) under delete_bad."""
        good = tmp_path / "Movie.mkv"
        broken = tmp_path / "Movie (1).mkv"
        payload = b"ABCD" * (512 * 1024)  # 2 MiB
        good.write_bytes(payload)
        broken.write_bytes(payload[: len(payload) // 2])

        checker = VideoHealthChecker(Config())

        def fake_health(path: Path, check_quality: bool = False):
            if path == good:
                checker.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "120.0s")
                return (True, False, None, (1920, 1080))
            checker.video_processor.last_verdict = VideoVerdict(False, "truncated", "video_truncated", "cut short")
            return (False, False, None, (1920, 1080))

        monkeypatch.setattr(checker.video_processor, "check_video_health", fake_health)
        monkeypatch.setattr(checker, "_get_duration", lambda _p: 120.0)

        checker.check_path(tmp_path, skip_samples=True, delete_bad=True)
        checker.print_summary(auto_delete=True)

        assert good.exists(), "Healthy original copy MUST be kept"
        assert not broken.exists(), "Corrupt copy should be moved to quarantine"
        assert checker.corrupt_videos == [broken]
        assert checker.deleted_videos == [broken]
        assert checker.remover is not None and checker.remover.mode == "quarantine"
        assert checker.remover.quarantined_files == 1

        # Second scan skips .unpackr-quarantine and sees only the healthy file.
        checker2 = VideoHealthChecker(Config())
        assert checker2._find_videos(tmp_path) == [good]

        # And restore brings back the quarantined file cleanly.
        res = restore_run(tmp_path, checker.remover.run_id)
        assert len(res.restored) == 1
        assert broken.exists()

    def test_95pct_truncated_copy_does_not_cause_original_deletion(self, tmp_path, monkeypatch):
        """Repro #54: Film.mkv (complete) + Film.part2.mkv (95% truncated sharing first 1 MiB)."""
        good = tmp_path / "Film.mkv"
        trunc = tmp_path / "Film.part2.mkv"
        full_data = b"Z" * (2 * 1024 * 1024)
        good.write_bytes(full_data)
        trunc.write_bytes(full_data[: int(len(full_data) * 0.95)])

        checker = VideoHealthChecker(Config())

        def fake_health(path: Path, check_quality: bool = False):
            if path == good:
                checker.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "120.0s")
                return (True, False, None, (1920, 1080))
            checker.video_processor.last_verdict = VideoVerdict(False, "corrupt", "video_corrupt", "truncated")
            return (False, False, None, (1920, 1080))

        monkeypatch.setattr(checker.video_processor, "check_video_health", fake_health)
        monkeypatch.setattr(checker, "_get_duration", lambda _p: 120.0)

        checker.check_path(tmp_path, skip_samples=True, delete_bad=True)

        assert good.exists()
        assert not trunc.exists()
        assert checker.duplicate_videos == []

    def test_byte_identical_duplicate_keeps_original_and_quarantines_copy_marker(self, tmp_path, monkeypatch):
        orig = tmp_path / "Movie.mkv"
        copy = tmp_path / "Movie (1).mkv"
        data = b"exact-movie-bytes" * (128 * 1024)
        orig.write_bytes(data)
        copy.write_bytes(data)

        checker = VideoHealthChecker(Config())

        def fake_health(_path: Path, check_quality: bool = False):
            checker.video_processor.last_verdict = VideoVerdict(True, "healthy", "video_ok", "600.0s")
            return (True, False, None, (1920, 1080))

        monkeypatch.setattr(checker.video_processor, "check_video_health", fake_health)
        monkeypatch.setattr(checker, "_get_duration", lambda _p: 600.0)

        checker.check_path(tmp_path, skip_samples=True, delete_bad=True)

        assert orig.exists(), "Original name without copy marker must be kept"
        assert not copy.exists(), "Copy with '(1)' marker should be quarantined"
        assert checker.duplicate_videos[0][:2] == (copy, orig)

    def test_same_size_files_differing_in_middle_are_not_exact_duplicates(self, tmp_path):
        a = tmp_path / "a.mkv"
        b = tmp_path / "b.mkv"
        size = 3 * 1024 * 1024
        buf_a = bytearray(b"X" * size)
        buf_b = bytearray(b"X" * size)
        # Differ outside the first/mid/last 64 KiB windows so only full SHA-256 catches it.
        buf_b[200 * 1024] = ord("Y")
        a.write_bytes(bytes(buf_a))
        b.write_bytes(bytes(buf_b))

        checker = VideoHealthChecker(Config())
        checker._detect_duplicates([a, b])
        assert checker.duplicate_videos == []

    def test_healthy_small_episode_is_not_deleted_by_clean_on_size_alone(self, tmp_path, monkeypatch):
        """Repro #54: 22-minute, 41.5 MB episode must NOT be treated as a sample."""
        ep = tmp_path / "Cartoon.S01E01.mkv"
        ep.write_bytes(b"E" * (2 * 1024 * 1024))  # Under 50 MiB threshold, no sample name, 22 min duration

        checker = VideoHealthChecker(Config())
        monkeypatch.setattr(checker, "_get_duration", lambda _p: 22 * 60.0)

        checker.check_path(tmp_path, skip_health=True, delete_bad=True)
        assert ep.exists()
        assert checker.sample_videos == []

    def test_delete_enabled_non_tty_banner_does_not_say_read_only(self, tmp_path, monkeypatch, capsys):
        ep = tmp_path / "good.mkv"
        ep.write_bytes(b"G" * (2 * 1024 * 1024))
        args = argparse.Namespace(
            path=str(tmp_path),
            clean=False,
            delete_bad=True,
            min_resolution=None,
            skip_samples=True,
            yes=True,
            no=False,
            json=False,
            no_color=True,
            config=None,
            verbose=False,
        )
        monkeypatch.setattr("unpackr.vhealth._stdin_is_tty", lambda: False)
        monkeypatch.setattr("unpackr.vhealth.VideoHealthChecker.check_path", lambda *_a, **_k: None)
        monkeypatch.setattr("unpackr.vhealth.VideoHealthChecker.print_summary", lambda *_a, **_k: None)

        _run(args)
        out = capsys.readouterr().out
        assert "Starting read-only scan" not in out
        assert "Starting delete-enabled scan" in out

    def test_summary_does_not_say_all_healthy_after_deleting_corrupt_files(self, tmp_path, capsys):
        bad = tmp_path / "bad.mkv"
        bad.write_bytes(b"bad")
        checker = VideoHealthChecker(Config())
        checker._active_root = tmp_path
        checker.corrupt_videos = [bad]
        checker._delete_videos([bad])

        checker.print_summary(auto_delete=True)
        out = capsys.readouterr().out
        assert "All videos healthy" not in out
        assert "Removed" in out
        assert "unpackr restore" in out


# ---------------------------------------------------------------------------
# Issue #59: Quarantine receipt wording, IEC binary units, UTC run IDs, vhealth ETA
# ---------------------------------------------------------------------------


class TestRunSummaryAndRecoveryDetails:
    def test_quarantine_vs_permanent_receipt_wording_and_remover_counts(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        f1 = src / "junk.nfo"
        f1.write_bytes(b"x" * 2048)

        q_remover = Remover(mode="quarantine", source_root=src)
        q_remover.remove(f1, "junk_extension")
        assert q_remover.quarantined_bytes == 2048
        assert q_remover.removed_bytes == 0

        q_rows = receipt_lines(
            folders=1,
            freed_bytes=q_remover.quarantined_bytes,
            source=str(src),
            videos_moved=0,
            destination=str(tmp_path / "dst"),
            redownload=0,
            mode="quarantine",
            restore_command=f'unpackr restore latest --source "{src}"',
            retention_days=14,
            dry_run=False,
            width=80,
        )
        assert "2.0 KiB moved to quarantine (freed after 14 days)" in q_rows[0][1]

        f2 = src / "junk2.nfo"
        f2.write_bytes(b"y" * 4096)
        p_remover = Remover(mode="permanent", source_root=src)
        p_remover.remove(f2, "junk_extension")
        assert p_remover.removed_bytes == 4096
        assert p_remover.quarantined_bytes == 0

        p_rows = receipt_lines(
            folders=1,
            freed_bytes=p_remover.removed_bytes,
            source=str(src),
            videos_moved=0,
            destination=str(tmp_path / "dst"),
            redownload=0,
            mode="permanent",
            restore_command="",
            retention_days=0,
            dry_run=False,
            width=80,
        )
        assert "4.0 KiB freed" in p_rows[0][1]

    def test_format_bytes_uses_consistent_binary_iec_labels(self):
        assert format_bytes(512) == "512 B"
        assert format_bytes(1024) == "1.0 KiB"
        assert format_bytes(1024 * 1024) == "1.0 MiB"
        assert format_bytes(1024 * 1024 * 1024) == "1.00 GiB"
        assert format_bytes(1024**4) == "1.00 TiB"

    def test_utc_run_ids_order_correctly_across_dst_fallback_and_same_second_collisions(self, tmp_path):
        # 2026-11-01 01:40 PDT (UTC-7 -> 08:40Z) followed 30 min later by 01:10 PST (UTC-8 -> 09:10Z)
        pdt = timezone(timedelta(hours=-7))
        pst = timezone(timedelta(hours=-8))
        t1 = datetime(2026, 11, 1, 1, 40, 0, tzinfo=pdt)
        t2 = datetime(2026, 11, 1, 1, 10, 0, tzinfo=pst)

        id1 = new_run_id(t1, source_root=tmp_path)
        assert id1 == "20261101-084000Z"
        f1 = tmp_path / "first.nfo"
        f1.write_text("first")
        Remover(mode="quarantine", source_root=tmp_path, run_id=id1).remove(f1, "junk")

        id2 = new_run_id(t2, source_root=tmp_path)
        assert id2 == "20261101-091000Z"
        f2 = tmp_path / "second.nfo"
        f2.write_text("second")
        Remover(mode="quarantine", source_root=tmp_path, run_id=id2).remove(f2, "junk")

        # Same-second collision at t2 gets -2 suffix and ranks newest.
        id3 = new_run_id(t2, source_root=tmp_path)
        assert id3 == "20261101-091000Z-2"
        f3 = tmp_path / "third.nfo"
        f3.write_text("third")
        Remover(mode="quarantine", source_root=tmp_path, run_id=id3).remove(f3, "junk")

        # Legacy local-format run id from an earlier day still sorts oldest and can be purged.
        legacy_id = "20261001-120000"
        f0 = tmp_path / "legacy.nfo"
        f0.write_text("legacy")
        Remover(mode="quarantine", source_root=tmp_path, run_id=legacy_id).remove(f0, "junk")

        runs = [r.run_id for r in list_runs(tmp_path)]
        assert runs == [id3, id2, id1, legacy_id]

        # Purge using UTC 'now' cleans the old legacy run while keeping recent UTC runs.
        purged, _freed = purge_quarantine(tmp_path, retention_days=14, now=datetime(2026, 11, 2, tzinfo=timezone.utc))
        assert purged == 1

    def test_vhealth_eta_starts_after_five_finished_files_and_counts_remaining_accurately(self, tmp_path, monkeypatch):
        # 10 files at 10s each:
        # - Before file 6 (5 finished, elapsed=50s): avg=10s, remaining=10-6+1=5 -> ~50s (not 0s or 33s!)
        # - Before file 10 (9 finished, elapsed=90s): avg=10s, remaining=10-10+1=1 -> ~10s (not 0s!)
        files = []
        for idx in range(10):
            p = tmp_path / f"v{idx:02d}.mkv"
            p.write_bytes(b"v" * (1024 + idx))
            files.append(p)

        checker = VideoHealthChecker(Config())
        seen_etas: list[tuple[int, str]] = []
        fake_now = {"t": 1000.0}

        def fake_check(_video: Path) -> str:
            fake_now["t"] += 10.0
            return "healthy"

        orig_thread = __import__("threading").Thread

        class CapturingThread:
            def __init__(self, target=None, daemon=None):
                # Read eta_label default arg from animate_spinner closure!
                if target is not None and getattr(target, "__defaults__", None):
                    defaults = target.__defaults__
                    # (stop_event, counters, spinner_state, eta_label, current_file, progress_index)
                    seen_etas.append((defaults[5], defaults[3]))

            def start(self):
                pass

            def join(self, timeout=None):
                pass

        assert orig_thread is not None
        monkeypatch.setattr(checker, "_check_video_silent", fake_check)
        monkeypatch.setattr(checker, "_detect_duplicates", lambda _v: None)
        monkeypatch.setattr("time.time", lambda: fake_now["t"])
        monkeypatch.setattr("unpackr.vhealth.threading.Thread", CapturingThread)
        with patch("sys.stdout.isatty", return_value=False):
            checker.check_path(tmp_path, skip_samples=True)

        # Files 1..5 have no ETA yet; file 6 has ~50s; file 10 has ~10s.
        eta_by_idx = dict(seen_etas)
        for idx in range(1, 6):
            assert eta_by_idx[idx] == ""
        assert "~50s" in eta_by_idx[6]
        assert "~10s" in eta_by_idx[10]


def test_ecma48_csi_sequences_and_dry_run_freed_space(tmp_path, capsys):
    from unpackr.utils.dry_run_summary import DryRunPlan
    from unpackr.utils.presentation import truncate_visible, visible_len

    # Cursor-up, erase-line, and SGR sequences share ECMA-48 final-byte rules.
    styled = "\x1b[2K\x1b[1;32mhello\x1b[0m \x1b[?25hworld"
    assert visible_len(styled) == len("hello world")
    truncated = truncate_visible(styled, 7)
    assert visible_len(truncated) <= 7
    assert truncated.endswith("\x1b[0m") or visible_len(truncated) == 7

    junk = tmp_path / "sample.nfo"
    junk.write_bytes(b"j" * 2048)
    bad_video = tmp_path / "bad.mkv"
    bad_video.write_bytes(b"v" * 4096)
    kept = tmp_path / "MusicRelease"
    kept.mkdir()

    plan = DryRunPlan()
    plan.add_junk_file(junk)
    plan.add_video_delete(bad_video, "sample")
    plan.add_folder_keep(kept, "5 audio files")
    plan.print_summary("quarantine")
    out = capsys.readouterr().out
    assert "KEEP (1 folders protected):" in out
    assert "DISK SPACE:" in out
    assert "Source files moved to quarantine: 6.0 KiB" in out
    plan.print_summary("trash")
    trash_out = capsys.readouterr().out
    assert "Source freed: 6.0 KiB" in trash_out


def test_dry_run_plan_records_screen_release_and_kept_folders(tmp_path):
    from types import SimpleNamespace

    from unpackr.cli import UnpackrApp
    from unpackr.core.config import Config
    from unpackr.utils.dry_run_summary import DryRunPlan

    app = object.__new__(UnpackrApp)
    app.config = Config()
    app.dry_run = True
    app.dry_run_plan = DryRunPlan()
    app.source_root = tmp_path
    app.failed_releases = set()
    app.run_warnings = []
    app.run_errors = []
    app.report = None
    app.file_handler = SimpleNamespace(remove_file=lambda *_a, **_kw: True, hold_paths=lambda *_a, **_kw: None)

    bait_dir = tmp_path / "BaitRelease"
    bait_dir.mkdir()
    (bait_dir / "movie.exe").write_bytes(b"mz")
    (bait_dir / "partial.mkv.!qB").write_bytes(b"part")

    assert app._screen_release(bait_dir) is False
    assert (bait_dir / "partial.mkv.!qB") in app.dry_run_plan.junk_files
    assert (bait_dir / "movie.exe") in app.dry_run_plan.junk_files
    assert any(folder == bait_dir and "security" in reason for folder, reason in app.dry_run_plan.folders_to_keep)
