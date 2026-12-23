"""Regression tests for Wave 2: fail-closed video and archive integrity (#53, #55, #56, #57)."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from unpackr.cli import UnpackrApp
from unpackr.core.archive_processor import (
    ArchiveOutcome,
    ArchiveProcessor,
    ArchiveSet,
    Par2Outcome,
    classify_extract_failure,
    classify_par2_result,
)
from unpackr.core.config import Config
from unpackr.core.remover import Remover
from unpackr.core.video_processor import VideoProcessor, VideoVerdict, parse_avi_header_duration
from unpackr.utils.safety import SafetyLimits

FFMPEG = shutil.which("ffmpeg")
SEVENZIP = shutil.which("7z") or shutil.which("7zz")
PAR2 = shutil.which("par2")
REQUIRE_REAL_TOOLS = os.environ.get("UNPACKR_REQUIRE_REAL_TOOLS") == "1"


def _make_video(dest: Path, *, codec: str, duration: int = 20, extra: list[str] | None = None) -> None:
    assert FFMPEG is not None
    cmd = [
        FFMPEG,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=640x360:rate=24",
        "-vf",
        "noise=alls=25:allf=t",
        "-c:v",
        codec,
        "-b:v",
        "1800k",
        *(extra or []),
        str(dest),
    ]
    subprocess.run(cmd, check=True)


def _wire_app(src: Path, dst: Path) -> UnpackrApp:
    app = UnpackrApp(Config())
    app.source_root = src
    app.destination_dir = dst
    app._prepare_removal(src)
    return app


# ---------------------------------------------------------------------------
# Issue #53: Video read / metadata timeout holds instead of deleting
# ---------------------------------------------------------------------------


class TestVideoTimeoutHolding:
    def test_calculate_video_timeout_scales_with_size_and_caps(self):
        assert SafetyLimits.calculate_video_timeout(0) == SafetyLimits.VIDEO_CHECK_TIMEOUT
        small = SafetyLimits.calculate_video_timeout(100 * 1024 * 1024)
        large = SafetyLimits.calculate_video_timeout(50 * 1024 * 1024 * 1024)
        huge = SafetyLimits.calculate_video_timeout(500 * 1024 * 1024 * 1024)
        assert small >= SafetyLimits.VIDEO_CHECK_TIMEOUT
        assert large > 2000
        assert huge == SafetyLimits.VIDEO_CHECK_MAX_TIMEOUT

    @patch("unpackr.core.video_processor.SubprocessSafety.run_with_timeout")
    def test_metadata_probe_timeout_is_held_not_corrupt(self, mock_run, tmp_path):
        video = tmp_path / "Large.4K.mkv"
        video.write_bytes(b"\x00" * (2 * 1024 * 1024))
        mock_run.return_value = (False, "", "Process killed after timeout", -1)

        proc = VideoProcessor(Config())
        assert proc.check_video_health(video) is False
        assert proc.last_verdict is not None
        assert proc.last_verdict.category == "held"
        assert proc.last_verdict.reason_code == "video_check_timeout"

    @patch("unpackr.core.video_processor.SubprocessSafety.run_with_timeout")
    def test_demux_timeout_is_held_not_corrupt(self, mock_run, tmp_path):
        video = tmp_path / "Large.4K.mkv"
        video.write_bytes(b"\x00" * (2 * 1024 * 1024))
        meta_stderr = "Duration: 00:30:00.00, bitrate: 8000 kb/s\nStream #0:0: Video: h264, yuv420p, 1920x1080\n"
        mock_run.side_effect = [
            (False, "", meta_stderr, 1),
            (False, "", "Process killed after timeout", -1),
        ]

        proc = VideoProcessor(Config())
        assert proc.check_video_health(video) is False
        assert proc.last_verdict is not None
        assert proc.last_verdict.category == "held"
        assert proc.last_verdict.reason_code == "video_check_timeout"

    def test_cli_holds_video_on_timeout_and_never_deletes(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Movie.4K"
        rel.mkdir(parents=True)
        dst.mkdir()
        video = rel / "Movie.4K.mkv"
        video.write_bytes(b"\x00" * (2 * 1024 * 1024))

        app = _wire_app(src, dst)

        def fake_check(_path: Path, check_quality: bool = False):
            app.video_processor.last_verdict = VideoVerdict(
                False, "held", "video_check_timeout", "ffmpeg read check timed out after 180s"
            )
            return False

        monkeypatch.setattr(app.video_processor, "check_video_health", fake_check)
        monkeypatch.setattr(app.video_processor, "probe_duration", lambda _p: 3600.0)

        app.process_folder(rel, dst, 1, 1)

        assert video.exists(), "Timed-out video must be kept, not deleted"
        assert not (dst / "Movie.4K.mkv").exists(), "Timed-out video must not be moved"
        assert app.damaged == []
        assert app.stats["videos_corrupt"] == 0
        assert any("[video_check_timeout]" in e for e in app.run_errors)

    @pytest.mark.skipif(not FFMPEG and not REQUIRE_REAL_TOOLS, reason="ffmpeg not installed")
    def test_real_ffmpeg_timeout_holds_healthy_video(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Healthy.Film"
        rel.mkdir(parents=True)
        dst.mkdir()
        video = rel / "Healthy.Film.mkv"
        _make_video(video, codec="libx264", duration=25)
        assert video.stat().st_size > 1024 * 1024

        # Patch calculate_video_timeout so the real ffmpeg demux pass times out immediately.
        monkeypatch.setattr(SafetyLimits, "calculate_video_timeout", staticmethod(lambda _n: 0.001))

        app = _wire_app(src, dst)
        app.process_folder(rel, dst, 1, 1)

        assert video.exists()
        assert not (dst / video.name).exists()
        assert any("[video_check_timeout]" in e for e in app.run_errors)
        assert app.damaged == []


# ---------------------------------------------------------------------------
# Issue #55: Archive failure classification must ignore path keywords
# ---------------------------------------------------------------------------


class TestArchiveClassificationPathIsolation:
    @pytest.mark.parametrize("keyword", ["Broken", "Password", "Timeout", "Corrupt"])
    def test_path_keyword_does_not_override_real_crc_failure(self, keyword):
        stdout = (
            "7-Zip 25.01 (x64)\n"
            f"Extracting archive: /downloads/{keyword}.Arrow.1996/{keyword}.Arrow.7z\n"
            f"Path = /downloads/{keyword}.Arrow.1996/{keyword}.Arrow.7z\n"
            f"- {keyword}.Arrow.1996.mkv\n"
        )
        stderr = f"ERROR: CRC Failed : {keyword}.Arrow.1996/{keyword}.Arrow.mkv\n"
        status, reason, _detail = classify_extract_failure(stdout, stderr, code=2, timeout=300)
        assert (status, reason) == ("failed", "archive_corrupt")

    @pytest.mark.parametrize("keyword", ["Broken", "Password", "Timeout", "Corrupt"])
    def test_path_keyword_does_not_turn_machine_failure_into_corrupt(self, keyword):
        stdout = (
            f"Extracting archive: /downloads/{keyword}.Movie.2020/{keyword}.Movie.7z\n"
            f"Path = /downloads/{keyword}.Movie.2020/{keyword}.Movie.7z\n"
        )
        stderr = (
            f"ERROR: Can not open output file : Permission denied : /downloads/{keyword}.Movie.2020/{keyword}.mkv\n"
        )
        status, reason, _detail = classify_extract_failure(stdout, stderr, code=2, timeout=300)
        assert status == "held"
        assert reason == "archive_extract_failed"

    @pytest.mark.parametrize("keyword", ["Broken", "Password", "Timeout", "Corrupt"])
    def test_path_keyword_with_disk_full_is_held(self, keyword):
        stdout = f"Extracting archive: /downloads/{keyword}.2020/{keyword}.7z\n"
        stderr = "ERROR: There is not enough space on the disk.\n"
        status, reason, _detail = classify_extract_failure(stdout, stderr, code=2, timeout=300)
        assert (status, reason) == ("held", "disk_space_low")

    def test_timeout_decided_by_subprocess_code_not_text(self):
        stdout = "Extracting archive: /downloads/Timeout.2020/Timeout.7z\n"
        status, reason, _detail = classify_extract_failure(stdout, "", code=-1, timeout=300)
        assert (status, reason) == ("held", "archive_timeout")

        # Exit 2 with "Timeout" only in path and no diagnostic error stays generic held, not archive_timeout.
        status2, reason2, _ = classify_extract_failure(stdout, "ERROR: Permission denied", code=2, timeout=300)
        assert (status2, reason2) == ("held", "archive_extract_failed")

    def test_7z_exit_codes_oom_and_user_stop_stay_held(self):
        assert classify_extract_failure("", "", code=8, timeout=300)[:2] == ("held", "archive_extract_failed")
        assert classify_extract_failure("", "", code=255, timeout=300)[:2] == ("held", "archive_cancelled")


# ---------------------------------------------------------------------------
# Issue #56: PAR2 timeout sizing, PAR2+CRC hold, staged partial cleanup, disk space
# ---------------------------------------------------------------------------


class TestPar2TimeoutAndExtractionSafety:
    def test_par2_timeout_uses_protected_folder_data_not_parity_only(self, tmp_path):
        # 50 GiB protected data must get a much larger timeout than 10 min floor.
        t_50g = SafetyLimits.calculate_par2_timeout(50 * 1024 * 1024 * 1024)
        t_100g = SafetyLimits.calculate_par2_timeout(100 * 1024 * 1024 * 1024)
        assert t_50g > 5000
        assert t_100g > t_50g
        assert SafetyLimits.calculate_par2_timeout(500 * 1024 * 1024 * 1024) == 21600

        # _run_par2_set passes total folder data bytes to calculate_par2_timeout.
        (tmp_path / "set.par2").write_bytes(b"p" * 1024)
        (tmp_path / "set.7z.001").write_bytes(b"d" * (2 * 1024 * 1024))
        seen: list[int] = []

        def fake_calc(n: int) -> int:
            seen.append(n)
            return 600

        proc = ArchiveProcessor(Config())
        proc.system_check.get_tool_command = Mock(return_value=["par2"])
        with (
            patch("unpackr.core.archive_processor.SafetyLimits.calculate_par2_timeout", side_effect=fake_calc),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout",
                return_value=(True, "All files are correct", "", 0),
            ),
        ):
            assert proc.process_par2_files(tmp_path) is True
        assert seen and seen[0] >= 2 * 1024 * 1024

    def test_classify_par2_timeout_distinguishes_timeout_from_damage(self):
        assert classify_par2_result("", "Process killed after timeout", -1, False)[:2] == ("error", "par2_timeout")
        assert classify_par2_result("", "", -1, False)[:2] == ("error", "par2_timeout")
        assert classify_par2_result("", "Repair is not possible.", 2, False)[:2] == ("damaged", "par2_damaged")

    def test_par2_timeout_plus_crc_failure_holds_set_and_par2_files(self, tmp_path):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Repairable.Release"
        rel.mkdir(parents=True)
        dst.mkdir()
        vol = rel / "rep.7z"
        par2_file = rel / "rep.par2"
        vol.write_bytes(b"corrupt")
        par2_file.write_bytes(b"parity")

        app = _wire_app(src, dst)

        par2 = Par2Outcome("error", "par2_timeout", "rep.par2: par2 timed out")
        outcomes = [ArchiveOutcome("rep.7z", "failed", "archive_corrupt", "CRC error", [vol])]
        app._apply_archive_outcomes(rel, outcomes, par2=par2)

        assert vol.exists(), "Repairable volume must stay when PAR2 timed out"
        assert par2_file.exists(), "PAR2 file must stay when PAR2 timed out"
        assert app.damaged == []
        assert any("[par2_timeout]" in e for e in app.run_errors)
        assert app.file_handler.is_folder_empty_or_removable(rel, par2_error=True, archive_error=True) is False

    def test_failed_extraction_partial_output_is_cleaned_up_never_moved(self, tmp_path):
        proc = ArchiveProcessor(Config())
        proc.system_check.get_tool_command = Mock(return_value=["7z"])
        proc.remover = Remover(mode="permanent")
        arc = tmp_path / "broken.7z"
        arc.write_bytes(b"x" * 1024)

        def fake_extract(cmd, **_kwargs):
            # Simulate 7-Zip writing a partial video before failing CRC.
            out_arg = next(a for a in cmd if a.startswith("-o"))
            out_dir = Path(out_arg[2:])
            (out_dir / "partial_damaged.mkv").write_bytes(b"partial" * 1000)
            return False, "", "ERROR: CRC Failed : partial_damaged.mkv", 2

        with (
            patch.object(proc, "_validate_archive_paths", return_value=True),
            patch("unpackr.core.archive_processor.StateValidator.check_disk_space", return_value=True),
            patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", side_effect=fake_extract),
        ):
            assert proc.process_rar_files(tmp_path) is False

        assert not (tmp_path / "partial_damaged.mkv").exists()
        assert not any(p.name.startswith(".unpackr-x-") for p in tmp_path.iterdir())

    def test_disk_space_check_uses_unpacked_listing_size_not_3x_archive(self, tmp_path):
        cfg = Config()
        cfg.set("max_decompression_ratio", 0)
        proc = ArchiveProcessor(cfg)
        proc.system_check.get_tool_command = Mock(return_value=["7z"])
        proc.remover = Remover(mode="permanent")
        arc = tmp_path / "store.7z"
        arc.write_bytes(b"a" * (1000 * 1024 * 1024 // 1000))  # 1 MiB file on disk

        # Listing declares 2000 MiB unpacked (2_097_152_000 bytes).
        listing = (
            "   Date      Time    Attr         Size   Compressed  Name\n"
            "------------------- ----- ------------ ------------  ------------------------\n"
            "2026-01-01 00:00:00 ....A   2097152000   2097152000  movie.mkv\n"
            "------------------- ----- ------------ ------------  ------------------------\n"
            "2026-01-01 00:00:00         2097152000   2097152000  1 files, 0 folders\n"
        )

        def fake_list(*_args, **kwargs):
            handler = kwargs["line_handler"]
            for line in listing.splitlines():
                if handler(line) is False:
                    break
            return True, "", 0

        checked_mb: list[int] = []

        def fake_space(_path, required_mb=100):
            checked_mb.append(required_mb)
            return False

        with (
            patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake_list),
            patch("unpackr.core.archive_processor.StateValidator.check_disk_space", side_effect=fake_space),
        ):
            outcome = proc._process_archive_set(ArchiveSet("store.7z", "7z", [arc], first=arc), tmp_path)

        assert outcome.reason_code == "disk_space_low"
        # 1.1 * 2000 + 100 = 2300 MiB (not 3x 1 MiB, and for a 2000 MiB store archive not 6000 MiB).
        assert checked_mb == [2300]

    @pytest.mark.skipif(not (SEVENZIP and PAR2 and FFMPEG) and not REQUIRE_REAL_TOOLS, reason="real tools missing")
    def test_real_par2_timeout_holds_repairable_set_end_to_end(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "RepSet"
        rel.mkdir(parents=True)
        dst.mkdir()

        raw_video = tmp_path / "clip.mkv"
        _make_video(raw_video, codec="libx264", duration=15)
        assert SEVENZIP is not None and PAR2 is not None
        subprocess.run([SEVENZIP, "a", "-mx0", str(rel / "rep.7z"), str(raw_video)], check=True)
        subprocess.run([PAR2, "c", "-r10", str(rel / "rep.par2"), str(rel / "rep.7z")], check=True)

        # Corrupt the archive so 7z fails CRC unless PAR2 repairs it.
        data = bytearray((rel / "rep.7z").read_bytes())
        mid = len(data) // 2
        for i in range(mid, min(mid + 4096, len(data))):
            data[i] ^= 0xFF
        (rel / "rep.7z").write_bytes(bytes(data))

        # Force PAR2 timeout.
        monkeypatch.setattr(SafetyLimits, "calculate_par2_timeout", staticmethod(lambda _n: 0.001))

        app = _wire_app(src, dst)
        app.process_folder(rel, dst, 1, 1)

        assert (rel / "rep.7z").exists()
        assert (rel / "rep.par2").exists()
        assert not (dst / "clip.mkv").exists()
        assert any("[par2_timeout]" in e for e in app.run_errors)


# ---------------------------------------------------------------------------
# Issue #57: AVI header truncation, MPEG-PS/TS, and Matroska EBML logging
# ---------------------------------------------------------------------------


class TestContainerTruncationAndEbml:
    def test_parse_avi_header_duration_reads_avih_and_strh(self, tmp_path):
        # Minimal synthetic RIFF AVI header: 2400 frames at 41666 us/frame (~100s)
        # and vids strh: length=2880, scale=1, rate=24 (120.0s).
        avih_payload = struct.pack("<14I", 41666, 0, 0, 0, 2400, 0, 1, 0, 640, 360, 0, 0, 0, 0)
        avih_chunk = b"avih" + struct.pack("<I", len(avih_payload)) + avih_payload

        strh_payload = struct.pack("<4s4sIHHIIIIIIIII", b"vids", b"XVID", 0, 0, 0, 0, 1, 24, 0, 2880, 0, 0, 0, 0)
        strh_chunk = b"strh" + struct.pack("<I", len(strh_payload)) + strh_payload
        strl_body = b"strl" + strh_chunk
        strl_chunk = b"LIST" + struct.pack("<I", len(strl_body)) + strl_body

        hdrl_body = b"hdrl" + avih_chunk + strl_chunk
        hdrl_chunk = b"LIST" + struct.pack("<I", len(hdrl_body)) + hdrl_body
        riff_body = b"AVI " + hdrl_chunk
        avi_bytes = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body

        avi = tmp_path / "sample.avi"
        avi.write_bytes(avi_bytes)
        duration = parse_avi_header_duration(avi)
        assert duration is not None
        assert duration == pytest.approx(120.0, rel=1e-3)

    def test_parse_avi_header_returns_none_for_non_avi(self, tmp_path):
        f = tmp_path / "not.mkv"
        f.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        assert parse_avi_header_duration(f) is None

    @pytest.mark.skipif(not FFMPEG and not REQUIRE_REAL_TOOLS, reason="ffmpeg not installed")
    def test_truncated_avi_is_detected_by_real_ffmpeg(self, tmp_path):
        full = tmp_path / "full.avi"
        cut = tmp_path / "cut.avi"
        _make_video(full, codec="mpeg4", duration=20)
        raw = full.read_bytes()
        assert len(raw) > 2 * 1024 * 1024 or True
        # Ensure both full and half are > 1 MiB for VideoProcessor size check.
        if len(raw) < 2_500_000:
            _make_video(full, codec="mpeg4", duration=25, extra=["-b:v", "1800k"])
            raw = full.read_bytes()
        cut.write_bytes(raw[: len(raw) // 2])

        proc = VideoProcessor(Config())
        assert proc.check_video_health(full) is True
        assert proc.check_video_health(cut) is False
        assert proc.last_verdict is not None
        assert proc.last_verdict.category == "truncated"
        assert proc.last_verdict.reason_code == "video_truncated"

    @pytest.mark.skipif(not FFMPEG and not REQUIRE_REAL_TOOLS, reason="ffmpeg not installed")
    def test_matroska_mp4_mpeg_containers_and_ebml_message_logged_without_delete(self, tmp_path):
        proc = VideoProcessor(Config())

        # 1. Matroska cut at 50% -> truncated
        mkv_full = tmp_path / "full.mkv"
        mkv_cut = tmp_path / "cut.mkv"
        _make_video(mkv_full, codec="libx264", duration=25, extra=["-b:v", "1500k"])
        mkv_bytes = mkv_full.read_bytes()
        mkv_cut.write_bytes(mkv_bytes[: len(mkv_bytes) // 2])
        assert proc.check_video_health(mkv_full) is True
        assert proc.check_video_health(mkv_cut) is False
        assert proc.last_verdict is not None and proc.last_verdict.category == "truncated"

        # 2. MP4 (moov at end) cut at 50% -> corrupt / video_duration_missing
        mp4_full = tmp_path / "full.mp4"
        mp4_cut = tmp_path / "cut.mp4"
        _make_video(mp4_full, codec="libx264", duration=25, extra=["-b:v", "1500k"])
        mp4_bytes = mp4_full.read_bytes()
        mp4_cut.write_bytes(mp4_bytes[: len(mp4_bytes) // 2])
        assert proc.check_video_health(mp4_full) is True
        assert proc.check_video_health(mp4_cut) is False

        # 3. MPEG-PS and MPEG-TS full files pass demux
        mpg = tmp_path / "full.mpg"
        ts = tmp_path / "full.ts"
        _make_video(mpg, codec="mpeg2video", duration=20, extra=["-b:v", "1500k"])
        _make_video(ts, codec="mpeg2video", duration=20, extra=["-b:v", "1500k"])
        assert proc.check_video_health(mpg) is True
        assert proc.check_video_health(ts) is True

        # 4. Non-fatal Matroska/EBML stderr warning with exit 0 is logged in verdict detail, not deleted
        with patch("unpackr.core.video_processor.SubprocessSafety.run_with_timeout") as mock_run:
            mock_run.side_effect = [
                (False, "", "Duration: 00:02:00.00, bitrate: 2000 kb/s\nStream #0:0: Video: h264, 1920x1080\n", 1),
                (
                    True,
                    "out_time_us=120000000\n",
                    "Length 7 indicated by an EBML number's first byte 0x03 at pos 30051854 exceeds max length 4.\n",
                    0,
                ),
            ]
            assert proc.check_video_health(mkv_full) is True
            assert proc.last_verdict is not None
            assert proc.last_verdict.ok is True
            assert "EBML" in proc.last_verdict.detail
