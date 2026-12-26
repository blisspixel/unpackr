"""
Test suite for archive_processor module.

Tests cover:
- RAR file extraction (single, multi-part, 7z)
- PAR2 repair and verification
- Archive validation (path traversal detection)
- Timeout handling for large archives
- Safety limits and loop guards
- Cleanup operations
"""

import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from unpackr.core.archive_processor import ArchiveProcessor
from unpackr.core.config import Config
from unpackr.core.remover import Remover


class TestArchiveDetection:
    """Tests for archive file detection and filtering."""

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        processor = ArchiveProcessor(config)
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\7-Zip\7z.exe"])
        return processor

    def test_finds_rar_files(self, processor, temp_dir):
        """Test detection of RAR files in directory."""
        (temp_dir / "archive.rar").write_text("test")
        (temp_dir / "archive.part001.rar").write_text("test")
        (temp_dir / "not_archive.txt").write_text("test")

        # Processor should find RAR files
        # Note: This tests the glob logic indirectly through process_rar_files
        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
            ):
                result = processor.process_rar_files(temp_dir)
                assert result is True

    def test_skips_higher_rar_parts(self, processor, temp_dir):
        """Test that .part002+ RAR files are skipped (only part001 extracted)."""
        (temp_dir / "archive.part001.rar").write_text("test")
        (temp_dir / "archive.part002.rar").write_text("test")
        (temp_dir / "archive.part003.rar").write_text("test")

        # Only part001 should be processed
        with (
            patch.object(processor, "_validate_archive_paths", return_value=True),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
            ) as mock_run,
        ):
            processor.process_rar_files(temp_dir)
            # Should only call 7z once (for part001)
            assert mock_run.call_count == 1

    def test_finds_7z_files(self, processor, temp_dir):
        """Test detection of 7z archive files."""
        (temp_dir / "archive.7z").write_text("test")
        (temp_dir / "archive2.7z.001").write_text("test")

        with (
            patch.object(processor, "_validate_archive_paths", return_value=True),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
            ) as mock_run,
        ):
            processor.process_rar_files(temp_dir)
            # Should process both 7z files
            assert mock_run.call_count == 2

    def test_warns_incomplete_7z_archive(self, processor, temp_dir):
        """Test warning for incomplete 7z archives (e.g., .7z.100 without .7z.001)."""
        # Create only .7z.100 without .7z.001 (incomplete download)
        (temp_dir / "archive.7z.100").write_text("test")

        with patch("unpackr.core.archive_processor.logging.warning") as mock_warn:
            with patch.object(processor, "_validate_archive_paths", return_value=True):
                with patch(
                    "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
                ):
                    processor.process_rar_files(temp_dir)
                    # Should log warning about incomplete archive
                    assert any("Incomplete 7z archive" in str(call) for call in mock_warn.call_args_list)

    def test_no_archives_returns_true(self, processor, temp_dir):
        """Test that folders with no archives return success."""
        (temp_dir / "video.mp4").write_text("test")
        (temp_dir / "readme.txt").write_text("test")

        result = processor.process_rar_files(temp_dir)
        assert result is True


class TestExtractionProcess:
    """Tests for archive extraction process."""

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        processor = ArchiveProcessor(config)
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\7-Zip\7z.exe"])
        return processor

    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_extraction_fails_closed_when_no_safe_7z_command(self, mock_disk_space, processor, temp_dir):
        """Test extraction aborts if no safe 7-Zip command resolves."""
        (temp_dir / "archive.rar").write_bytes(b"fake rar data" * 1000)
        processor.system_check.get_tool_command = Mock(return_value=[])
        mock_disk_space.return_value = True

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout") as mock_run:
                result = processor.process_rar_files(temp_dir)

        assert result is False
        assert not mock_run.called

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_extraction_uses_temp_files_for_large_7z_output(
        self, mock_disk_space, mock_subprocess, processor, temp_dir
    ):
        """Extraction should avoid PIPE buffering for potentially huge 7z output."""
        (temp_dir / "archive.rar").write_bytes(b"fake rar data" * 1000)

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "extracted", "", 0)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch.object(processor, "_delete_volumes"):
                result = processor.process_rar_files(temp_dir)

        assert result is True
        assert mock_subprocess.call_args.kwargs["use_temp_files"] is True

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_successful_extraction(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test successful RAR extraction."""
        (temp_dir / "archive.rar").write_bytes(b"fake rar data" * 1000)

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "extracted", "", 0)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch.object(processor, "_delete_volumes"):
                result = processor.process_rar_files(temp_dir)

        assert result is True
        assert mock_subprocess.called

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_extraction_failure(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test handling of extraction failure."""
        (temp_dir / "corrupt.rar").write_text("corrupt data")

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (False, "", "extraction failed", 1)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch.object(processor, "_delete_volumes"):
                result = processor.process_rar_files(temp_dir)

        # Should return False when all extractions fail
        assert result is False

    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_insufficient_disk_space(self, mock_disk_space, processor, temp_dir):
        """Test skipping extraction when disk space insufficient."""
        (temp_dir / "large.rar").write_bytes(b"x" * (100 * 1024 * 1024))  # 100MB

        mock_disk_space.return_value = False  # Not enough space

        with (
            patch("unpackr.core.archive_processor.logging.error") as mock_error,
            patch.object(processor, "_validate_archive_paths", return_value=True),
        ):
            processor.process_rar_files(temp_dir)
            # Should log error about disk space (new multi-line format)
            assert mock_error.called
            error_message = str(mock_error.call_args_list).lower()
            assert "disk" in error_message and ("space" in error_message or "full" in error_message)

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_progress_callback(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test progress callback is called during extraction."""
        (temp_dir / "archive1.rar").write_text("test")
        (temp_dir / "archive2.rar").write_text("test")

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "", "", 0)
        callback = Mock()

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch.object(processor, "_delete_volumes"):
                processor.process_rar_files(temp_dir, progress_callback=callback)

        # Callback should be called for each archive
        assert callback.call_count == 2


class TestSecurityValidation:
    """Tests for security validation (path traversal detection)."""

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        processor = ArchiveProcessor(config)
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\7-Zip\7z.exe"])
        return processor

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_malicious_archive_skipped(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test that archives with path traversal are skipped."""
        (temp_dir / "malicious.rar").write_text("test")

        mock_disk_space.return_value = True

        # Simulate _validate_archive_paths detecting malicious content
        with patch.object(processor, "_validate_archive_paths", return_value=False):
            with patch("unpackr.core.archive_processor.logging.error") as mock_error:
                processor.process_rar_files(temp_dir)
                # Should log security error
                assert any("SECURITY" in str(call) for call in mock_error.call_args_list)

        # Subprocess should NOT be called for malicious archive
        assert not mock_subprocess.called


class TestPAR2Processing:
    """Tests for PAR2 repair and verification."""

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        return ArchiveProcessor(config)

    def test_par2_processing_fails_closed_when_no_safe_command(self, processor, temp_dir):
        (temp_dir / "repair.par2").write_text("test")
        processor.system_check.get_tool_command = Mock(return_value=[])

        assert processor.process_par2_files(temp_dir) is False

    def test_no_par2_files_returns_true(self, processor, temp_dir):
        """Test that folders with no PAR2 files return success."""
        result = processor.process_par2_files(temp_dir)
        assert result is True

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    def test_successful_par2_verify(self, mock_subprocess, processor, temp_dir):
        """Test successful PAR2 verification (no repair needed)."""
        (temp_dir / "file.par2").write_text("test")
        (temp_dir / "file.vol01.par2").write_text("test")
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\par2cmdline\par2.exe"])

        # Simulate successful verification (code 0, success message in output)
        mock_subprocess.return_value = (True, "All files are correct", "", 0)

        with patch.object(processor, "remove_par2_files"):
            result = processor.process_par2_files(temp_dir)

        assert result is True
        assert mock_subprocess.called

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    def test_successful_par2_repair(self, mock_subprocess, processor, temp_dir):
        """Test successful PAR2 repair."""
        (temp_dir / "file.par2").write_text("test")
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\par2cmdline\par2.exe"])

        # Simulate successful repair (repair complete message)
        mock_subprocess.return_value = (True, "Repair complete", "", 0)

        with patch.object(processor, "remove_par2_files"):
            result = processor.process_par2_files(temp_dir)

        assert result is True

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    def test_par2_repair_failure(self, mock_subprocess, processor, temp_dir):
        """Test PAR2 repair failure (corrupted beyond repair)."""
        (temp_dir / "corrupt.par2").write_text("test")

        # Simulate repair failure (failure keyword in output)
        mock_subprocess.return_value = (False, "", "Repair failed", 1)
        processor.system_check.get_tool_command = Mock(return_value=["par2"])

        result = processor.process_par2_files(temp_dir)

        # Reported as damaged; nothing removed (extraction's CRC check decides next)
        assert result is False
        assert processor.last_par2.status == "damaged"
        assert (temp_dir / "corrupt.par2").exists()


class TestTimeoutHandling:
    """Tests for timeout handling with large archives."""

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        return ArchiveProcessor(config)

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @patch("unpackr.core.archive_processor.logging.info")
    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    @patch("unpackr.core.archive_processor.SafetyLimits.calculate_rar_timeout")
    def test_dynamic_timeout_large_archive(
        self, mock_timeout_calc, mock_disk_space, mock_subprocess, mock_log, processor, temp_dir
    ):
        """Test that large archives get extended timeout."""
        # Create large archive
        large_archive = temp_dir / "large.rar"
        large_archive.write_bytes(b"x" * (100 * 1024 * 1024))  # 100MB actual file

        mock_disk_space.return_value = True
        mock_timeout_calc.return_value = 7200  # 2 hours for large file (> default timeout)
        mock_subprocess.return_value = (True, "", "", 0)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch.object(processor, "_delete_volumes"):
                processor.process_rar_files(temp_dir)

        # Should log about extended timeout
        assert any("extended timeout" in str(call).lower() for call in mock_log.call_args_list)


class TestSafetyLimits:
    """Tests for safety limits and loop guards."""

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor with safety limits."""
        config = Config()
        config.archive_extraction_loop_limit = 5  # Low limit for testing
        return ArchiveProcessor(config)

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_loop_safety_limit(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test loop safety guard triggers when limit exceeded."""
        # Create more archives than the limit
        for i in range(10):
            (temp_dir / f"archive{i}.rar").write_text("test")

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "", "", 0)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            with patch("unpackr.core.archive_processor.logging.error") as mock_error:
                with patch.object(processor, "_delete_volumes"):
                    processor.process_rar_files(temp_dir)

                # Should log loop safety error
                assert any("loop safety" in str(call).lower() for call in mock_error.call_args_list)


class TestCleanupOperations:
    """Tests for cleanup of archive and PAR2 files."""

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance that removes permanently, like delete_mode: permanent."""
        config = Config()
        processor = ArchiveProcessor(config)
        processor.remover = Remover(mode="permanent")
        return processor

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_archives_deleted_after_extraction(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test that archive files are deleted after extraction."""
        archive = temp_dir / "archive.rar"
        archive.write_text("test")

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "", "", 0)

        with patch.object(processor, "_validate_archive_paths", return_value=True):
            processor.process_rar_files(temp_dir)

        # The volumes of a set that extracted cleanly are removed.
        assert not archive.exists()
        assert [o.status for o in processor.last_outcomes] == ["extracted"]

    def test_locked_volume_is_retried_then_left_in_place(self, processor, temp_dir):
        """A volume that stays locked is retried three times and then left alone (no force unlink)."""
        archive = temp_dir / "locked.rar"
        archive.write_text("test")

        processor.remover = Mock(mode="permanent")
        processor.remover.remove.side_effect = PermissionError("locked")
        with patch("unpackr.core.archive_processor.time.sleep") as mock_sleep:
            processor._delete_path(archive, extraction_verified=True)

        assert processor.remover.remove.call_count == 3
        assert mock_sleep.call_count == 2
        assert archive.exists()

    def test_removal_skipped_when_safety_enforcer_blocks(self, processor, temp_dir):
        """Removal is skipped when invariant enforcement rejects the file."""
        archive = temp_dir / "safe.rar"
        archive.write_text("test")
        processor.enforcer = Mock()
        processor.enforcer.enforce_delete.side_effect = RuntimeError("blocked")

        processor._delete_path(archive, extraction_verified=True)

        assert archive.exists()

    def test_unverified_removal_is_refused(self, processor, temp_dir):
        """Nothing is removed unless the set's content was extracted and verified."""
        volume = temp_dir / "movie.7z.001"
        volume.write_text("test")

        processor._delete_path(volume, extraction_verified=False)

        assert volume.exists()

    def test_removal_without_a_remover_is_refused(self, temp_dir):
        """A processor with no Remover never falls back to a permanent unlink."""
        processor = ArchiveProcessor(Config())
        volume = temp_dir / "movie.r00"
        volume.write_text("test")

        processor._delete_path(volume, extraction_verified=True)

        assert volume.exists()

    def test_only_archive_files_can_be_removed(self, processor, temp_dir):
        video = temp_dir / "movie.mkv"
        video.write_text("test")

        processor._delete_path(video, extraction_verified=True)

        assert video.exists()


class TestArchivePathValidation:
    """Tests for _validate_archive_paths fail-closed behavior."""

    @pytest.fixture
    def processor(self):
        config = Config()
        return ArchiveProcessor(config)

    @pytest.fixture
    def temp_dir(self):
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    @staticmethod
    def _fake_listing(stdout: str, *, success: bool = True, code: int = 0):
        """Build a fake run_with_line_handler that streams ``stdout`` line-by-line."""

        def fake(*_args, **kwargs):
            handler = kwargs["line_handler"]
            for line in stdout.split("\n"):
                if handler(line) is False:
                    break
            return success, "", code

        return fake

    @staticmethod
    def _slt_listing(*entries: tuple[str, int, str]) -> str:
        lines = ["7-Zip test", "", "Path = archive.rar", "Type = rar", "----------"]
        for path, size, attr in entries:
            lines.extend(["", f"Path = {path}", f"Size = {size}", f"Attributes = {attr}"])
        return "\n".join(lines) + "\n"

    def test_validate_archive_paths_returns_false_when_listing_fails(self, processor, temp_dir):
        archive = temp_dir / "archive.rar"
        archive.write_text("test")

        fake = self._fake_listing("", success=False, code=2)
        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake):
            assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is False

    def test_validate_archive_paths_rejects_absolute_paths(self, processor, temp_dir):
        archive = temp_dir / "archive.rar"
        archive.write_text("test")
        for stdout in (
            self._slt_listing(("C:\\evil.txt", 1, "....A")),
            self._slt_listing(("/etc/passwd", 1, "....A")),
            self._slt_listing(("//server/share/evil.txt", 1, "....A")),
        ):
            with patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                side_effect=self._fake_listing(stdout),
            ):
                assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is False

    def test_validate_archive_paths_rejects_parent_traversal(self, processor, temp_dir):
        archive = temp_dir / "archive.rar"
        archive.write_text("test")
        for stdout in (
            self._slt_listing(("..\\evil.txt", 1, "....A")),
            self._slt_listing(("../evil.txt", 1, "....A")),
            self._slt_listing(("nested/../../evil.txt", 1, "....A")),
        ):
            with patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                side_effect=self._fake_listing(stdout),
            ):
                assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is False

    def test_validate_archive_paths_accepts_safe_relative_paths(self, processor, temp_dir):
        archive = temp_dir / "archive.rar"
        archive.write_text("test")
        for stdout in (
            self._slt_listing(("subdir\\video.mkv", 1, "....A")),
            self._slt_listing(("subdir/video.mkv", 1, "....A")),
        ):
            with patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                side_effect=self._fake_listing(stdout),
            ):
                assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is True

    def test_validate_archive_paths_returns_false_on_validation_exception(self, processor, temp_dir):
        archive = temp_dir / "archive.rar"
        archive.write_text("test")
        stdout = self._slt_listing(("safe.txt", 1, "....A"))

        with (
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
                side_effect=self._fake_listing(stdout),
            ),
            patch.object(Path, "resolve", side_effect=RuntimeError("boom")),
        ):
            assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is False

    def test_validate_archive_paths_streams_full_listing_no_truncation_bypass(self, processor, temp_dir):
        """
        Regression: a previous version read a 64 KiB head/tail sample from the
        7z listing temp file. An attacker could craft an archive whose listing
        exceeds the cap and place an unsafe entry in the truncated middle, then
        validation would pass while extraction still saw the entry. The fix
        streams the full listing line-by-line, so unsafe entries are rejected
        regardless of where they appear.
        """
        archive = temp_dir / "archive.rar"
        archive.write_text("test")

        head = [(f"safe_file_{i}.txt", 1, "....A") for i in range(4000)]
        tail = [(f"safe_file_{i}.txt", 1, "....A") for i in range(4000, 8000)]
        full_listing = self._slt_listing(*head, ("../outside_pwned.txt", 1, "....A"), *tail)

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            side_effect=self._fake_listing(full_listing),
        ):
            assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is False

    def test_validate_archive_paths_accepts_large_safe_listing(self, processor, temp_dir):
        """Control case: a multi-megabyte listing of only safe entries is accepted."""
        archive = temp_dir / "archive.rar"
        archive.write_text("test")

        entries = [(f"sub/file_{i}.txt", 1, "....A") for i in range(20000)]
        full_listing = self._slt_listing(*entries)

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler",
            side_effect=self._fake_listing(full_listing),
        ):
            assert processor._validate_archive_paths(archive, temp_dir, ["7z"]) is True


class TestPar2ErrorHandling:
    """Tests for less common PAR2 completion and failure branches."""

    @pytest.fixture
    def processor(self):
        config = Config()
        processor = ArchiveProcessor(config)
        processor.system_check.get_tool_command = Mock(return_value=[r"C:\Program Files\par2cmdline\par2.exe"])
        return processor

    @pytest.fixture
    def temp_dir(self):
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    def test_par2_success_with_unclear_output_still_returns_true(self, processor, temp_dir):
        (temp_dir / "file.par2").write_text("test")

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "done", "", 0)
        ):
            assert processor.process_par2_files(temp_dir) is True

        assert processor.last_par2.status == "verified"
        # PAR2 files stay until the content is out; remove_par2_files() does that later.
        assert (temp_dir / "file.par2").exists()

    def test_par2_is_given_every_file_so_renamed_volumes_match(self, processor, temp_dir):
        (temp_dir / "file.par2").write_text("test")

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
        ) as mock_run:
            processor.process_par2_files(temp_dir)

        assert mock_run.call_count == 1
        assert mock_run.call_args.args[0][-4:] == ["v", "--", "file.par2", "*"]
        assert mock_run.call_args.kwargs["cwd"] == temp_dir

    @pytest.mark.parametrize("elapsed", [2.0, 10.0, 11.0])
    def test_par2_repair_needs_time_left_after_verification(self, processor, temp_dir, elapsed):
        (temp_dir / "file.par2").write_text("test")
        prefix = "unpackr.core.archive_processor"
        with (
            patch(f"{prefix}.SafetyLimits.calculate_par2_timeout", return_value=10),
            patch(f"{prefix}.time") as clock,
            patch(
                f"{prefix}.SubprocessSafety.run_with_timeout",
                side_effect=[(False, "Repair is possible.", "", 1), (True, "Repair complete.", "", 0)],
            ) as run,
        ):
            clock.monotonic.side_effect = [0, elapsed, elapsed + 1]
            assert processor.process_par2_files(temp_dir) is (elapsed < 10)
        verify = run.call_args_list[0]
        assert verify.args[0][-4:] == ["v", "--", "file.par2", "*"]
        assert verify.kwargs["timeout"] == 10
        if elapsed < 10:
            assert run.call_count == 2
            assert run.call_args.args[0][-4:] == ["r", "--", "file.par2", "*"]
            assert run.call_args.kwargs["timeout"] == 8
            assert processor.last_par2.status == "repaired"
        else:
            assert run.call_count == 1
            assert processor.last_par2.reason_code == "par2_timeout"

    @pytest.mark.parametrize("code", [1, 2, 3, 4, 5, 6, 7, 8, 9])
    def test_no_par2_exit_code_removes_anything(self, processor, temp_dir, code):
        files = [temp_dir / n for n in ("set.par2", "set.vol00+01.par2", "set.7z.001", "set.7z.002", "set.r00")]
        for f in files:
            f.write_text("test")
        processor.remover = Mock(mode="permanent")

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout",
            return_value=(False, "", "Repair is not possible." if code == 2 else "", code),
        ):
            assert processor.process_par2_files(temp_dir) is False

        assert all(f.exists() for f in files)
        assert not processor.remover.remove.called
        expected = "damaged" if code in (1, 2, 5) else ("cancelled" if code == 9 else "error")
        assert processor.last_par2.status == expected

    def test_each_par2_set_is_checked(self, processor, temp_dir):
        for name in ("a.par2", "a.vol00+01.par2", "b.par2", "b.vol00+01.par2", "c.vol03+04.par2"):
            (temp_dir / name).write_text("test")

        with patch(
            "unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", return_value=(True, "", "", 0)
        ) as mock_run:
            assert processor.process_par2_files(temp_dir) is True

        heads = sorted(call.args[0][-2] for call in mock_run.call_args_list)
        assert heads == ["a.par2", "b.par2", "c.vol03+04.par2"]

    def test_par2_unavailable_is_reported_not_fatal(self, processor, temp_dir):
        (temp_dir / "file.par2").write_text("test")
        processor.system_check.get_tool_command = Mock(return_value=[])

        assert processor.process_par2_files(temp_dir) is False
        assert processor.last_par2.status == "unavailable"
        assert (temp_dir / "file.par2").exists()


class TestEdgeCases:
    """Tests for edge cases and error handling."""

    @pytest.fixture
    def processor(self):
        """Create ArchiveProcessor instance."""
        config = Config()
        return ArchiveProcessor(config)

    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for test files."""
        temp = tempfile.mkdtemp()
        yield Path(temp)
        shutil.rmtree(temp, ignore_errors=True)

    def test_empty_directory(self, processor, temp_dir):
        """Test processing empty directory."""
        result = processor.process_rar_files(temp_dir)
        assert result is True

    @patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout")
    @patch("unpackr.core.archive_processor.StateValidator.check_disk_space")
    def test_archive_stat_failure(self, mock_disk_space, mock_subprocess, processor, temp_dir):
        """Test graceful handling when file stat fails."""
        archive = temp_dir / "archive.rar"
        archive.write_text("test")

        mock_disk_space.return_value = True
        mock_subprocess.return_value = (True, "", "", 0)

        # Mock stat to raise exception
        with patch.object(Path, "stat", side_effect=OSError("Stat failed")):
            with patch.object(processor, "_validate_archive_paths", return_value=True):
                with patch.object(processor, "_delete_volumes"):
                    # Should handle gracefully, not crash
                    result = processor.process_rar_files(temp_dir)
                    assert result is not None

    def test_process_with_none_config(self):
        """Test processor works with None config (uses defaults)."""
        processor = ArchiveProcessor(config=None)
        assert processor.config is not None


class TestArchiveSecurityRegressions:
    """Regressions for archive comment separator bypass, zip bombs, and staging cleanup."""

    def test_archive_comment_dashes_before_header_do_not_bypass_member_validation(self, tmp_path):
        processor = ArchiveProcessor(Config())
        archive = tmp_path / "comment_bypass.rar"
        archive.write_bytes(b"rar")
        listing = "Comment =\n-----\n-----\n----------\n\nPath = ../outside.exe\nSize = 100\nAttributes = ....A\n"

        def fake(*_args, **kwargs):
            for line in listing.splitlines():
                if kwargs["line_handler"](line) is False:
                    return False, "", -2
            return True, "", 0

        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake):
            assert processor._validate_archive_paths(archive, tmp_path, ["7z"]) is False

    def test_lowercase_l_attribute_rejected_as_symlink(self, tmp_path):
        processor = ArchiveProcessor(Config())
        archive = tmp_path / "sym.zip"
        archive.write_bytes(b"zip")
        listing = "----------\n\nPath = payload\nSize = 100\nAttributes =  lrwxrwxrwx\n"

        def fake(*_args, **kwargs):
            for line in listing.splitlines():
                if kwargs["line_handler"](line) is False:
                    return False, "", -2
            return True, "", 0

        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake):
            assert processor._validate_archive_paths(archive, tmp_path, ["7z"]) is False

    def test_zip_bomb_entry_and_ratio_limits_block_archive(self, tmp_path):
        cfg = Config()
        cfg.set("max_archive_entries", 3)
        processor = ArchiveProcessor(cfg)
        archive = tmp_path / "many.zip"
        archive.write_bytes(b"z" * 1024)
        listing = "----------\n" + "\n".join(f"\nPath = f{i}.txt\nSize = 10\nAttributes = ....A" for i in range(4))

        def fake(*_args, **kwargs):
            for line in listing.splitlines():
                if kwargs["line_handler"](line) is False:
                    return False, "", -2
            return True, "", 0

        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake):
            assert processor._validate_archive_paths(archive, tmp_path, ["7z"]) is False
            assert processor._last_path_check == "archive_bomb_limit"

        cfg2 = Config()
        cfg2.set("max_decompression_ratio", 50)
        proc2 = ArchiveProcessor(cfg2)
        small_arc = tmp_path / "bomb.rar"
        small_arc.write_bytes(b"x" * 1024)
        big_listing = f"----------\n\nPath = huge.mkv\nSize = {2 * 1024**3}\nAttributes = ....A\n"

        def fake_big(*_args, **kwargs):
            for line in big_listing.splitlines():
                if kwargs["line_handler"](line) is False:
                    return False, "", -2
            return True, "", 0

        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake_big):
            assert proc2._validate_archive_paths(small_arc, tmp_path, ["7z"]) is False
            assert proc2._last_path_check == "archive_bomb_limit"

        # Multi-volume set with total compressed size keeps ratio under limit
        with patch("unpackr.core.archive_processor.SubprocessSafety.run_with_line_handler", side_effect=fake_big):
            assert (
                proc2._validate_archive_paths(small_arc, tmp_path, ["7z"], compressed_bytes=100 * 1024 * 1024) is True
            )

    def test_cleanup_stage_dir_removes_readonly_and_symlinks_without_following(self, tmp_path):
        import os
        from unpackr.core.archive_processor import _cleanup_stage_dir

        outside = tmp_path / "outside"
        outside.mkdir()
        keep_file = outside / "precious.mkv"
        keep_file.write_text("keep")

        stage = tmp_path / ".unpackr-x-test"
        stage.mkdir()
        ro_file = stage / "readonly.bin"
        ro_file.write_text("ro")
        os.chmod(ro_file, 0o444)

        try:
            (stage / "dir_link").symlink_to(outside, target_is_directory=True)
        except OSError, NotImplementedError:
            pass

        _cleanup_stage_dir(stage)
        assert not stage.exists()
        assert keep_file.read_text() == "keep"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
