"""Fault matrix and invariant I11 tests for positive damage evidence (#69)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import unpackr.cli as unpackr_cli
from unpackr.core.archive_processor import (
    ArchiveOutcome,
    ArchiveProcessor,
    Par2Outcome,
    classify_extract_evidence,
    classify_par2_evidence,
)
from unpackr.core.config import Config
from unpackr.core.remover import Remover
from unpackr.core.safety_invariants import (
    FileOperation,
    InvariantEnforcer,
    OperationType,
    SafetyInvariants,
    SafetyViolationError,
)
from unpackr.core.tool_evidence import DAMAGE_REASON_CODES, ToolEvidence
from unpackr.core.video_processor import VideoProcessor, VideoVerdict


class TestPositiveEvidenceClassifiers:
    """Every row of the #69 fault matrix holds on machine failure / cancel and removes only on positive proof."""

    def test_7z_listing_eacces_holds_as_archive_unreadable(self, tmp_path: Path) -> None:
        proc = ArchiveProcessor(Config())
        proc.system_check.get_tool_command = Mock(return_value=["7z"])
        proc.remover = Remover(mode="permanent")
        arc = tmp_path / "set.7z.001"
        arc.write_bytes(b"data")
        stderr = "System ERROR:\nerrno=13 : Permission denied\nERROR: set.7z.001 : Cannot open the file as archive"
        with (
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                return_value=(False, stderr, 2),
            ),
            patch("unpackr.core.archive_processor.StateValidator.check_disk_space", return_value=True),
        ):
            proc.process_rar_files(tmp_path)
        [out] = proc.last_outcomes
        assert (out.status, out.reason_code) == ("held", "archive_unreadable")
        assert out.evidence is not None and not out.evidence.is_positive_damage
        assert arc.exists()

    def test_7z_listing_timeout_exception_and_cancel_hold(self, tmp_path: Path) -> None:
        proc = ArchiveProcessor(Config())
        proc.system_check.get_tool_command = Mock(return_value=["7z"])
        proc.remover = Remover(mode="permanent")
        arc = tmp_path / "pack.7z"
        arc.write_bytes(b"data")

        # 1. Listing timeout
        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            return_value=(False, "Process killed after timeout", -1),
        ):
            proc.process_rar_files(tmp_path)
        assert proc.last_outcomes[-1].reason_code == "archive_list_timeout"

        # 2. Listing Ctrl+C (exit 255 / Break signaled)
        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            return_value=(False, "Break signaled", 255),
        ):
            proc.process_rar_files(tmp_path)
        assert proc.last_outcomes[-1].reason_code == "archive_cancelled"

        # 3. Listing Python exception
        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            side_effect=OSError("boom"),
        ):
            proc.process_rar_files(tmp_path)
        assert proc.last_outcomes[-1].reason_code == "archive_list_error"
        assert arc.exists()

    def test_7z_extract_eacces_with_cannot_open_as_archive_holds_as_unreadable(self) -> None:
        stderr = (
            "System ERROR:\nerrno=13 : Permission denied\nERROR: /dl/Movie.7z.002 : Can not open the file as archive\n"
        )
        status, reason, _detail, ev = classify_extract_evidence("", stderr, 2, 300)
        assert (status, reason) == ("held", "archive_unreadable")
        assert ev.classification == "machine_failure"
        assert not ev.is_positive_damage

    def test_7z_extract_positive_crc_carries_positive_damage_evidence(self) -> None:
        status, reason, _detail, ev = classify_extract_evidence("", "ERROR: CRC Failed : b.bin\n", 2, 300)
        assert (status, reason) == ("failed", "archive_corrupt")
        assert ev.is_positive_damage
        assert "crc failed" in ev.matched_line

    def test_par2_unreadable_and_insufficient_filename_and_exit_4(self) -> None:
        # Unreadable PAR2 data file (EACCES, exit 2)
        st1, rc1, _d1, ev1 = classify_par2_evidence("", 'Could not open "data.7z.001": Permission denied.', 2, False)
        assert (st1, rc1) == ("error", "par2_tool_error")
        assert ev1.classification == "machine_failure"

        # Exit 4 (insufficient critical data in index) -> not_judged
        st2, rc2, _d2, ev2 = classify_par2_evidence("", "Main packet not found.", 4, False)
        assert (st2, rc2) == ("error", "par2_tool_error")
        assert ev2.classification == "not_judged"

        # Intact set whose filename contains "insufficient" -> verified!
        stdout_name = (
            'Loading "Insufficient.Evidence.2025.par2".\n'
            'Opening: "Insufficient.Evidence.2025.mkv"\n'
            'Target: "Insufficient.Evidence.2025.mkv" - found.\n'
            "All files are correct, repair is not required.\n"
        )
        st3, rc3, _d3, ev3 = classify_par2_evidence(stdout_name, "", 0, True)
        assert (st3, rc3) == ("verified", "par2_verified")
        assert not ev3.is_positive_damage

        # Windows TerminateProcess(1) under cancel must be cancelled, never par2_damaged!
        st4, rc4, _d4, ev4 = classify_par2_evidence("", "", 1, False, end_reason="cancel")
        assert (st4, rc4) == ("cancelled", "par2_cancelled")
        assert ev4.classification == "cancelled"

        # Genuine repair impossible -> positive_damage
        st5, rc5, _d5, ev5 = classify_par2_evidence("", "Repair is not possible.", 2, False)
        assert (st5, rc5) == ("damaged", "par2_damaged")
        assert ev5.is_positive_damage

    @pytest.mark.parametrize("code", [243, 251, 244, 4294967283])
    def test_ffmpeg_metadata_os_error_codes_and_eacces_hold(self, tmp_path: Path, code: int) -> None:
        video = tmp_path / "clip.mkv"
        video.write_bytes(b"x" * (2 * 1024 * 1024))
        vp = VideoProcessor(Config())
        with patch(
            "unpackr.core.video_processor.SubprocessSafety.run_with_timeout",
            return_value=(False, "", "clip.mkv: Permission denied", code),
        ):
            assert vp.check_video_health(video) is False
        assert vp.last_verdict is not None
        assert vp.last_verdict.category == "held"
        assert vp.last_verdict.reason_code == "video_unreadable"

    def test_ffmpeg_demux_ctrl_c_and_exception_hold(self, tmp_path: Path) -> None:
        video = tmp_path / "clip.mkv"
        video.write_bytes(b"x" * (2 * 1024 * 1024))
        meta = "Duration: 00:05:00.00, bitrate: 2500 kb/s\nStream #0:0: Video: h264, 1920x1080\n"
        vp = VideoProcessor(Config())

        # Ctrl+C (exit 255) during demux
        with patch(
            "unpackr.core.video_processor.SubprocessSafety.run_with_timeout",
            side_effect=[(False, "", meta, 1), (False, "", "", 255)],
        ):
            assert vp.check_video_health(video) is False
        assert vp.last_verdict is not None
        assert (vp.last_verdict.category, vp.last_verdict.reason_code) == ("held", "video_cancelled")

        # Unexpected exception during health check
        with patch(
            "unpackr.core.video_processor.SubprocessSafety.run_with_timeout",
            side_effect=RuntimeError("subprocess explosion"),
        ):
            assert vp.check_video_health(video) is False
        assert vp.last_verdict is not None
        assert (vp.last_verdict.category, vp.last_verdict.reason_code) == ("held", "video_check_error")


class TestInvariantI11Enforcement:
    def test_invariant_i11_blocks_damage_delete_without_positive_evidence(self, tmp_path: Path) -> None:
        inv = SafetyInvariants(tmp_path)
        op = FileOperation(OperationType.DELETE, tmp_path / "clip.mkv")
        for reason in sorted(DAMAGE_REASON_CODES):
            assert inv.require_positive_damage_evidence(op, reason_code=reason, evidence=None) is False
            machine = ToolEvidence("ffmpeg", 243, "exit", "machine_failure", "Permission denied")
            assert inv.require_positive_damage_evidence(op, reason_code=reason, evidence=machine) is False
            positive = ToolEvidence("ffmpeg", 1, "exit", "positive_damage", "Invalid data found")
            assert inv.require_positive_damage_evidence(op, reason_code=reason, evidence=positive) is True

        enforcer = InvariantEnforcer(tmp_path)
        with pytest.raises(SafetyViolationError, match="I11"):
            enforcer.enforce_delete(tmp_path / "clip.mkv", reason_code="video_corrupt")

    def test_cli_downgrades_damage_outcome_without_positive_evidence_to_hold(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        rel = src / "Release.One"
        rel.mkdir(parents=True)
        dst.mkdir()
        vol = rel / "pack.7z"
        vol.write_bytes(b"data")

        app = unpackr_cli.UnpackrApp(Config())
        app.remover = Remover("quarantine", source_root=src, run_id="i11-test")
        app.file_handler.remover = app.remover
        app.archive_processor.remover = app.remover
        # ArchiveOutcome with NO ToolEvidence -> I11 must hold instead of quarantining!
        fake_outcome = ArchiveOutcome("pack.7z", "failed", "archive_corrupt", "synthetic", [vol], evidence=None)
        app._apply_archive_outcomes(rel, [fake_outcome])
        assert vol.exists()
        assert app.damaged == []
        assert any("[evidence_missing]" in err for err in app.run_errors)
        assert app.file_handler.held_reason(vol) == "evidence_missing"

    def test_cli_holds_when_cancelled_before_removal(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        rel = src / "Release.Two"
        rel.mkdir(parents=True)
        vol = rel / "pack.7z"
        vol.write_bytes(b"data")

        app = unpackr_cli.UnpackrApp(Config())
        app.remover = Remover("quarantine", source_root=src, run_id="cancel-test")
        app.file_handler.remover = app.remover
        app.cancellation_requested = True
        ev = ToolEvidence("7z", 2, "exit", "positive_damage", "crc failed")
        app._apply_archive_outcomes(
            rel, [ArchiveOutcome("pack.7z", "failed", "archive_corrupt", "crc", [vol], evidence=ev)]
        )
        assert vol.exists()
        assert app.damaged == []
        assert any("[archive_cancelled]" in err for err in app.run_errors)


def _write_shim(shim_dir: Path, name: str, script_body: str) -> None:
    """Create an executable shim script on Windows (.cmd + .py) or POSIX."""
    py_path = shim_dir / f"_{name}_shim.py"
    py_path.write_text(script_body, encoding="utf-8")
    if os.name == "nt":
        cmd_path = shim_dir / f"{name}.cmd"
        cmd_path.write_text(f'@"{sys.executable}" "{py_path}" %*\r\n', encoding="utf-8")
    else:
        sh_path = shim_dir / name
        sh_path.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_path}" "$@"\n', encoding="utf-8")
        sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR)


def test_end_to_end_path_shims_hold_machine_failures_and_surface_positive_evidence(tmp_path: Path) -> None:
    """End-to-end PATH-shim fault check: machine failure exits 3 with zero damaged removals; CRC removes with evidence."""
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()

    # Shim 7z/7zz returning EACCES (System ERROR: errno=13) for unreadable.7z and CRC Failed for corrupt.7z.
    sevenz_body = """import sys
if len(sys.argv) <= 1:
    sys.stdout.write("7-Zip 26.06 (x64)\\n")
    sys.exit(0)
subcmd = sys.argv[1]
args = " ".join(sys.argv[1:])
if subcmd == "l":
    if "unreadable.7z" in args:
        sys.stderr.write("System ERROR:\\nerrno=13 : Permission denied\\nERROR: unreadable.7z : Cannot open the file as archive\\n")
        sys.exit(2)
    sys.stdout.write("   Date      Time    Attr         Size   Compressed  Name\\n")
    sys.stdout.write("------------------- ----- ------------ ------------  ------------------------\\n")
    sys.stdout.write("2026-01-01 00:00:00 ....A      2097152      1000000  movie.mkv\\n")
    sys.stdout.write("------------------- ----- ------------ ------------  ------------------------\\n")
    sys.exit(0)
if subcmd == "x":
    sys.stderr.write("ERROR: CRC Failed : movie.mkv\\n")
    sys.exit(2)
sys.exit(0)
"""
    _write_shim(shim_dir, "7z", sevenz_body)
    _write_shim(shim_dir, "7zz", sevenz_body)
    _write_shim(
        shim_dir,
        "ffmpeg",
        """import sys
if "-version" in sys.argv:
    sys.stdout.write("ffmpeg version 9.1\\n")
    sys.exit(0)
args = " ".join(sys.argv[1:])
if "eacces.mkv" in args:
    sys.stderr.write("eacces.mkv: Permission denied\\n")
    sys.exit(243)
sys.stderr.write("ffmpeg version 9.1\\n")
sys.exit(1)
""",
    )
    _write_shim(
        shim_dir,
        "par2",
        'import sys\nsys.stdout.write("par2cmdline version 2.0.0\\nAll files are correct\\n")\nsys.exit(0)\n',
    )

    env = os.environ.copy()
    env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"

    # Case 1: EACCES listing + EACCES loose video -> held (exit 3), zero damaged items
    src1 = tmp_path / "src1"
    dst1 = tmp_path / "dst1"
    (src1 / "Rel.EACCES").mkdir(parents=True)
    (src1 / "Vid.EACCES").mkdir(parents=True)
    dst1.mkdir()
    (src1 / "Rel.EACCES" / "unreadable.7z").write_bytes(b"7z")
    (src1 / "Vid.EACCES" / "eacces.mkv").write_bytes(b"v" * (2 * 1024 * 1024))
    res1 = subprocess.run(
        [sys.executable, "-m", "unpackr", "--source", str(src1), "--destination", str(dst1), "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res1.returncode == 3, res1.stderr
    data1 = json.loads(res1.stdout)
    assert data1["damaged"] == []
    assert any(it["action"] == "kept" and it["reason_code"] == "archive_unreadable" for it in data1["items"])
    assert any(it["action"] == "kept" and it["reason_code"] == "video_unreadable" for it in data1["items"])
    assert (src1 / "Rel.EACCES" / "unreadable.7z").exists()
    assert (src1 / "Vid.EACCES" / "eacces.mkv").exists()

    # Case 2: Positive CRC Failed -> removed (quarantined), listed in damaged, item carries evidence
    src2 = tmp_path / "src2"
    dst2 = tmp_path / "dst2"
    (src2 / "Rel.CRC").mkdir(parents=True)
    dst2.mkdir()
    (src2 / "Rel.CRC" / "corrupt.7z").write_bytes(b"7z")
    res2 = subprocess.run(
        [sys.executable, "-m", "unpackr", "--source", str(src2), "--destination", str(dst2), "--json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    data2 = json.loads(res2.stdout)
    assert len(data2["damaged"]) == 1, f"unexpected data2: {data2!r}\nstderr={res2.stderr!r}"
    corrupt_items = [it for it in data2["items"] if it["reason_code"] == "archive_corrupt"]
    assert len(corrupt_items) == 1
    assert corrupt_items[0]["action"] == "deleted"
    assert "7z:" in corrupt_items[0].get("evidence", "")
