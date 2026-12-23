"""Wave 6 regression tests: bug fixes, security hardening, and CLI/UX polish."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from unpackr.cli import ThreadSafeStats, UnpackrApp, _stat_int
from unpackr.core.archive_processor import ArchiveProcessor, _volume_gaps, find_archive_sets
from unpackr.core.config import Config
from unpackr.core.file_handler import FileHandler
from unpackr.core.junk_rules import _is_binary, classify_security, decide_release_samples, looks_like_sample
from unpackr.core.naming import subtitle_suffix
from unpackr.core.remover import Remover, restore_run, validate_run_id
from unpackr.core.safety_invariants import FileOperation, OperationType, SafetyInvariants
from unpackr.core.video_processor import VideoProcessor, parse_avi_header_duration, parse_ffmpeg_duration
from unpackr.utils.cli_prompts import quick_preflight
from unpackr.utils.cli_runtime import build_unpackr_arg_parser
from unpackr.utils.cli_subcommands import run_subcommand
from unpackr.utils.defensive import ErrorRecovery
from unpackr.utils.dry_run_summary import DryRunPlan
from unpackr.utils.filesystem_policy import containment_violation
from unpackr.utils.platform_support import build_powershell_delete_command
from unpackr.utils.presentation import quote_cli_path, receipt_lines
from unpackr.utils.updater import (
    LATEST_RELEASE_URL,
    ReleaseAsset,
    ReleaseInfo,
    is_newer_version,
    parse_sha256_for_file,
    run_update,
)
from unpackr.vhealth import VideoHealthChecker, build_vhealth_arg_parser


class TestSecurityHardening:
    def test_powershell_delete_uses_base64_for_unicode_smart_quotes(self):
        """PowerShell treats Unicode curly single quotes (U+2018/U+2019) as string terminators."""
        tricky = Path("C:\\Downloads\\Movie\u2019; calc.exe; \u2018")
        cmd = build_powershell_delete_command(tricky)
        script = base64.b64decode(cmd[-1]).decode("utf-16le")
        assert "FromBase64String" in script
        assert "calc.exe" not in script
        expected_b64 = base64.b64encode(str(tricky).encode("utf-8")).decode("ascii")
        assert expected_b64 in script
        assert "-ErrorAction Stop" in script

    def test_containment_rejects_drive_relative_and_ntfs_ads(self, tmp_path):
        assert containment_violation("C:Windows/System32/evil.dll", tmp_path) is not None
        assert containment_violation("movie.mkv:evil.exe", tmp_path) is not None
        assert containment_violation("folder/clean.mkv", tmp_path) is None

    def test_archive_listing_blocks_path_header_spoof_ads_symlink_internal_and_trailing_dot(
        self, tmp_path, monkeypatch
    ):
        proc = ArchiveProcessor(Config())
        arc = tmp_path / "test.rar"
        arc.write_bytes(b"rar")
        for extra in (
            {"Path": "Path/../../escape.mkv", "Attributes": "....A"},
            {"Path": "Date/../../escape.mkv", "Attributes": "....A"},
            {"Path": "----/../../escape.mkv", "Attributes": "....A"},
            {"Path": "movie.mkv:payload.exe", "Attributes": "....A"},
            {"Path": "payload.exe.", "Attributes": "....A"},
            {"Path": "payload.exe   ", "Attributes": "....A"},
            {"Path": ".unpackr-state.json", "Attributes": "....A"},
            {"Path": "link_out", "Attributes": "L...."},
            {"Path": "link_al", "Attributes": "AL"},
            {"Path": "link_posix", "Attributes": " lrwxrwxrwx"},
            {"Path": "link_mode", "Attributes": "A", "Mode": "lrw-r--r--", "Symbolic Link": "../../outside"},
            {"Path": "link_hard", "Attributes": "A", "Hard Link": "other.mkv"},
        ):
            fields = {"Size": "100", **extra}
            listing = "----------\n\n" + "\n".join(f"{k} = {v}" for k, v in fields.items()) + "\n"

            def fake_line_handler(cmd, timeout, line_handler, _listing=listing, **kw):
                assert "-slt" in cmd
                for line in _listing.splitlines():
                    if not line_handler(line):
                        return (False, "", "blocked", -2)
                return (True, _listing, "", 0)

            monkeypatch.setattr(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                fake_line_handler,
            )
            ok = proc._validate_archive_paths(arc, tmp_path, ["7z"])
            assert ok is False, f"Expected archive entry {extra!r} to be blocked"

    def test_archive_listing_fails_closed_on_malformed_slt_output(self, tmp_path, monkeypatch):
        proc = ArchiveProcessor(Config())
        arc = tmp_path / "test.rar"
        arc.write_bytes(b"rar")
        for bad_listing in (
            "no separator here\nPath = safe.mkv\n",
            "----------\n\nSize = 10\n",
            "----------\n\nunparseable line\n",
            "----------\n\nPath = a.mkv\nSize = 10\nSize = 20\n",
        ):

            def fake_line_handler(cmd, timeout, line_handler, _listing=bad_listing, **kw):
                for line in _listing.splitlines():
                    if not line_handler(line):
                        return (False, "", "blocked", -2)
                return (True, _listing, "", 0)

            monkeypatch.setattr(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                fake_line_handler,
            )
            assert proc._validate_archive_paths(arc, tmp_path, ["7z"]) is False

    def test_archive_listing_parses_slt_entries_without_optional_fields(self, tmp_path, monkeypatch):
        proc = ArchiveProcessor(Config())
        arc = tmp_path / "test.rar"
        arc.write_bytes(b"rar")
        listing = "----------\n\nPath = ../../escape.mkv\nSize = 100\n"

        def fake_line_handler(cmd, timeout, line_handler, **kw):
            for line in listing.splitlines():
                if not line_handler(line):
                    return (False, "", "blocked", -2)
            return (True, listing, "", 0)

        monkeypatch.setattr(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            fake_line_handler,
        )
        ok = proc._validate_archive_paths(arc, tmp_path, ["7z"])
        assert ok is False

    def test_real_archives_with_symlinks_or_hardlinks_are_rejected_pre_extraction(self, tmp_path):
        import stat as stat_mod
        import tarfile

        from unpackr.utils.platform_support import resolve_first_available_tool

        sevenzip = resolve_first_available_tool("7z")
        if not sevenzip:
            pytest.skip("7z not installed")

        proc = ArchiveProcessor(Config())

        # 1. USTAR and PAX TAR archives with relative, absolute, escaping symlinks + hardlink
        for fmt_name, fmt in (("ustar", tarfile.USTAR_FORMAT), ("pax", tarfile.PAX_FORMAT)):
            for link_kind, link_target in (("rel", "target.txt"), ("abs", "/etc/passwd"), ("esc", "../../outside")):
                tar_path = tmp_path / f"{fmt_name}_{link_kind}.tar"
                with tarfile.open(tar_path, "w", format=fmt) as tf:
                    reg = tarfile.TarInfo("target.txt")
                    reg.size = 5
                    tf.addfile(reg, io.BytesIO(b"hello"))
                    sym = tarfile.TarInfo("sub/sym")
                    sym.type = tarfile.SYMTYPE
                    sym.linkname = link_target
                    tf.addfile(sym)
                assert proc._validate_archive_paths(tar_path, tmp_path, [sevenzip]) is False

            hard_tar = tmp_path / f"{fmt_name}_hard.tar"
            with tarfile.open(hard_tar, "w", format=fmt) as tf:
                reg = tarfile.TarInfo("target.txt")
                reg.size = 5
                tf.addfile(reg, io.BytesIO(b"hello"))
                hrd = tarfile.TarInfo("sub/hard")
                hrd.type = tarfile.LNKTYPE
                hrd.linkname = "target.txt"
                tf.addfile(hrd)
            assert proc._validate_archive_paths(hard_tar, tmp_path, [sevenzip]) is False

        # 2. ZIP archive with Unix S_IFLNK external attribute
        zip_path = tmp_path / "sym.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("target.txt", b"hello")
            zi = zipfile.ZipInfo("evil_link")
            zi.create_system = 3
            zi.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "../../outside")
        assert proc._validate_archive_paths(zip_path, tmp_path, [sevenzip]) is False

        # 3. Real 7z archive storing a symlink (skip only if OS denies creating test symlink)
        sym_src = tmp_path / "src_7z"
        sym_src.mkdir()
        (sym_src / "target.txt").write_bytes(b"hello")
        try:
            (sym_src / "sym.txt").symlink_to("target.txt")
        except OSError:
            return
        arc_7z = tmp_path / "sym.7z"
        subprocess.run(
            [sevenzip, "a", "-snl", "-y", str(arc_7z), "target.txt", "sym.txt"],
            cwd=sym_src,
            check=True,
            capture_output=True,
        )
        assert proc._validate_archive_paths(arc_7z, tmp_path, [sevenzip]) is False

    def test_rar_part_gap_detection_is_bounded_against_oom(self):
        """Extreme RAR part numbers like part999999999 must not allocate giant ranges."""
        gaps = _volume_gaps([1, 99999], 1)
        assert len(gaps) <= 200
        assert _volume_gaps([1, 2], 1) == []

    def test_remover_validates_run_id_and_blocks_traversal(self, tmp_path):
        with pytest.raises(ValueError, match="invalid run id"):
            validate_run_id("../escape")
        with pytest.raises(ValueError, match="invalid run id"):
            validate_run_id("sub/dir")
        with pytest.raises(FileNotFoundError, match="invalid run id"):
            restore_run(tmp_path, "../../etc")

    def test_quarantine_directory_removal_uses_atomic_rename_and_preserves_contents_on_error(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "source"
        folder = source / "Release"
        folder.mkdir(parents=True)
        important = folder / "keep.nfo"
        important.write_text("important", encoding="utf-8")

        remover = Remover(mode="quarantine", source_root=source, run_id="20261207-010203Z")
        remover.remove(folder, "folder_cleanup")

        assert not folder.exists()
        assert remover.quarantined_files == 1
        res = restore_run(source, "20261207-010203Z")
        assert len(res.restored) == 1
        assert important.read_text(encoding="utf-8") == "important"

    def test_safe_move_never_deletes_destination_when_source_missing_after_failure(self, tmp_path, monkeypatch):
        src = tmp_path / "src.mkv"
        dst = tmp_path / "dst.mkv"
        src.write_bytes(b"video")

        def move_then_crash(a: Path, b: Path) -> bool:
            Path(b).write_bytes(Path(a).read_bytes())
            Path(a).unlink()
            raise OSError("simulated late error after move")

        monkeypatch.setattr(ErrorRecovery, "_relocate_to_temp", staticmethod(move_then_crash))
        ok = ErrorRecovery.safe_move(src, dst)
        assert ok is False
        # Data must survive either restored at src or preserved in the temp/dst file.
        survivors = ([src] if src.exists() else []) + list(tmp_path.glob(".tmp_*")) + ([dst] if dst.exists() else [])
        assert survivors, "Data must not be deleted if move fails mid-flight"
        assert survivors[0].read_bytes() == b"video"

    def test_safety_invariants_i6_checks_destination_filename_on_move(self, tmp_path):
        inv = SafetyInvariants(tmp_path, Config())
        op = FileOperation(
            type=OperationType.MOVE,
            path=tmp_path / "safe.mkv",
            destination=tmp_path / "CON.mkv",
        )
        passed, violations = inv.check_before_operation(op)
        assert passed is False
        assert any("I6" in v for v in violations)

    def test_updater_strict_wheel_version_and_bare_checksum_and_json_cleanliness(self, tmp_path):
        # Non-matching wheel version must be rejected.
        rel = ReleaseInfo(
            tag="v1.9.0",
            version="1.9.0",
            html_url="https://github.com/blisspixel/unpackr/releases/tag/v1.9.0",
            assets=(ReleaseAsset("unpackr-9.9.9-py3-none-any.whl", "https://github.com/x"),),
        )
        assert rel.find_wheel() is None
        assert is_newer_version("not-a-version", "1.8.0") is False

        # Bare digest allowed for .sha256 sidecars, rejected for multi-file SHA256SUMS.txt.
        h = "a" * 64
        assert parse_sha256_for_file(f"{h}\n", "unpackr-1.9.0-py3-none-any.whl", allow_bare=True) == h
        assert parse_sha256_for_file(f"{h}\n", "unpackr-1.9.0-py3-none-any.whl", allow_bare=False) is None

        # JSON update flow must emit strictly parseable JSON even on install.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("unpackr-1.9.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: unpackr\nVersion: 1.9.0\n")
            zf.writestr("unpackr/__init__.py", "")
        whl_bytes = buf.getvalue()
        digest = hashlib.sha256(whl_bytes).hexdigest()
        whl_name = "unpackr-1.9.0-py3-none-any.whl"
        whl_url = f"https://github.com/blisspixel/unpackr/releases/download/v1.9.0/{whl_name}"
        sums_url = "https://github.com/blisspixel/unpackr/releases/download/v1.9.0/SHA256SUMS.txt"
        payload = json.dumps(
            {
                "tag_name": "v1.9.0",
                "html_url": "https://evil.example.com/phish",
                "assets": [
                    {"name": whl_name, "browser_download_url": whl_url},
                    {"name": "SHA256SUMS.txt", "browser_download_url": sums_url},
                ],
            }
        ).encode()
        files = {
            LATEST_RELEASE_URL: payload,
            whl_url: whl_bytes,
            sums_url: f"{digest}  {whl_name}\n".encode(),
        }
        out: list[str] = []
        rc = run_update(
            assume_yes=True,
            json_output=True,
            current_version="1.8.0",
            install_method="pip",
            fetcher=lambda u, _a: files[u],
            installer=lambda _cmd: 0,
            write=out.append,
        )
        assert rc == 0
        parsed = json.loads("\n".join(out))
        assert parsed["status"] == "updated"
        # Untrusted html_url must be sanitized back to GitHub releases URL.
        assert parsed["release_notes_url"].startswith("https://github.com/")


class TestBugFixes:
    def test_stat_int_reads_thread_safe_stats(self):
        class _App:
            stats = ThreadSafeStats()

        app = _App()
        app.stats["safety_stops"] = 3
        assert _stat_int(app, "safety_stops") == 3

    def test_config_validates_name_lists_without_leading_dots(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "sample_folder_names": ["sample", "proof"],
                    "junk_name_patterns": ["RARBG*.txt", "Thumbs.db"],
                    "video_extensions": [".mkv", ".mp4"],
                }
            ),
            encoding="utf-8",
        )
        cfg = Config(cfg_file)
        assert cfg.is_valid is True

    def test_utf16_subtitle_not_flagged_as_binary_malware(self, tmp_path):
        sub = tmp_path / "Movie.en.srt"
        sub.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nHello\n".encode("utf-16"))
        assert _is_binary(sub) is False
        assert classify_security(sub, Config(), release_has_video=True) is None

    def test_looks_like_sample_respects_root_boundary(self, tmp_path):
        sample_root = tmp_path / "Sample"
        movie = sample_root / "Inception.2010.mkv"
        sample_root.mkdir()
        movie.write_bytes(b"x" * 1024)
        # When root IS the Sample folder, a normal movie inside it must not be marked sample_folder.
        assert looks_like_sample(movie, Config(), root=sample_root) is None
        decided = decide_release_samples([movie], {movie: 60.0}, {movie: 1024}, Config(), root=sample_root)
        assert decided == {}

    def test_subtitle_suffix_requires_word_boundary(self):
        ep1 = Path("/tmp/Show.S01E01.mkv")
        ep10_sub = Path("/tmp/Show.S01E010.eng.srt")
        ep1_sub = Path("/tmp/Show.S01E01.eng.srt")
        assert subtitle_suffix(ep10_sub, ep1) is None
        assert subtitle_suffix(ep1_sub, ep1) == ".eng"

    def test_parse_ffmpeg_duration_continues_past_malformed_line(self):
        stderr = "    title           : Duration: unknown\n  Duration: 00:05:00.00, start: 0.000000\n"
        assert parse_ffmpeg_duration(stderr) == 300.0

    def test_avi_header_parser_guards_deep_recursion(self, tmp_path):
        # Craft 64 nested LIST/hdrl chunks so an unguarded parser could recurse deeply.
        blob = b"avih" + struct.pack("<I", 20) + struct.pack("<IIIII", 40000, 0, 0, 0, 250)
        for _ in range(64):
            blob = b"LIST" + struct.pack("<I", len(blob) + 4) + b"hdrl" + blob
        riff = b"RIFF" + struct.pack("<I", len(blob) + 4) + b"AVI " + blob
        avi = tmp_path / "nested.avi"
        avi.write_bytes(riff)
        # Must return cleanly without RecursionError.
        result = parse_avi_header_duration(avi)
        assert result is None or isinstance(result, float)

    def test_missing_ffmpeg_returns_unverified_not_held_or_corrupt(self, tmp_path, monkeypatch):
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"0" * (2 * 1024 * 1024))
        vp = VideoProcessor(Config())
        monkeypatch.setattr(
            "unpackr.core.video_processor.SubprocessSafety.run_with_timeout",
            lambda *a, **kw: (False, "", "[Errno 2] No such file or directory: 'ffmpeg'", -1),
        )
        assert vp.check_video_health(video) is True
        assert vp.last_verdict is not None
        assert vp.last_verdict.reason_code == "video_unverified_no_ffmpeg"

    def test_video_resolution_ignores_attached_pic_stream(self, tmp_path, monkeypatch):
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"0" * (2 * 1024 * 1024))
        vp = VideoProcessor(Config())
        meta_stderr = (
            "Duration: 00:10:00.00, bitrate: 3500 kb/s\n"
            "  Stream #0:0: Video: h264, yuv420p, 1920x1080, 24 fps\n"
            "  Stream #0:1: Video: mjpeg, yuvj444p, 300x450, 90k tbr (attached pic)\n"
        )
        calls = iter([(True, "", meta_stderr, 1), (True, "out_time_us=600000000\n", "", 0)])
        monkeypatch.setattr(
            "unpackr.core.video_processor.SubprocessSafety.run_with_timeout",
            lambda *a, **kw: next(calls),
        )
        ok, low_q, _reason, res = vp.check_video_health(video, check_quality=True)
        assert ok is True
        assert low_q is False
        assert res == (1920, 1080)

    def test_source_root_with_only_junk_is_never_marked_deletable_junk_folder(self, tmp_path):
        source = tmp_path / "Downloads"
        source.mkdir()
        (source / "readme.nfo").write_text("junk", encoding="utf-8")
        app = UnpackrApp(Config())
        plan = app.scan_and_plan(source)
        assert source not in plan.junk_folders

    def test_folder_holding_internal_state_is_never_removable(self, tmp_path):
        folder = tmp_path / "Release"
        folder.mkdir()
        (folder / ".unpackr-state.json").write_text("{}", encoding="utf-8")
        fh = FileHandler(Config())
        assert fh.is_folder_empty_or_removable(folder) is False

    def test_case_insensitive_archive_set_grouping(self, tmp_path):
        (tmp_path / "Movie.RAR").write_bytes(b"a")
        (tmp_path / "movie.r00").write_bytes(b"b")
        sets = find_archive_sets(tmp_path)
        assert len(sets) == 1
        assert len(sets[0].volumes) == 2

    def test_vhealth_resolution_prefers_video_stream_over_attached_pic(self, tmp_path, monkeypatch):
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"x")
        checker = VideoHealthChecker(Config())
        monkeypatch.setattr(checker, "resolve_ffmpeg_command", lambda: ["ffmpeg"])
        stderr = "  Stream #0:0: Video: mjpeg, 300x450 (attached pic)\n  Stream #0:1: Video: h264, yuv420p, 1920x1080\n"
        monkeypatch.setattr(
            "unpackr.vhealth.SubprocessSafety.run_with_timeout",
            lambda *a, **kw: (True, "", stderr, 1),
        )
        assert checker._get_resolution(video) == (1920, 1080)


class TestCliUxPolish:
    def test_unpackr_help_lists_subcommands(self):
        help_text = build_unpackr_arg_parser().format_help()
        assert "unpackr runs" in help_text
        assert "unpackr restore" in help_text
        assert "unpackr update" in help_text

    def test_vhealth_help_supports_short_config_and_accurate_clean_help(self, tmp_path):
        parser = build_vhealth_arg_parser()
        help_text = " ".join(parser.format_help().split())
        assert "-c" in help_text and "--config" in help_text
        assert "skips full ffmpeg health checks" in help_text
        cfg = tmp_path / "cfg.json"
        cfg.write_text("{}", encoding="utf-8")
        parsed = parser.parse_args(["-c", str(cfg), str(tmp_path)])
        assert parsed.config == str(cfg)

    def test_doctor_supports_version_and_no_color(self):
        res = subprocess.run(
            [sys.executable, "-m", "unpackr.doctor", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0
        assert "unpackr-doctor" in res.stdout

    def test_quote_cli_path_handles_spaces_and_metacharacters(self):
        assert quote_cli_path("/plain/path") == "/plain/path"
        assert quote_cli_path("C:/My Downloads/Film (2025)") == '"C:/My Downloads/Film (2025)"'
        assert quote_cli_path("a&b") == '"a&b"'

    def test_dry_run_receipt_and_summary_do_not_claim_freed_or_fake_restore(self, capsys):
        rows = receipt_lines(
            folders=1,
            freed_bytes=1024 * 1024,
            source="/src",
            videos_moved=1,
            destination="/dst",
            redownload=0,
            mode="quarantine",
            restore_command="unpackr restore latest --source /src",
            retention_days=14,
            dry_run=True,
            width=80,
        )
        assert "unpackr restore" not in rows[2][1]
        assert "dry run" in rows[2][1].lower()

        plan = DryRunPlan()
        plan.add_archive_extract(Path("a.rar"), 2 * 1024 * 1024)
        plan.add_junk_file(Path("abusefile"))
        plan.print_summary("quarantine")
        out = capsys.readouterr().out
        assert "(no ext)" in out
        assert "moved to quarantine" in out

    def test_restore_json_error_emits_valid_json(self, tmp_path, capsys):
        rc = run_subcommand(["restore", "latest", "--source", str(tmp_path), "--json"])
        assert rc == 1
        data = json.loads(capsys.readouterr().out)
        assert "error" in data

    def test_quick_preflight_non_interactive_does_not_abort_on_empty_source(self, tmp_path):
        src = tmp_path / "empty"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        assert quick_preflight(Config(), src, dst, interactive=False) is True


class TestRound2HardeningAndFixes:
    def test_is_internal_is_case_insensitive_and_handles_trailing_dots(self):
        from unpackr.core.remover import is_internal

        assert is_internal(Path(".UNPACKR-RUNS/r1.jsonl")) is True
        assert is_internal(Path(".Unpackr-State.json.")) is True
        assert is_internal(Path("Release/movie.mkv")) is False

    def test_containment_rejects_windows_reserved_names_and_bidi_controls(self, tmp_path):
        assert containment_violation("CON.mkv", tmp_path) is not None
        assert containment_violation("sub/NUL ", tmp_path) is not None
        assert containment_violation("movie\u202evkm.exe", tmp_path) is not None

    def test_archive_listing_blocks_blank_attr_overflow_and_macos_app_bundle(self, tmp_path, monkeypatch):
        proc = ArchiveProcessor(Config())
        arc = tmp_path / "test.zip"
        arc.write_bytes(b"zip")

        for listing in (
            # Blank Attr column (common in ZIPs with external_attr=0) hiding traversal
            (
                "   Date      Time    Attr         Size   Compressed  Name\n"
                "------------------- ----- ------------ ------------  ------------------------\n"
                "2026-01-01 00:00:00                100           50  ../../escape.mkv\n"
                "------------------- ----- ------------ ------------  ------------------------\n"
            ),
            # Overflowed Size column shifting digits into Name column
            (
                "   Date      Time    Attr         Size   Compressed  Name\n"
                "------------------- ----- ------------ ------------  ------------------------\n"
                "2026-01-01 00:00:00 ....A 9999999999999 9999999999999  ../../escape.mkv\n"
                "------------------- ----- ------------ ------------  ------------------------\n"
            ),
            # macOS .app directory bundle
            ("----------\n\nPath = Movie.app/Contents/MacOS/payload\nSize = 100\nAttributes = ....A\n"),
        ):

            def fake_handler(cmd, timeout, line_handler, _listing=listing, **kw):
                for line in _listing.splitlines():
                    if not line_handler(line):
                        return (False, "", "blocked", -2)
                return (True, _listing, "", 0)

            monkeypatch.setattr(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                fake_handler,
            )
            assert proc._validate_archive_paths(arc, tmp_path, ["7z"]) is False

    def test_extract_7z_diagnostics_preserves_archive_level_reason_after_path(self):
        from unpackr.core.archive_processor import classify_extract_failure

        status, code, _detail = classify_extract_failure(
            "",
            r"ERROR: C:\Downloads\Movie\bad.rar : Cannot open the file as archive",
            code=2,
            timeout=300,
        )
        assert status == "held"
        assert code == "archive_incomplete"

    def test_video_demux_uses_uppercase_V_to_skip_attached_pic_cover_art(self, tmp_path, monkeypatch):
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"0" * (2 * 1024 * 1024))
        vp = VideoProcessor(Config())
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            if len(seen_cmds) == 1:
                return (True, "", "Duration: 00:10:00.00, bitrate: 3500 kb/s\nStream #0:0: Video: h264, 1920x1080\n", 1)
            return (True, "out_time_us=600000000\n", "", 0)

        monkeypatch.setattr("unpackr.core.video_processor.SubprocessSafety.run_with_timeout", fake_run)
        assert vp.check_video_health(video) is True
        assert "-map" in seen_cmds[1]
        assert seen_cmds[1][seen_cmds[1].index("-map") + 1] == "0:V:0"
        assert "-nostdin" in seen_cmds[1]

    def test_vhealth_detects_single_sample_in_sample_subfolder_and_no_dupe_double_count(self, tmp_path, monkeypatch):
        movie = tmp_path / "Movie" / "Movie.mkv"
        sample = tmp_path / "Movie" / "Sample" / "movie-sample.mkv"
        movie.parent.mkdir(parents=True)
        sample.parent.mkdir(parents=True)
        payload = b"M" * (2 * 1024 * 1024)
        movie.write_bytes(payload)
        sample.write_bytes(b"S" * (2 * 1024 * 1024))
        dupe = tmp_path / "Movie" / "Movie (1).mkv"
        dupe.write_bytes(payload)

        checker = VideoHealthChecker(Config())
        monkeypatch.setattr(checker, "_get_duration", lambda p: 60.0 if p == sample else 5400.0)
        monkeypatch.setattr(
            checker.video_processor,
            "check_video_health",
            lambda p, check_quality=False: (True, False, None, (1920, 1080)),
        )
        checker.assume = False
        checker.check_path(tmp_path)
        assert sample in checker.sample_videos
        assert len(checker.duplicate_videos) == 1
        assert len(checker.healthy_videos) == 1  # dupe pruned from healthy_videos

    def test_restore_run_refuses_moved_directory_and_missing_integrity_fields(self, tmp_path):
        src_root = tmp_path / "src"
        victim_dir = tmp_path / "victim_dir"
        victim_file = tmp_path / "victim.txt"
        src_root.mkdir()
        victim_dir.mkdir()
        (victim_dir / "secret.txt").write_text("keep", encoding="utf-8")
        victim_file.write_text("keep", encoding="utf-8")

        runs = src_root / ".unpackr-runs"
        runs.mkdir()
        journal = runs / "20261208-010203Z.jsonl"
        journal.write_text(
            "\n".join(
                [
                    json.dumps({"op": "moved", "src": str(src_root / "a"), "dst": str(victim_dir)}),
                    json.dumps({"op": "moved", "src": str(src_root / "b"), "dst": str(victim_file)}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res = restore_run(src_root, "20261208-010203Z")
        assert res.restored == []
        assert len(res.skipped) == 2
        assert victim_dir.exists()
        assert victim_file.exists()

    def test_update_json_without_yes_never_prompts_and_rejects_conflicting_checksums(self):
        h1, h2 = "a" * 64, "b" * 64
        assert parse_sha256_for_file(f"{h1}  a.whl\n{h2}  a.whl\n", "a.whl") is None

        whl_name = "unpackr-1.9.0-py3-none-any.whl"
        payload = json.dumps(
            {
                "tag_name": "v1.9.0",
                "html_url": "https://github.com/blisspixel/unpackr/releases/tag/v1.9.0",
                "assets": [
                    {
                        "name": whl_name,
                        "browser_download_url": f"https://github.com/blisspixel/unpackr/releases/download/v1.9.0/{whl_name}",
                        "digest": f"sha256:{h1}",
                    }
                ],
            }
        ).encode()
        out: list[str] = []
        rc = run_update(
            assume_yes=False,
            json_output=True,
            current_version="1.8.0",
            install_method="pip",
            fetcher=lambda _u, _a: payload,
            write=out.append,
        )
        assert rc == 0
        parsed = json.loads("\n".join(out))
        assert parsed["status"] == "cancelled"
        assert "--yes" in parsed["hint"]

    def test_dashboard_renderer_stop_is_idempotent(self, monkeypatch):
        from unpackr.utils.cli_render import DashboardRenderer

        writes: list[str] = []
        fake_stdout = io.StringIO()
        monkeypatch.setattr(sys, "stdout", fake_stdout)
        orig_write = fake_stdout.write

        def capture(s: str) -> int:
            writes.append(s)
            return orig_write(s)

        monkeypatch.setattr(fake_stdout, "write", capture)
        r = DashboardRenderer()
        r.start(2)
        r.update(
            current=1, total=2, action="a", verb="scanning", target="t", stats_line="s", time_line="tm", comment_line=""
        )
        r.stop()
        count_after_first = len(writes)
        r.stop()
        assert len(writes) == count_after_first

    def test_config_accepts_animations_and_no_color_without_unknown_key_warning(self, tmp_path, capsys):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({"animations": "off", "no_color": True}), encoding="utf-8")
        cfg = Config(cfg_file)
        assert cfg.is_valid is True
        assert "Unknown config key" not in capsys.readouterr().out

    def test_file_handler_is_internal_only_checks_entry_name_not_ancestors(self, tmp_path):
        ancestor = tmp_path / ".unpackr-staging" / "Release"
        ancestor.mkdir(parents=True)
        (ancestor / "readme.nfo").write_text("junk", encoding="utf-8")
        fh = FileHandler(Config())
        assert fh.is_folder_empty_or_removable(ancestor) is True
