"""
File handling operations for Unpackr.
Manages file operations, folder cleanup, and content classification.
"""

import logging
import re
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import psutil

from unpackr.core.junk_rules import junk_name_reason
from unpackr.core.remover import RecoveryPrepareError, Remover, is_internal
from unpackr.core.run_report import RunReport
from unpackr.core.safety_invariants import InvariantEnforcer
from unpackr.core.tool_evidence import ToolEvidence
from unpackr.utils.defensive import ErrorRecovery, InputValidator, StateValidator, ValidationError
from unpackr.utils.error_messages import log_error
from unpackr.utils.platform_support import force_delete_directory, is_windows

# Only real RAR part volumes (including leftovers such as .part033.rar.1); a bare
# ".part" suffix is a partial download that is still being written.
_RAR_PART_IN_NAME = re.compile(r"\.part\d+\.rar")


# Images left in a processed video release: fewer than this (or under this many MB) is
# cover art or screenshots and is removed with the folder.
RELEASE_IMAGE_COLLECTION_FILES = 10
RELEASE_IMAGE_COLLECTION_MB = 10


class FileHandler:
    """Handles file and folder operations."""

    def __init__(self, config: Any, stats: Any = None, destination_root: Path | None = None) -> None:
        """
        Initialize the file handler.

        Args:
            config: Config instance with file extensions and settings
            stats: Optional stats dict to track sanitization count
            destination_root: Optional destination root for safety invariants
        """
        # Defensive: validate config
        if config is None:
            raise ValidationError("Config cannot be None")

        self.config = config
        self.stats = stats  # Optional stats tracking
        self.enforcer = None
        if destination_root:
            self.enforcer = InvariantEnforcer(destination_root, config)
        # Files kept on purpose for the user to fix and retry (for example the
        # remaining volumes of an incomplete archive set). A folder that holds any
        # of them is never removable.
        self.held_paths: dict[Path, str] = {}
        # Optional run report; folder removals are recorded on it.
        self.report: RunReport | None = None
        # Final path of the most recent successful move_file call.
        self.last_moved_to: Path | None = None
        # Optional Remover: quarantine, trash or permanent delete, with a run journal.
        self.remover: Remover | None = None
        # Dry run only: files the plan moves, deletes or extracts. Folder cleanup
        # decisions treat them as already gone so the plan matches a live run.
        self.planned_gone: set[Path] = set()

        # Defensive: verify config has required attributes
        required_attrs = ["video_extensions", "removable_extensions"]
        for attr in required_attrs:
            if not hasattr(config, attr):
                raise ValidationError(f"Config missing required attribute: {attr}")

    def sanitize_filename(self, filename: str) -> str:
        """
        Sanitize filename by removing/replacing problematic characters.

        Handles:
        - Windows forbidden characters: < > : " / \\ | ? *
        - Unicode/Cyrillic transliteration to ASCII
        - Control characters and unicode weirdness
        - Multiple dots/spaces/underscores
        - Leading/trailing dots, spaces, underscores

        Args:
            filename: Original filename (with extension)

        Returns:
            Sanitized filename
        """
        # Split into name and extension
        path = Path(filename)
        name = path.stem
        ext = path.suffix

        # Fix misnamed video files like .mp4.1, .mkv.bak, etc.
        # Check if stem ends with a video extension
        video_exts = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".mpg", ".mpeg"}
        name_lower = name.lower()
        for video_ext in video_exts:
            if name_lower.endswith(video_ext):
                # file.mp4.1 -> name="file.mp4", ext=".1"
                # Change to: name="file", ext=".mp4"
                name = name[: -len(video_ext)]
                ext = video_ext
                logging.info(f"Fixed misnamed video extension: {filename} -> {name}{ext}")
                break

        # Replace forbidden Windows characters with safe alternatives
        replacements = {
            "<": "(",
            ">": ")",
            ":": "-",
            '"': "'",
            "/": "-",
            "\\": "-",
            "|": "-",
            "?": "",
            "*": "",
            "\x00": "",  # null
        }

        for bad_char, replacement in replacements.items():
            name = name.replace(bad_char, replacement)

        # Transliterate Unicode to ASCII (handle Cyrillic, accents, etc.)
        # Manual transliteration map for common characters
        transliteration_map = {
            # Cyrillic
            "А": "A",
            "Б": "B",
            "В": "V",
            "Г": "G",
            "Д": "D",
            "Е": "E",
            "Ё": "Yo",
            "Ж": "Zh",
            "З": "Z",
            "И": "I",
            "Й": "Y",
            "К": "K",
            "Л": "L",
            "М": "M",
            "Н": "N",
            "О": "O",
            "П": "P",
            "Р": "R",
            "С": "S",
            "Т": "T",
            "У": "U",
            "Ф": "F",
            "Х": "Kh",
            "Ц": "Ts",
            "Ч": "Ch",
            "Ш": "Sh",
            "Щ": "Shch",
            "Ъ": "",
            "Ы": "Y",
            "Ь": "",
            "Э": "E",
            "Ю": "Yu",
            "Я": "Ya",
            "а": "a",
            "б": "b",
            "в": "v",
            "г": "g",
            "д": "d",
            "е": "e",
            "ё": "yo",
            "ж": "zh",
            "з": "z",
            "и": "i",
            "й": "y",
            "к": "k",
            "л": "l",
            "м": "m",
            "н": "n",
            "о": "o",
            "п": "p",
            "р": "r",
            "с": "s",
            "т": "t",
            "у": "u",
            "ф": "f",
            "х": "kh",
            "ц": "ts",
            "ч": "ch",
            "ш": "sh",
            "щ": "shch",
            "ъ": "",
            "ы": "y",
            "ь": "",
            "э": "e",
            "ю": "yu",
            "я": "ya",
            # Common accented characters
            "á": "a",
            "à": "a",
            "â": "a",
            "ä": "a",
            "ã": "a",
            "å": "a",
            "é": "e",
            "è": "e",
            "ê": "e",
            "ë": "e",
            "í": "i",
            "ì": "i",
            "î": "i",
            "ï": "i",
            "ó": "o",
            "ò": "o",
            "ô": "o",
            "ö": "o",
            "õ": "o",
            "ú": "u",
            "ù": "u",
            "û": "u",
            "ü": "u",
            "ñ": "n",
            "ç": "c",
            "ß": "ss",
            "Á": "A",
            "À": "A",
            "Â": "A",
            "Ä": "A",
            "Ã": "A",
            "Å": "A",
            "É": "E",
            "È": "E",
            "Ê": "E",
            "Ë": "E",
            "Í": "I",
            "Ì": "I",
            "Î": "I",
            "Ï": "I",
            "Ó": "O",
            "Ò": "O",
            "Ô": "O",
            "Ö": "O",
            "Õ": "O",
            "Ú": "U",
            "Ù": "U",
            "Û": "U",
            "Ü": "U",
            "Ñ": "N",
            "Ç": "C",
        }

        # Apply transliteration
        transliterated: list[str] = []
        for char in name:
            if char in transliteration_map:
                transliterated.append(transliteration_map[char])
            else:
                transliterated.append(char)
        name = "".join(transliterated)

        # Filter to ASCII printable characters only
        name = "".join(char for char in name if 32 <= ord(char) < 127)

        # Normalize multiple separators
        name = name.replace("..", ".").replace("--", "-").replace("__", "_")
        name = name.replace("  ", " ")

        # Remove leading/trailing dots, spaces, underscores, dashes
        name = name.strip(". _-")

        # Ensure name isn't empty after sanitization (use timestamp fallback)
        if not name:
            import time

            name = f"file_{int(time.time())}"

        # Windows reserved names (CON, PRN, AUX, etc.) - add underscore suffix
        reserved_names = {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "COM2",
            "COM3",
            "COM4",
            "COM5",
            "COM6",
            "COM7",
            "COM8",
            "COM9",
            "LPT1",
            "LPT2",
            "LPT3",
            "LPT4",
            "LPT5",
            "LPT6",
            "LPT7",
            "LPT8",
            "LPT9",
        }
        if name.upper() in reserved_names:
            name = name + "_"

        # Limit length (Windows MAX_PATH is 260, leave room for path)
        max_name_length = 200
        if len(name) > max_name_length:
            name = name[:max_name_length]

        return name + ext

    def find_video_files(self, folder: str | Path) -> list[Path]:
        """
        Recursively find video files in the given folder.

        Args:
            folder: Path to search

        Returns:
            List of paths to video files (empty list if error)
        """
        # Preserve caller path representation (e.g., Windows short path aliases)
        # so returned paths are comparable with caller-provided Path objects.
        original_folder = folder

        # Defensive: validate inputs
        try:
            validated_folder = InputValidator.validate_path(folder, must_exist=True, must_be_dir=True)
        except ValidationError as e:
            logging.error(f"Invalid folder path: {e}")
            return []
        if validated_folder is None:
            logging.error("Validated folder path unexpectedly resolved to None")
            return []
        folder = validated_folder

        try:
            video_extensions = self.config.video_extensions

            # Defensive: validate extensions list
            if not video_extensions or not isinstance(video_extensions, list):
                logging.error("Invalid video_extensions config")
                return []

            # Defensive: check folder is accessible
            if not folder.exists() or not folder.is_dir():
                logging.warning(f"Folder not accessible: {folder}")
                return []

            # For relative inputs, keep resolved absolute folder for returned paths.
            if isinstance(original_folder, Path):
                result_base = original_folder if original_folder.is_absolute() else folder
            else:
                original_as_path = Path(original_folder)
                result_base = original_as_path if original_as_path.is_absolute() else folder

            # Only look for videos directly in this folder (not recursive)
            # Subfolders are processed separately via _process_subfolder
            return [
                result_base / f.name
                for f in folder.iterdir()
                if f.is_file() and not self._is_linklike_path(f) and f.suffix.lower() in video_extensions
            ]

        except Exception as e:
            logging.error(f"Error finding video files in {folder}: {e}")
            return []

    def contains_non_video_files(self, folder: Path) -> bool:
        """
        Check if folder contains files other than video files.

        Args:
            folder: Path to check

        Returns:
            True if non-video files exist, False otherwise
        """
        video_extensions = self.config.video_extensions
        try:
            for file in folder.rglob("*"):
                try:
                    if file.is_file() and file.suffix.lower() not in video_extensions:
                        return True
                except OSError, PermissionError:
                    logging.warning(f"Skipping unreadable file while scanning {folder}: {file}")
            return False
        except (OSError, PermissionError) as e:
            # Fail-safe: unreadable tree should be treated as non-video content present
            logging.warning(f"Could not fully scan {folder} for non-video files: {e}")
            return True

    def contains_unwanted_files(self, folder: Path) -> bool:
        """
        Check if folder contains files other than video, PAR2, or RAR files.

        Args:
            folder: Path to check

        Returns:
            True if unwanted files exist, False otherwise
        """
        video_extensions = self.config.video_extensions

        try:
            for file in folder.rglob("*"):
                try:
                    if file.is_file() and not (
                        file.suffix.lower() in video_extensions
                        or file.suffix.lower() == ".par2"
                        or file.suffix.lower() == ".rar"
                    ):
                        return True
                except OSError, PermissionError:
                    logging.warning(f"Skipping unreadable file while scanning {folder}: {file}")
            return False
        except (OSError, PermissionError) as e:
            # Fail-safe: unreadable tree should be treated as containing unwanted files
            logging.warning(f"Could not fully scan {folder} for unwanted files: {e}")
            return True

    @staticmethod
    def _held_key(path: Path) -> Path:
        try:
            return path.resolve()
        except OSError:
            return path.absolute()

    def hold_paths(self, paths: list[Path], reason: str) -> None:
        """Keep these files: their folder will not be cleaned up in this run."""
        for path in paths:
            self.held_paths[self._held_key(path)] = reason

    def held_reason(self, path: Path) -> str | None:
        return self.held_paths.get(self._held_key(path))

    def assume_gone(self, path: Path) -> None:
        """Dry run: treat this file as already handled when judging its folder."""
        self.planned_gone.add(self._held_key(path))

    def release_has_image_collection(self, folder: Path) -> bool:
        """Return True when the whole release tree holds a real photo collection.

        Counts non-linklike, non-planned-gone image files across ``folder`` and all
        nested subdirectories as one total, matching the ``RELEASE_IMAGE_COLLECTION_FILES``
        and ``RELEASE_IMAGE_COLLECTION_MB`` thresholds.
        """
        image_extensions = self.config.image_extensions
        totals = [0, 0]  # [count, total_bytes]
        threshold_bytes = RELEASE_IMAGE_COLLECTION_MB * 1024 * 1024

        def walk(current: Path) -> bool:
            if self._is_linklike_path(current):
                return False
            try:
                entries = list(current.iterdir())
            except OSError, PermissionError:
                return False
            for entry in entries:
                if self._is_linklike_path(entry):
                    continue
                if self.planned_gone and self._held_key(entry) in self.planned_gone:
                    continue
                try:
                    is_dir = entry.is_dir()
                except OSError, PermissionError:
                    continue
                if is_dir:
                    if walk(entry):
                        return True
                    continue
                if entry.suffix.lower() in image_extensions:
                    totals[0] += 1
                    with suppress(OSError, FileNotFoundError):
                        totals[1] += entry.stat().st_size
                    if totals[0] >= RELEASE_IMAGE_COLLECTION_FILES and totals[1] > threshold_bytes:
                        return True
            return False

        return walk(folder)

    def is_folder_empty_or_removable(
        self,
        folder: Path,
        par2_error: bool = False,
        archive_error: bool = False,
        *,
        preserve_images: bool = False,
    ) -> bool:
        """
        Check if folder is empty or contains only removable files.

        Image counts are aggregated across the whole subtree of ``folder`` so a
        photo collection split across subdirectories is never misclassified as
        cover art. When ``preserve_images`` is True (because the enclosing
        top-level release holds an image collection), any image keeps the folder.

        Args:
            folder: Path to check
            par2_error: Whether PAR2 processing had errors
            archive_error: Whether archive extraction had errors
            preserve_images: Keep the folder if it contains any image file

        Returns:
            True if folder can be safely deleted, False otherwise
        """
        return self._is_folder_removable_walk(
            folder, par2_error, archive_error, image_totals=[0, 0], preserve_images=preserve_images
        )

    def _is_folder_removable_walk(
        self,
        folder: Path,
        par2_error: bool,
        archive_error: bool,
        *,
        image_totals: list[int],
        preserve_images: bool,
    ) -> bool:
        removable_extensions = self.config.removable_extensions
        image_extensions = self.config.image_extensions

        if self._is_linklike_path(folder):
            logging.info(f"Folder '{folder}' not deleted: path is a symlink or junction")
            return False

        try:
            entries = list(folder.iterdir())
        except (OSError, PermissionError) as e:
            logging.warning(f"Folder '{folder}' not deleted: cannot enumerate contents ({e})")
            return False

        for file in entries:
            try:
                is_dir = file.is_dir()
            except (OSError, PermissionError) as e:
                logging.warning(f"Folder '{folder}' not deleted: cannot inspect '{file}' ({e})")
                return False

            if self._is_linklike_path(file):
                logging.info(f"Folder '{folder}' not deleted: contains symlink or junction '{file.name}'")
                return False

            if is_internal(Path(file.name)):
                logging.info(f"Folder '{folder}' not deleted: contains internal Unpackr path '{file.name}'")
                return False

            held = self.held_paths and self.held_reason(file)
            if held:
                logging.info(f"Folder '{folder}' not deleted: '{file.name}' is kept ({held})")
                return False

            if self.planned_gone and self._held_key(file) in self.planned_gone:
                continue

            if is_dir:
                # Recursively check if subdirectory is also removable, sharing image_totals
                # across the whole tree so collections split across subfolders are preserved.
                if not self._is_folder_removable_walk(
                    file, par2_error, archive_error, image_totals=image_totals, preserve_images=preserve_images
                ):
                    logging.info(f"Folder '{folder}' not deleted: contains non-removable subdirectory '{file.name}'")
                    return False
                continue

            file_ext = file.suffix.lower()

            # Count image files across the whole tree (distinguish cover art vs image collection)
            if file_ext in image_extensions:
                if preserve_images:
                    logging.info(f"Folder '{folder}' not deleted: belongs to a release image collection")
                    return False
                image_totals[0] += 1
                with suppress(OSError, FileNotFoundError):
                    image_totals[1] += file.stat().st_size
                # Inside a release, a few images are cover art or screenshots; 10+ images over
                # 10MiB look like a real collection and keep the folder.
                image_total_mb = image_totals[1] / (1024 * 1024)
                if image_totals[0] >= RELEASE_IMAGE_COLLECTION_FILES and image_total_mb > RELEASE_IMAGE_COLLECTION_MB:
                    logging.info(
                        f"Folder '{folder}' not deleted: contains image collection "
                        f"({image_totals[0]} images, {image_total_mb:.1f}MiB)"
                    )
                    return False
                continue  # Single images and small collections (cover art) are treated as removable

            # Tracker spam, OS cruft, torrent padding and empty files are junk whatever their extension.
            if junk_name_reason(file, self.config) is not None:
                continue

            # Check if it's a removable file (junk)
            # Also check for incomplete RAR parts like .part033.rar.1 (filename contains .rar or .part)
            # Also check for incomplete 7z parts like .7z.100 (filename contains .7z.)
            # Also check for misnamed videos like .mp4.1 (treat as removable if extraction failed)
            # Also check for files with no extension (typically junk in download folders)
            filename_lower = file.name.lower()
            is_misnamed_video = any(
                f".{ext}." in filename_lower for ext in ["mp4", "mkv", "avi", "mov", "wmv", "flv", "webm"]
            )
            if (
                file_ext in removable_extensions
                or file_ext == ""  # Files with no extension (e.g., "abusefile")
                or (file_ext.startswith(".r") and len(file_ext) == 3 and file_ext[2:].isdigit())
                or ".rar." in filename_lower
                or ".7z." in filename_lower
                or _RAR_PART_IN_NAME.search(filename_lower) is not None
                or (is_misnamed_video and archive_error)
                or (file_ext == ".par2" and par2_error)
                or archive_error
                and (
                    file_ext == ".zip"
                    or (file_ext.startswith(".z") and len(file_ext) == 4 and file_ext[2:].isdigit())
                    or file_ext == ".rar"
                    or file_ext == ".7z"
                    or file_ext.startswith(".7z.")
                    or (file_ext.startswith(".r") and file_ext[2:].isdigit())
                )
            ):
                continue

            logging.info(f"Folder '{folder}' not deleted: contains non-removable file '{file.name}'")
            return False

        return True

    def safe_delete_folder(
        self,
        folder: Path,
        max_attempts: int | None = None,
        par2_error: bool = False,
        archive_error: bool = False,
        reason_code: str = "folder_cleanup",
        *,
        preserve_images: bool = False,
    ) -> bool:
        """
        Safely delete a folder with retry logic and fallback methods.
        Handles special characters in filenames (brackets, etc.) and locked files.

        RACE CONDITION FIX: Implements double-check pattern to prevent deletion
        of folders whose contents changed between check and delete.

        Args:
            folder: Path to folder to delete
            max_attempts: Maximum number of deletion attempts (None = use config)
            par2_error: Whether PAR2 processing had errors (for double-check)
            archive_error: Whether archive extraction had errors (for double-check)

        Returns:
            True if successful, False otherwise
        """
        if max_attempts is None:
            max_attempts = getattr(self.config, "folder_delete_max_attempts", 2)
        max_attempts = max_attempts or 2
        retry_delay = getattr(self.config, "folder_delete_retry_delay", 5) or 5

        if self._is_linklike_path(folder):
            logging.warning(f"Folder {folder} is a symlink or junction; refusing to delete")
            return False

        # RACE CONDITION FIX: Double-check folder is still removable before deletion
        # Prevents deleting folders whose contents changed since initial check
        if not self.is_folder_empty_or_removable(folder, par2_error, archive_error, preserve_images=preserve_images):
            logging.warning(f"RACE CONDITION PREVENTED: Folder {folder} contents changed, not removable anymore")
            return False

        for attempt in range(max_attempts):
            try:
                self._remove_tree(folder, reason_code)
                logging.info(f"Successfully removed folder {folder} ({self.delete_mode})")
                self._note_folder_removed(folder, reason_code)
                return True
            except RecoveryPrepareError as e:
                logging.error(f"Left {folder} in place; recovery record was not prepared: {e}")
                return False
            except PermissionError as e:
                # File is locked - try killing processes holding it
                logging.warning(f"Permission denied deleting {folder} on attempt {attempt + 1}: {e}")
                self._kill_processes_using_folder(folder)
                if attempt < max_attempts - 1:
                    time.sleep(retry_delay)
            except Exception as e:
                logging.error(f"Failed to delete folder {folder} on attempt {attempt + 1}: {e}")
                if attempt < max_attempts - 1:
                    time.sleep(retry_delay)

        if self.delete_mode != "permanent":
            logging.error(f"Could not {self.delete_mode} folder {folder}; it was left in place")
            return False

        if self._tree_contains_linklike_entries(folder):
            logging.warning(f"Folder {folder} contains a symlink or junction; refusing force-delete fallback")
            return False

        # Final platform-specific force delete (PowerShell on Windows, rmtree on POSIX).
        fallback_label = "PowerShell" if is_windows() else "POSIX"
        logging.info(f"Trying {fallback_label} force delete for {folder}")
        try:
            if force_delete_directory(folder):
                logging.info(f"{fallback_label} successfully deleted folder {folder}")
                self._note_folder_removed(folder, reason_code)
                return True
        except Exception as e:
            logging.error(f"{fallback_label} force delete failed for {folder}: {e}")

        logging.error(f"Could not delete folder {folder} after all attempts")
        return False

    @property
    def delete_mode(self) -> str:
        return getattr(self.remover, "mode", "permanent")

    def _remove(self, path: Path, reason_code: str, permanent: Callable[[Path], None] | None = None) -> None:
        """Remove one file or folder through the remover (permanent delete without one)."""
        if self.remover is not None:
            self.remover.remove(path, reason_code, permanent=permanent)
        elif permanent is not None:
            permanent(path)
        else:
            path.unlink(missing_ok=True)

    def remove_file(self, path: Path, reason_code: str, *, damage_evidence: ToolEvidence | None = None) -> bool:
        """Remove a single file (quarantine, trash or delete per delete_mode)."""
        if self.enforcer:
            try:
                kwargs: dict[str, Any] = {"reason_code": reason_code}
                if damage_evidence is not None:
                    kwargs["damage_evidence"] = damage_evidence
                self.enforcer.enforce_delete(path, **kwargs)
            except Exception as e:
                logging.error(f"Safety check prevented removal of {path}: {e}")
                return False
        try:
            self._remove(path, reason_code)
            return True
        except OSError as e:
            logging.error(f"Could not remove {path}: {e}")
            return False

    def _remove_tree(self, folder: Path, reason_code: str) -> None:
        # Quarantining or trashing an empty folder keeps nothing worth restoring.
        if self.delete_mode != "permanent" and not any(folder.iterdir()):
            folder.rmdir()
            return
        self._remove(folder, reason_code, permanent=self._delete_tree_safely)

    def _note_folder_removed(self, folder: Path, reason_code: str) -> None:
        if self.report is not None:
            self.report.record_folder_removed(folder, reason_code)

    def _build_powershell_delete_command(self, folder: Path) -> list[str]:
        """Compatibility wrapper around the shared Windows force-delete command builder."""
        from unpackr.utils.platform_support import build_powershell_delete_command

        return build_powershell_delete_command(folder)

    def _is_linklike_path(self, path: Path) -> bool:
        """Return True for symlinks, junctions, and other reparse points (single lstat)."""
        try:
            st = path.lstat()
        except OSError:
            return True

        mode = getattr(st, "st_mode", 0)
        if isinstance(mode, int) and stat.S_ISLNK(mode):
            return True
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(reparse_flag and isinstance(attrs, int) and attrs & reparse_flag)

    def _tree_contains_linklike_entries(self, folder: Path) -> bool:
        """Return True if the folder or any descendant is symlink-like."""
        if self._is_linklike_path(folder):
            return True

        try:
            entries = list(folder.iterdir())
        except OSError, PermissionError:
            return True

        for entry in entries:
            if self._is_linklike_path(entry):
                return True
            try:
                if entry.is_dir() and self._tree_contains_linklike_entries(entry):
                    return True
            except OSError, PermissionError:
                return True

        return False

    def _delete_tree_safely(self, folder: Path) -> None:
        """Delete a directory tree without following symlinks or junctions."""
        if self._is_linklike_path(folder):
            raise RuntimeError(f"Refusing to delete symlink or junction: {folder}")

        for entry in list(folder.iterdir()):
            if self._is_linklike_path(entry):
                raise RuntimeError(f"Refusing to traverse symlink or junction: {entry}")

            if entry.is_dir():
                self._delete_tree_safely(entry)
            else:
                entry.unlink()

        folder.rmdir()

    def _kill_processes_using_folder(self, folder: Path, allowed_processes: list[str] | None = None) -> None:
        """
        Kill known helper processes that have files open in the given folder.

        Args:
            folder: Path to folder
            allowed_processes: Process names that may be terminated
        """
        if allowed_processes is None:
            allowed_processes = ["ffmpeg", "7z", "par2"]
        allowed_processes_normalized = {name.lower() for name in allowed_processes}

        try:
            import psutil

            folder_resolved = folder.resolve(strict=False)
            killed_pids: set[int] = set()

            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    process_name = proc.name().lower()
                    process_key = process_name.removesuffix(".exe")
                    if (
                        process_name not in allowed_processes_normalized
                        and process_key not in allowed_processes_normalized
                    ):
                        continue

                    # Check if process has any files open in this folder
                    for file in proc.open_files():
                        try:
                            Path(file.path).resolve(strict=False).relative_to(folder_resolved)
                        except OSError, ValueError:
                            continue

                        if proc.pid not in killed_pids:
                            logging.info(f"Killing process {proc.name()} (PID {proc.pid}) using {folder}")
                            proc.kill()
                            killed_pids.add(proc.pid)
                        break
                except psutil.AccessDenied, psutil.NoSuchProcess:
                    continue

            if killed_pids:
                time.sleep(2)  # Give processes time to die
        except Exception as e:
            logging.warning(f"Error killing processes for {folder}: {e}")

    def move_file(self, source: Path, destination_dir: Path, target_name: str | None = None) -> bool:
        """
        Move a file to the destination directory.

        Args:
            source: Path to source file
            destination_dir: Path to destination directory

        Returns:
            True if successful, False otherwise
        """
        # Refuse symlinks/junctions before InputValidator.validate_path resolves them.
        if source.is_symlink() or (source.exists() and self._is_linklike_path(source)):
            logging.warning(f"Refusing to move symlink or junction: {source}")
            return False

        # Defensive: validate inputs
        try:
            validated_source = InputValidator.validate_path(source, must_exist=True, must_be_file=True)
            validated_destination_dir = InputValidator.validate_path(destination_dir, must_exist=True, must_be_dir=True)
        except ValidationError as e:
            logging.error(f"Invalid path in move_file: {e}")
            return False
        if validated_source is None or validated_destination_dir is None:
            logging.error("Validated move paths unexpectedly resolved to None")
            return False
        source = validated_source
        destination_dir = validated_destination_dir

        # Defensive: check source is accessible
        if not StateValidator.check_file_accessible(source):
            log_error(
                what_failed=f"Cannot move {source.name}",
                reason="Source file not accessible or doesn't exist",
                action="Check if file exists and is not locked by another process",
                location=source.parent,
            )
            return False

        # Defensive: check destination is writable
        if not StateValidator.check_dir_writable(destination_dir):
            log_error(
                what_failed=f"Cannot move {source.name}",
                reason="Destination directory not writable",
                action="Check folder permissions and disk space",
                location=destination_dir,
            )
            return False

        # Defensive: check disk space
        try:
            file_size_mb = source.stat().st_size / (1024 * 1024)
            if not StateValidator.check_disk_space(destination_dir, required_mb=int(file_size_mb * 1.1)):
                import shutil

                available = shutil.disk_usage(destination_dir).free / (1024 * 1024)
                log_error(
                    what_failed=f"Cannot move {source.name}",
                    reason=f"Insufficient disk space (need {int(file_size_mb * 1.1)}MB, have {int(available)}MB)",
                    action="Free up disk space in destination",
                    location=destination_dir,
                )
                return False
        except Exception as e:
            logging.warning(f"Cannot check disk space: {e}")

        # Perform move with defensive error recovery
        prepared_id: str | None = None
        try:
            # Sanitize filename before moving
            sanitized_name = self.sanitize_filename(target_name or source.name)
            destination_file = destination_dir / sanitized_name

            # Safety check: enforce invariants before moving if enforcer is configured
            if self.enforcer:
                try:
                    self.enforcer.enforce_move(source, destination_file)
                except Exception as e:
                    logging.error(f"Safety check prevented move of {source}: {e}")
                    return False

            # Log if filename was changed
            if sanitized_name != source.name:
                logging.info(f"Sanitized filename: '{source.name}' -> '{sanitized_name}'")
                if self.stats:
                    self.stats["files_sanitized"] += 1

            # Defensive: check if destination already exists
            if destination_file.exists():
                logging.warning(f"Destination file already exists: {destination_file}")
                # Create unique name
                base = destination_file.stem
                suffix = destination_file.suffix
                counter = 1
                while destination_file.exists():
                    destination_file = destination_dir / f"{base}_{counter}{suffix}"
                    counter += 1
                logging.info(f"Using unique name: {destination_file.name}")

            if self.remover is not None:
                try:
                    prepared_id = self.remover.prepare_move(source, destination_file)
                except RecoveryPrepareError as e:
                    logging.error(f"Left {source.name} in place; recovery record was not prepared: {e}")
                    return False

            # Use error recovery helper
            if ErrorRecovery.safe_move(source, destination_file):
                logging.info(f"Moved file: {source.name} -> {destination_file}")
                self.last_moved_to = destination_file
                if self.remover is not None:
                    self.remover.finish_move(prepared_id, source, destination_file)
                return True
            self._settle_failed_move(source, prepared_id)
            log_error(
                what_failed=f"Move failed: {source.name}",
                reason="shutil.move() returned None or False",
                action="Check file permissions and disk space",
                location=source.parent,
            )
            return False

        except Exception as e:
            self._settle_failed_move(source, prepared_id)
            log_error(
                what_failed=f"Error moving file: {source.name}",
                reason=str(e),
                action="Check file is not locked and destination is accessible",
                location=source.parent,
            )
            return False

    def _settle_failed_move(self, source: Path, prepared_id: str | None) -> None:
        """Abort a prepared move only while the source is still in place."""
        if self.remover is None or prepared_id is None:
            return
        if source.exists():
            self.remover.abort_move(prepared_id)
            return
        self.remover.recovery_unconfirmed = True
        logging.error(
            f"Recovery record for {source.name} is unconfirmed: the original is gone "
            "and the completion record was not written"
        )

    def delete_video_file_with_retry(
        self,
        video_file: Path,
        max_attempts: int | None = None,
        retry_delay: int | None = None,
        reason_code: str = "video_removed",
        *,
        damage_evidence: ToolEvidence | None = None,
    ) -> bool:
        """
        Delete a video file with retry logic and exponential backoff.

        Note: File lock checks (wait_for_file_release) before calling this are
        advisory only. The actual delete operation is protected by try/except
        to handle race conditions where file becomes locked between check and delete.

        Args:
            video_file: Path to video file
            max_attempts: Maximum deletion attempts (None = use config)
            retry_delay: Initial delay between attempts in seconds (None = use config)

        Returns:
            True if successful, False otherwise
        """
        if max_attempts is None:
            max_attempts = getattr(self.config, "file_delete_max_attempts", 5)
        if retry_delay is None:
            retry_delay = getattr(self.config, "file_delete_retry_delay", 1)
        max_attempts = max_attempts or 5
        retry_delay = retry_delay or 1

        # Safety check: enforce invariants before deletion if enforcer is configured
        if self.enforcer:
            try:
                kwargs: dict[str, Any] = {"reason_code": reason_code}
                if damage_evidence is not None:
                    kwargs["damage_evidence"] = damage_evidence
                self.enforcer.enforce_delete(video_file, **kwargs)
            except Exception as e:
                logging.error(f"Safety check prevented deletion of {video_file}: {e}")
                return False

        current_delay = retry_delay

        for attempt in range(max_attempts):
            self._terminate_related_processes(str(video_file))

            try:
                if attempt > 0:
                    time.sleep(current_delay)
                    current_delay *= 2  # Exponential backoff

                if video_file.exists() or video_file.is_symlink():
                    self._remove(video_file, reason_code)
                logging.info(f"Successfully removed video file: {video_file} ({self.delete_mode})")
                return True
            except PermissionError:
                logging.warning(f"Attempt {attempt + 1}/{max_attempts} - File locked: {video_file}")
                # Continue retry loop with backoff
            except Exception as e:
                logging.error(f"Attempt {attempt + 1}/{max_attempts} - Error deleting {video_file}: {e}")

        log_error(
            what_failed=f"Failed to delete video: {video_file.name}",
            reason=f"File locked or inaccessible after {max_attempts} attempts",
            action="Close any programs using this file or restart system",
            location=video_file.parent,
        )
        return False

    def wait_for_file_release(self, file_path: str, max_attempts: int | None = None, delay: int | None = None) -> bool:
        """
        Wait for a file to be released by other processes.

        Args:
            file_path: Path to file as string
            max_attempts: Maximum wait attempts (None = use config)
            delay: Delay between checks in seconds (None = use config)

        Returns:
            True if file is released, False if timeout
        """
        if max_attempts is None:
            max_attempts = getattr(self.config, "file_lock_wait_attempts", 10)
        if delay is None:
            delay = getattr(self.config, "file_lock_wait_delay", 1)
        max_attempts = max_attempts or 10
        delay = delay or 1
        path_obj = Path(file_path)
        for _attempt in range(max_attempts):
            is_locked = False

            # On Windows, psutil.Process.open_files() across every system process can hang
            # for minutes on busy named pipes. When the file exists on disk, use the bounded
            # CreateFileW probe directly instead of ever falling through into psutil.open_files().
            if is_windows() and path_obj.exists():
                from unpackr.core.write_activity import probe_writer

                probe = probe_writer(path_obj)
                if probe.status == "no_writer":
                    return True
                if probe.status == "active":
                    is_locked = True
                elif not path_obj.exists():
                    return True
                else:
                    is_locked = True
            else:
                for proc in psutil.process_iter(attrs=["pid", "name"]):
                    try:
                        if file_path in (f.path for f in proc.open_files()):
                            is_locked = True
                            break
                    except psutil.AccessDenied, psutil.NoSuchProcess:
                        continue

            if not is_locked:
                return True

            time.sleep(delay)

        return False

    def _terminate_related_processes(self, file_name: str, allowed_processes: list[str] | None = None) -> None:
        """
        Terminate processes that might be using the file.

        Args:
            file_name: Name of the file
            allowed_processes: List of process names to terminate
        """
        if allowed_processes is None:
            allowed_processes = ["ffmpeg", "7z"]
        allowed_normalized = {name.lower().removesuffix(".exe") for name in allowed_processes}

        for process in psutil.process_iter(["pid", "name"]):
            try:
                process_name = process.name()
                process_pid = process.pid
                process_key = process_name.lower().removesuffix(".exe")
                if process_key in allowed_normalized and file_name in process.cmdline():
                    process.terminate()
                    logging.info(f"Terminated process {process_name} (PID: {process_pid}) using file {file_name}")
            except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
                pass
