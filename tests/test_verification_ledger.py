"""Tests for vhealth persistent verification ledger, incremental scans, and hardlink dedupe."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import bind_app_helpers

import unpackr
from unpackr.core.config import Config
from unpackr.core.run_report import RunReport
from unpackr.core.verification_ledger import RULES_VERSION, VerificationLedger
from unpackr.core.video_processor import VideoVerdict
from unpackr.vhealth import VideoHealthChecker, build_vhealth_arg_parser, main as vhealth_main


def _make_fake_video(path: Path, payload: bytes = b"\x00\x01\x02\x03" * 4096) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


class TestVerificationLedger:
    def test_record_lookup_and_invalidation_on_size_mtime_rename_and_version(self, tmp_path: Path) -> None:
        ledger = VerificationLedger(tmp_path / "ledger.sqlite3")
        video = _make_fake_video(tmp_path / "lib" / "movie.mkv")

        assert ledger.record(video, verdict="healthy", resolution=(1920, 1080), tool_version="1.10.0") is True
        entry = ledger.lookup(video)
        assert entry is not None
        assert entry.verdict == "healthy"
        assert entry.resolution == (1920, 1080)

        # Rules version bump invalidates
        assert ledger.lookup(video, rules_version=RULES_VERSION + 1) is None

        # mtime change invalidates
        st = video.stat()
        os.utime(video, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        assert ledger.lookup(video) is None
        assert ledger.record(video, verdict="healthy", resolution=(1920, 1080)) is True
        assert ledger.lookup(video) is not None

        # Size change invalidates
        video.write_bytes(b"X" * 128)
        assert ledger.lookup(video) is None

        # Rename invalidates old/new path mapping
        assert ledger.record(video, verdict="healthy") is True
        renamed = video.with_name("renamed.mkv")
        video.rename(renamed)
        assert ledger.lookup(renamed) is None

    def test_corrupt_verdict_is_never_reused(self, tmp_path: Path) -> None:
        ledger = VerificationLedger(tmp_path / "ledger.sqlite3")
        bad = _make_fake_video(tmp_path / "bad.mkv")
        assert ledger.record(bad, verdict="corrupt") is True
        assert ledger.lookup(bad) is None
        assert ledger.lookup_many([bad]) == {}

    def test_posix_ctime_invalidation(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = VerificationLedger(tmp_path / "ledger.sqlite3")
        vid = _make_fake_video(tmp_path / "clip.mkv")

        # Simulate POSIX ctime_ns change while size/mtime/ino stay unchanged.
        monkeypatch.setattr("unpackr.core.verification_ledger.os.name", "posix")
        st0 = SimpleNamespace(
            st_mode=0o100644,
            st_size=len(vid.read_bytes()),
            st_mtime_ns=1_000_000,
            st_ctime_ns=1_000_000,
            st_dev=1,
            st_ino=42,
        )
        with monkeypatch.context() as m:
            m.setattr(Path, "lstat", lambda _self: st0)
            assert ledger.record(vid, verdict="healthy") is True
            assert ledger.lookup(vid) is not None

        st_changed_ctime = SimpleNamespace(
            st_mode=0o100644,
            st_size=st0.st_size,
            st_mtime_ns=st0.st_mtime_ns,
            st_ctime_ns=2_000_000,
            st_dev=1,
            st_ino=42,
        )
        with monkeypatch.context() as m:
            m.setattr(Path, "lstat", lambda _self: st_changed_ctime)
            assert ledger.lookup(vid) is None

    def test_corrupt_sqlite_db_is_quarantined_and_rebuilt(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.sqlite3"
        db_path.write_bytes(b"not a sqlite file at all")
        ledger = VerificationLedger(db_path)
        vid = _make_fake_video(tmp_path / "ok.mkv")

        assert ledger.lookup(vid) is None
        corrupt_backups = list(tmp_path.glob("ledger.sqlite3.corrupt.*"))
        assert corrupt_backups

        assert ledger.record(vid, verdict="healthy") is True
        entry = ledger.lookup(vid)
        assert entry is not None and entry.verdict == "healthy"
        with closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("SELECT COUNT(*) FROM verified_videos").fetchone()[0] == 1

    def test_refuses_symlinked_ledger(self, tmp_path: Path) -> None:
        target = tmp_path / "real.sqlite3"
        target.write_bytes(b"")
        link = tmp_path / "link.sqlite3"
        try:
            link.symlink_to(target)
        except OSError, NotImplementedError:
            pytest.skip("symlinks unavailable in this environment")
        ledger = VerificationLedger(link)
        vid = _make_fake_video(tmp_path / "vid.mkv")
        assert ledger.record(vid, verdict="healthy") is False
        assert ledger.lookup(vid) is None


class TestVHealthIncrementalAndHardlinks:
    def test_incremental_reuses_ledger_and_honors_rolling_reverify_and_recheck(self, tmp_path: Path) -> None:
        ledger = VerificationLedger(tmp_path / "state" / "ledger.sqlite3")
        lib = tmp_path / "library"
        files = [_make_fake_video(lib / f"Movie.{i}.mkv", bytes([i + 1]) * 8192) for i in range(5)]

        cfg_path = tmp_path / "cfg_0.json"
        cfg_path.write_text(json.dumps({"vhealth_reverify_percent": 0}), encoding="utf-8")
        cfg = Config(cfg_path)

        checker1 = VideoHealthChecker(cfg, ledger=ledger)
        calls1: list[Path] = []

        def fake_health(p: Path, check_quality: bool = True) -> tuple[bool, bool, None, tuple[int, int]]:
            calls1.append(p)
            return (True, False, None, (1920, 1080))

        checker1.video_processor.check_video_health = fake_health  # type: ignore[method-assign]
        checker1.check_path(lib, skip_samples=True, incremental=True)
        assert len(calls1) == 5
        assert checker1.checked_fresh == 5
        assert checker1.reused_from_ledger == 0

        # Second incremental scan with 0% rolling reverify reuses all 5
        checker2 = VideoHealthChecker(cfg, ledger=ledger)
        calls2: list[Path] = []
        checker2.video_processor.check_video_health = lambda p, check_quality=True: (  # type: ignore[method-assign]
            calls2.append(p) or (True, False, None, (1920, 1080))
        )
        checker2.check_path(lib, skip_samples=True, incremental=True)
        assert len(calls2) == 0
        assert checker2.reused_from_ledger == 5
        assert len(checker2.healthy_videos) == 5

        # Rolling reverify 40% of 5 = ceil(2.0) = 2 oldest files freshly checked
        for idx, f in enumerate(files):
            assert ledger.record(f, verdict="healthy", resolution=(1920, 1080), verified_at=100.0 + idx)
        cfg_40_path = tmp_path / "cfg_40.json"
        cfg_40_path.write_text(json.dumps({"vhealth_reverify_percent": 40}), encoding="utf-8")
        cfg_40 = Config(cfg_40_path)
        checker3 = VideoHealthChecker(cfg_40, ledger=ledger)
        calls3: list[Path] = []
        checker3.video_processor.check_video_health = lambda p, check_quality=True: (  # type: ignore[method-assign]
            calls3.append(p) or (True, False, None, (1920, 1080))
        )
        checker3.check_path(lib, skip_samples=True, incremental=True)
        assert set(calls3) == {files[0], files[1]}
        assert checker3.checked_fresh == 2
        assert checker3.reused_from_ledger == 3

        # --recheck forces all 5 fresh even when --incremental is set
        checker4 = VideoHealthChecker(cfg_40, ledger=ledger)
        calls4: list[Path] = []
        checker4.video_processor.check_video_health = lambda p, check_quality=True: (  # type: ignore[method-assign]
            calls4.append(p) or (True, False, None, (1920, 1080))
        )
        checker4.check_path(lib, skip_samples=True, incremental=True, recheck=True)
        assert len(calls4) == 5
        assert checker4.reused_from_ledger == 0

    def test_hardlinks_never_flagged_as_exact_or_potential_duplicates(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        orig = _make_fake_video(lib / "Movie.2026.mkv", b"H" * 32768)
        hardlink = lib / "Movie.2026 copy.mkv"
        try:
            os.link(orig, hardlink)
        except OSError, NotImplementedError:
            pytest.skip("hardlinks unavailable in this filesystem")

        checker = VideoHealthChecker(Config(), ledger=VerificationLedger(tmp_path / "ledger.sqlite3"))
        checker.healthy_videos = [orig, hardlink]
        checker._detect_duplicates([orig, hardlink])
        assert checker.duplicate_videos == []
        assert checker.potential_duplicates == []

        # Adding a true separate inode copy flags ONLY the real extra copy, preserving both hardlinks.
        real_copy = _make_fake_video(lib / "Movie.2026 (2).mkv", b"H" * 32768)
        checker2 = VideoHealthChecker(Config(), ledger=VerificationLedger(tmp_path / "ledger.sqlite3"))
        checker2.healthy_videos = [orig, hardlink, real_copy]
        checker2._detect_duplicates([orig, hardlink, real_copy])
        assert len(checker2.duplicate_videos) == 1
        assert checker2.duplicate_videos[0][0] == real_copy

    def test_unpackr_move_populates_ledger_and_vhealth_incremental_reuses_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = VerificationLedger(tmp_path / "ledger.sqlite3")
        src = tmp_path / "src" / "Movie.2026"
        dst = tmp_path / "dst"
        vid = _make_fake_video(src / "Movie.2026.mkv", b"M" * 16384)
        dst.mkdir()

        def fake_move(src_file: Path, dest_dir: Path, target_name: str | None = None) -> bool:
            target = dest_dir / (target_name or src_file.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            src_file.rename(target)
            app.file_handler.last_moved_to = target
            return True

        app = SimpleNamespace(
            dry_run=False,
            config=Config(),
            verification_ledger=ledger,
            report=RunReport(tmp_path),
            video_processor=SimpleNamespace(
                check_video_health=lambda _p, check_quality=True: (True, False, None, (1920, 1080)),
                last_verdict=VideoVerdict("healthy", "video_ok", "ok"),
            ),
            file_handler=SimpleNamespace(
                move_file=fake_move,
                last_moved_to=None,
                hold_file=Mock(),
                remove_file=Mock(return_value=True),
            ),
            stats={"videos_sample": 0, "videos_healthy": 0, "videos_moved": 0, "videos_corrupt": 0},
        )
        bind_app_helpers(app)
        monkeypatch.setattr(
            "unpackr.cli.observe",
            lambda p, probe=None: (SimpleNamespace(held=False, stamp=None), probe() if probe else True),
        )
        monkeypatch.setattr("unpackr.cli._recheck_at_boundary", lambda _p, _s: SimpleNamespace(held=False))

        assert unpackr.UnpackrApp._handle_video(app, vid, dst) is True
        moved = dst / "Movie.2026.mkv"
        assert moved.exists()
        assert ledger.lookup(moved) is not None

        # vhealth --incremental on dst reuses ledger immediately without invoking ffmpeg/check_video_health.
        checker = VideoHealthChecker(Config(), ledger=ledger)
        checker.video_processor.check_video_health = Mock(side_effect=AssertionError("should reuse ledger"))  # type: ignore[method-assign]
        checker.check_path(dst, skip_samples=True, incremental=True)
        assert checker.reused_from_ledger == 1
        assert checker.checked_fresh == 0

    def test_vhealth_cli_incremental_json_and_delete_safety(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parser = build_vhealth_arg_parser()
        parsed = parser.parse_args([str(tmp_path), "--incremental", "--recheck"])
        assert parsed.incremental is True
        assert parsed.recheck is True

        ledger_path = tmp_path / "cli_ledger.sqlite3"
        monkeypatch.setattr("unpackr.core.verification_ledger.default_ledger_path", lambda: ledger_path)

        lib = tmp_path / "lib"
        _make_fake_video(lib / "A.mkv", b"A" * 16384)
        _make_fake_video(lib / "B.mkv", b"B" * 16384)

        monkeypatch.setattr("unpackr.vhealth.VideoHealthChecker.resolve_ffmpeg_command", lambda _self: ["ffmpeg"])
        monkeypatch.setattr(
            "unpackr.core.video_processor.VideoProcessor.check_video_health",
            lambda _self, _p, check_quality=True: (True, False, None, (1920, 1080)),
        )

        # Pass 1: incremental populates ledger
        with pytest.raises(SystemExit) as exc1:
            vhealth_main([str(lib), "--incremental", "--json", "--no-color"])
        assert exc1.value.code == 0
        summary1 = json.loads(capsys.readouterr().out)
        assert summary1["counts"]["checked_fresh"] == 2
        assert summary1["counts"]["reused_from_ledger"] == 0

        # Pass 2: with vhealth_reverify_percent=0 config, reuses both from ledger
        cfg = tmp_path / "cfg.json"
        cfg.write_text(json.dumps({"vhealth_reverify_percent": 0}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc2:
            vhealth_main([str(lib), "--incremental", "--config", str(cfg), "--json", "--no-color"])
        assert exc2.value.code == 0
        summary2 = json.loads(capsys.readouterr().out)
        assert summary2["counts"]["reused_from_ledger"] == 2
        assert summary2["counts"]["checked_fresh"] == 0

    def test_transient_operational_error_does_not_quarantine_healthy_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "ledger.sqlite3"
        ledger = VerificationLedger(db_path)
        vid = _make_fake_video(tmp_path / "lib" / "movie.mkv")
        assert ledger.record(vid, verdict="healthy", resolution=(1920, 1080)) is True

        def busy_open(_self):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(ledger, "_open_connection", lambda: busy_open(ledger))
        assert ledger.lookup(vid) is None
        assert db_path.exists()
        assert list(tmp_path.glob("ledger.sqlite3.corrupt.*")) == []

    def test_refuses_symlinked_wal_sidecar(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.sqlite3"
        target = tmp_path / "outside.wal"
        target.write_bytes(b"")
        wal_link = Path(f"{db_path}-wal")
        try:
            wal_link.symlink_to(target)
        except OSError, NotImplementedError:
            pytest.skip("symlinks unavailable in this environment")
        ledger = VerificationLedger(db_path)
        vid = _make_fake_video(tmp_path / "vid.mkv")
        assert ledger.record(vid, verdict="healthy") is False

    def test_migrates_v1_schema_handles_chunked_lookup_and_reuses_duration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Simulate v1.10.0 SQLite DB without duration_s / is_low_quality columns.
        db_path = tmp_path / "v1_ledger.sqlite3"
        legacy_vid = _make_fake_video(tmp_path / "lib" / "legacy.mkv", b"L" * 16384)
        st = legacy_vid.lstat()
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE verified_videos (
                    path TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER,
                    dev INTEGER NOT NULL,
                    ino INTEGER NOT NULL,
                    verdict TEXT NOT NULL,
                    rules_version INTEGER NOT NULL,
                    resolution_w INTEGER,
                    resolution_h INTEGER,
                    verified_at REAL NOT NULL,
                    tool_version TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO verified_videos VALUES (?, ?, ?, ?, ?, ?, 'healthy', ?, 1920, 1080, 100.0, '1.10.0')",
                (
                    str(legacy_vid.resolve()),
                    st.st_size,
                    st.st_mtime_ns,
                    st.st_ctime_ns if os.name == "posix" else None,
                    st.st_dev,
                    st.st_ino,
                    RULES_VERSION,
                ),
            )
            conn.commit()

        ledger = VerificationLedger(db_path)
        migrated = ledger.lookup(legacy_vid)
        assert migrated is not None
        assert migrated.resolution == (1920, 1080)
        assert migrated.duration_s is None

        # Chunked lookup_many across >500 keys works cleanly.
        batch: list[Path] = []
        for idx in range(520):
            p = _make_fake_video(tmp_path / "batch" / f"v_{idx:04d}.mkv", f"data-{idx}".encode())
            if idx % 200 == 0:
                assert ledger.record(p, verdict="healthy", duration_s=120.5 + idx, resolution=(1920, 1080))
            batch.append(p)
        hits = ledger.lookup_many(batch)
        assert len(hits) == 3
        assert hits[batch[0]].duration_s == 120.5

        # vhealth --incremental with sample & Strategy-2 checks active reuses ledger duration_s (zero extra probes).
        lib2 = tmp_path / "lib2"
        a = _make_fake_video(lib2 / "Movie.A.mkv", b"A" * 4096)
        b = _make_fake_video(lib2 / "Movie.B.mkv", b"B" * 4097)
        assert ledger.record(a, verdict="healthy", duration_s=3600.0, resolution=(1920, 1080))
        assert ledger.record(b, verdict="healthy", duration_s=3600.0, resolution=(1920, 1080))
        cfg_path = tmp_path / "cfg_v2.json"
        cfg_path.write_text(json.dumps({"vhealth_reverify_percent": 0}), encoding="utf-8")
        checker = VideoHealthChecker(Config(cfg_path), ledger=ledger)
        probe_calls: list[Path] = []
        monkeypatch.setattr(
            checker,
            "_probe_video_metadata",
            lambda p: probe_calls.append(p) or (3600.0, (1920, 1080)),
        )
        checker.check_path(lib2, skip_samples=False, incremental=True)
        assert probe_calls == []
        assert checker.reused_from_ledger == 2
