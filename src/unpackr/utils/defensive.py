"""
Defensive programming utilities for Unpackr.
Input validation, state verification, and error recovery.
"""

import errno
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from functools import wraps
from pathlib import Path
from typing import Any, cast

from unpackr.utils.filesystem_policy import fsync_dir, is_linklike


class ValidationError(Exception):
    """Raised when validation fails."""

    pass


class InputValidator:
    """Validates all inputs defensively."""

    @staticmethod
    def validate_path(
        path: object,
        must_exist: bool = False,
        must_be_dir: bool = False,
        must_be_file: bool = False,
        allow_none: bool = False,
        base_dir: Path | None = None,
    ) -> Path | None:
        """
        Validate and sanitize path input with security checks.

        Args:
            path: Path to validate
            must_exist: Path must exist
            must_be_dir: Path must be a directory
            must_be_file: Path must be a file
            allow_none: Allow None values
            base_dir: Optional base directory to enforce path is within bounds

        Returns:
            Validated Path object or None

        Raises:
            ValidationError: If validation fails
        """
        # Handle None
        if path is None:
            if allow_none:
                return None
            raise ValidationError("Path cannot be None")

        # Convert to Path object
        try:
            if isinstance(path, str):
                # Remove null bytes (security)
                path = path.replace("\x00", "")
                path_obj = Path(path)
            elif isinstance(path, Path):
                path_obj = path
            else:
                raise ValidationError(f"Invalid path type: {type(path)}")
        except Exception as e:
            raise ValidationError(f"Invalid path format: {e}") from e

        # Check if path is absolute (recommended)
        if not path_obj.is_absolute():
            logging.warning(f"Relative path detected: {path_obj} - converting to absolute")
            try:
                path_obj = path_obj.resolve()
            except Exception as e:
                raise ValidationError(f"Cannot resolve path: {e}") from e

        # Existence checks
        if must_exist and not path_obj.exists():
            raise ValidationError(f"Path does not exist: {path_obj}")

        if must_be_dir and path_obj.exists() and not path_obj.is_dir():
            raise ValidationError(f"Path is not a directory: {path_obj}")

        if must_be_file and path_obj.exists() and not path_obj.is_file():
            raise ValidationError(f"Path is not a file: {path_obj}")

        # Security: Path traversal protection
        try:
            resolved_path = path_obj.resolve()

            # Warn if the supplied path (or its final component) is a linklike entry.
            if is_linklike(path_obj):
                logging.warning(f"Symlink detected in path: {path_obj}")

            # If base_dir specified, ensure path is within it
            if base_dir is not None:
                base_resolved = base_dir.resolve()
                if not resolved_path.is_relative_to(base_resolved):
                    raise ValidationError(f"Path {resolved_path} escapes base directory {base_resolved}")

            return resolved_path
        except ValidationError:
            raise
        except Exception as e:
            if base_dir is not None:
                raise ValidationError(f"Cannot verify path containment for {path_obj}: {e}") from e
            logging.warning(f"Path security check warning: {e}")
            return path_obj

    @staticmethod
    def validate_string(
        value: Any, min_length: int = 0, max_length: int = 10000, allow_empty: bool = True, allow_none: bool = False
    ) -> str | None:
        """
        Validate string input.

        Args:
            value: Value to validate
            min_length: Minimum string length
            max_length: Maximum string length
            allow_empty: Allow empty strings
            allow_none: Allow None values

        Returns:
            Validated string or None

        Raises:
            ValidationError: If validation fails
        """
        if value is None:
            if allow_none:
                return None
            raise ValidationError("String cannot be None")

        if not isinstance(value, str):
            raise ValidationError(f"Expected string, got {type(value)}")

        # Remove null bytes
        validated_value = value.replace("\x00", "")

        if not allow_empty and len(validated_value) == 0:
            raise ValidationError("String cannot be empty")

        if len(validated_value) < min_length:
            raise ValidationError(f"String too short: {len(validated_value)} < {min_length}")

        if len(validated_value) > max_length:
            raise ValidationError(f"String too long: {len(validated_value)} > {max_length}")

        return validated_value

    @staticmethod
    def validate_int(
        value: Any, min_val: int | None = None, max_val: int | None = None, allow_none: bool = False
    ) -> int | None:
        """
        Validate integer input.

        Args:
            value: Value to validate
            min_val: Minimum value
            max_val: Maximum value
            allow_none: Allow None values

        Returns:
            Validated integer or None

        Raises:
            ValidationError: If validation fails
        """
        if value is None:
            if allow_none:
                return None
            raise ValidationError("Integer cannot be None")

        if not isinstance(value, int) or isinstance(value, bool):
            try:
                value = int(value)
            except ValueError, TypeError:
                raise ValidationError(f"Cannot convert to integer: {value}") from None

        validated_value = int(value)

        if min_val is not None and validated_value < min_val:
            raise ValidationError(f"Value too small: {validated_value} < {min_val}")

        if max_val is not None and validated_value > max_val:
            raise ValidationError(f"Value too large: {validated_value} > {max_val}")

        return validated_value

    @staticmethod
    def validate_list(
        value: object,
        min_length: int = 0,
        max_length: int | None = None,
        allow_none: bool = False,
        allow_empty: bool = True,
    ) -> list[object] | None:
        """
        Validate list input.

        Args:
            value: Value to validate
            min_length: Minimum list length
            max_length: Maximum list length
            allow_none: Allow None values
            allow_empty: Allow empty lists

        Returns:
            Validated list or None

        Raises:
            ValidationError: If validation fails
        """
        if value is None:
            if allow_none:
                return None
            raise ValidationError("List cannot be None")

        if not isinstance(value, list):
            raise ValidationError(f"Expected list, got {type(value)}")
        items = cast(list[object], value)

        if not allow_empty and len(items) == 0:
            raise ValidationError("List cannot be empty")

        if len(items) < min_length:
            raise ValidationError(f"List too short: {len(items)} < {min_length}")

        if max_length is not None and len(items) > max_length:
            raise ValidationError(f"List too long: {len(items)} > {max_length}")

        return items


class StateValidator:
    """Validates object and system state."""

    @staticmethod
    def check_file_accessible(file_path: Path) -> bool:
        """
        Check if file is accessible for reading.

        Args:
            file_path: Path to file

        Returns:
            True if accessible, False otherwise
        """
        try:
            if not file_path.exists():
                return False

            if not file_path.is_file():
                return False

            # Try to open for reading
            with open(file_path, "rb") as f:
                f.read(1)

            return True
        except PermissionError, OSError:
            return False

    @staticmethod
    def check_dir_writable(dir_path: Path) -> bool:
        """
        Check if directory is writable.

        Args:
            dir_path: Path to directory

        Returns:
            True if writable, False otherwise
        """
        try:
            if not dir_path.exists():
                return False

            if not dir_path.is_dir():
                return False

            with tempfile.NamedTemporaryFile(prefix=".unpackr-write-test-", dir=dir_path):
                pass

            return True
        except PermissionError, OSError:
            return False

    @staticmethod
    def check_disk_space(path: Path, required_mb: int = 100) -> bool:
        """
        Check if sufficient disk space is available.

        Args:
            path: Path to check
            required_mb: Required space in MB

        Returns:
            True if sufficient space, False otherwise
        """
        try:
            import shutil

            stat = shutil.disk_usage(path)
            free_mb = stat.free / (1024 * 1024)

            if free_mb < required_mb:
                logging.warning(f"Low disk space: {free_mb:.1f}MB free, {required_mb}MB required")
                return False

            return True
        except Exception as e:
            logging.error(f"Cannot check disk space: {e}")
            return False

    @staticmethod
    def validate_config_dict(config: object, required_keys: list[str]) -> bool:
        """
        Validate configuration dictionary.

        Args:
            config: Config dictionary
            required_keys: List of required keys

        Returns:
            True if valid, False otherwise
        """
        if not isinstance(config, dict):
            logging.error(f"Config is not a dict: {type(config)}")
            return False

        for key in required_keys:
            if key not in config:
                logging.error(f"Missing required config key: {key}")
                return False

        return True


class ErrorRecovery:
    """Graceful error recovery and fallbacks."""

    @staticmethod
    def safe_delete(path: Path, max_attempts: int = 3) -> bool:
        """
        Safely delete file or directory with retries.

        Args:
            path: Path to delete
            max_attempts: Maximum attempts

        Returns:
            True if deleted, False otherwise
        """
        if not path.exists():
            return True  # Already gone

        import time

        for attempt in range(max_attempts):
            try:
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    import shutil

                    shutil.rmtree(path)

                return True
            except Exception as e:
                logging.warning(f"Delete attempt {attempt + 1}/{max_attempts} failed: {e}")
                time.sleep(1)

        return False

    @staticmethod
    def _is_cross_device_error(exc: OSError) -> bool:
        return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17

    @staticmethod
    def _relocate_to_temp(src: Path, temp_dst: Path) -> bool:
        """Move ``src`` to ``temp_dst`` on the destination filesystem.

        Returns ``False`` when an atomic same-filesystem ``os.rename`` moved the
        file directly, or ``True`` when a cross-device copy was written and
        ``os.fsync``-ed to ``temp_dst`` while ``src`` remains untouched until the
        caller commits ``temp_dst`` to its final destination.
        """
        try:
            os.rename(src, temp_dst)
            return False
        except OSError as exc:
            if not ErrorRecovery._is_cross_device_error(exc):
                raise
        with src.open("rb") as src_fh, temp_dst.open("wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh, 1024 * 1024)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        with suppress(OSError):
            shutil.copystat(src, temp_dst)
        return True

    @staticmethod
    def _cleanup_failed_relocation(src: Path, temp_dst: Path | None, *, cross_device: bool) -> None:
        if temp_dst is None or not os.path.lexists(temp_dst):
            return
        if cross_device or os.path.lexists(src):
            with suppress(OSError):
                temp_dst.unlink()
            return
        try:
            os.rename(temp_dst, src)
            logging.warning(f"Restored source after failed move attempt: {src}")
        except OSError as restore_error:
            logging.error(f"Failed to restore source {src} from temporary move file {temp_dst}: {restore_error}")

    @staticmethod
    def safe_move(
        src: Path, dst: Path, max_attempts: int = 3, verify_integrity: bool = True, atomic: bool = True
    ) -> bool:
        """
        Safely move a file with retries, integrity verification, and durable cross-device handling.

        Moves on the same filesystem use ``os.rename`` (via a sibling temporary name
        when ``atomic=True``). Across filesystems (``EXDEV``), the bytes are copied
        to a sibling temporary file, synced with ``os.fsync``, verified by size,
        renamed into ``dst``, and directory-synced on POSIX before ``os.unlink(src)``
        ever runs.

        Args:
            src: Source path
            dst: Destination path
            max_attempts: Maximum attempts
            verify_integrity: Verify file size after move
            atomic: Stage through a temporary sibling file on the same filesystem too

        Returns:
            True if moved successfully, False otherwise
        """
        if not src.exists():
            logging.error(f"Source does not exist: {src}")
            return False

        # Get source file size before move
        try:
            source_size = src.stat().st_size
        except Exception as e:
            logging.error(f"Cannot stat source file {src}: {e}")
            return False

        for attempt in range(max_attempts):
            temp_dst: Path | None = None
            cross_device = False
            dst_existed = os.path.lexists(dst)
            committed_dst = False
            try:
                if atomic:
                    temp_dst = dst.parent / f".tmp_{dst.name}_{uuid.uuid4().hex}"
                    cross_device = ErrorRecovery._relocate_to_temp(src, temp_dst)

                    if verify_integrity or cross_device:
                        dest_size = temp_dst.stat().st_size
                        if dest_size != source_size:
                            logging.error(f"Size mismatch after move: {source_size} != {dest_size}")
                            ErrorRecovery._cleanup_failed_relocation(src, temp_dst, cross_device=cross_device)
                            return False

                    temp_dst.replace(dst)
                    committed_dst = True
                    fsync_dir(dst.parent)

                    if cross_device:
                        os.unlink(src)
                        with suppress(OSError):
                            fsync_dir(src.parent)

                    logging.info(f"Successfully moved (atomic) {src.name} ({source_size} bytes)")
                    return True

                # Non-atomic path: direct rename on same filesystem; staged fsync copy on EXDEV.
                try:
                    os.rename(src, dst)
                    committed_dst = True
                except OSError as exc:
                    if not ErrorRecovery._is_cross_device_error(exc):
                        raise
                    cross_device = True
                    temp_dst = dst.parent / f".tmp_{dst.name}_{uuid.uuid4().hex}"
                    ErrorRecovery._relocate_to_temp(src, temp_dst)
                    dest_size = temp_dst.stat().st_size
                    if dest_size != source_size:
                        logging.error(f"Size mismatch after move: {source_size} != {dest_size}")
                        ErrorRecovery._cleanup_failed_relocation(src, temp_dst, cross_device=True)
                        return False
                    temp_dst.replace(dst)
                    committed_dst = True
                    fsync_dir(dst.parent)
                    os.unlink(src)
                    with suppress(OSError):
                        fsync_dir(src.parent)
                    logging.info(f"Successfully moved (cross-device) {src.name} ({source_size} bytes)")
                    return True

                if verify_integrity:
                    try:
                        dest_size = dst.stat().st_size
                        if dest_size != source_size:
                            logging.error(f"Size mismatch after move: {source_size} != {dest_size}")
                            if src.exists():
                                with suppress(OSError):
                                    dst.unlink()
                            return False
                    except Exception as e:
                        logging.error(f"Cannot verify moved file {dst}: {e}")
                        return False

                fsync_dir(dst.parent)
                logging.info(f"Successfully moved {src.name} ({source_size} bytes)")
                return True

            except Exception as e:
                logging.warning(f"Move attempt {attempt + 1}/{max_attempts} failed: {e}")

                ErrorRecovery._cleanup_failed_relocation(src, temp_dst, cross_device=cross_device)
                if committed_dst and cross_device and not dst_existed and os.path.lexists(src) and os.path.lexists(dst):
                    with suppress(OSError):
                        dst.unlink()

                if attempt < max_attempts - 1:
                    time.sleep(1)

        return False

    @staticmethod
    def safe_read_text(path: Path, default: str = "", max_size_mb: int = 10) -> str:
        """
        Safely read text file with size limit.

        Args:
            path: File path
            default: Default value if read fails
            max_size_mb: Maximum file size in MB

        Returns:
            File contents or default
        """
        try:
            # Check size first
            size_mb = path.stat().st_size / (1024 * 1024)
            if size_mb > max_size_mb:
                logging.error(f"File too large to read: {size_mb:.1f}MB > {max_size_mb}MB")
                return default

            return path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logging.error(f"Cannot read file {path}: {e}")
            return default


def defensive_wrapper[**P, R](func: Callable[P, R]) -> Callable[P, R | bool | None]:
    """
    Decorator to wrap functions with defensive error handling.

    Args:
        func: Function to wrap

    Returns:
        Wrapped function
    """

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | bool | None:
        try:
            # Log function entry
            logging.debug(f"[DEFENSIVE] Entering {func.__name__}")

            # Validate args are not None
            for i, arg in enumerate(args):
                if arg is None and i > 0:  # Allow None for self
                    logging.warning(f"[DEFENSIVE] None argument at position {i} in {func.__name__}")

            # Execute function
            result = func(*args, **kwargs)

            # Log successful completion
            logging.debug(f"[DEFENSIVE] Completed {func.__name__}")

            return result

        except Exception as e:
            logging.error(f"[DEFENSIVE] Exception in {func.__name__}: {e}", exc_info=True)
            # Return safe default based on function name
            if "check" in func.__name__ or "is_" in func.__name__:
                return False
            elif "get" in func.__name__ or "find" in func.__name__:
                return None
            else:
                raise

    return wrapper
