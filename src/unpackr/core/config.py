"""
Configuration management for Unpackr.
Loads and validates configuration settings.
"""

import difflib
import json
import shutil
import string
from copy import deepcopy
from pathlib import Path
from typing import Any, Protocol, TypeGuard, cast

from unpackr.core.junk_rules import (
    DEFAULT_DANGEROUS_EXTENSIONS,
    DEFAULT_INCOMPLETE_MARKERS,
    DEFAULT_JUNK_NAME_PATTERNS,
    DEFAULT_SAMPLE_FOLDER_NAMES,
)
from unpackr.core.naming import LAYOUT_PRESETS
from unpackr.utils.platform_support import safe_which

_REAL_SHUTIL_WHICH = shutil.which
_KNOWN_LAYOUT_FIELDS = frozenset(
    {"name", "ext", "release", "title", "year", "show", "season", "episode", "episode_suffix", "kind_folder"}
)


class ConfigSource(Protocol):
    """Anything with a dict-style ``get``: a ``Config`` or a plain settings dict."""

    def get(self, key: str, default: Any = None, /) -> Any: ...


def _is_str_list(value: Any) -> TypeGuard[list[str]]:
    """Return True when a config value is a list of strings."""
    if not isinstance(value, list):
        return False
    return all(isinstance(item, str) for item in cast(list[object], value))


class Config:
    """Manages application configuration."""

    # Default configuration values
    DEFAULT_CONFIG = {
        "video_extensions": [
            ".mp4",
            ".avi",
            ".mkv",
            ".mov",
            ".wmv",
            ".flv",
            ".mpg",
            ".mpeg",
            ".m4v",
            ".3gp",
            ".webm",
            ".ts",
            ".m2ts",
        ],  # fmt: skip
        "music_extensions": [".mp3", ".flac", ".wav", ".aac", ".m4a", ".ogg", ".wma"],
        "image_extensions": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".webp", ".raw", ".cr2", ".nef"],
        "document_extensions": [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".rtf", ".odt"],
        "removable_extensions": [
            ".sfv",
            ".nfo",
            ".srr",
            ".srs",
            ".url",
            ".db",
            ".nzb",
            ".txt",
            ".xml",
            ".dat",
            ".exe",
            ".htm",
            ".html",
            ".log",
            ".json",
            ".encr",
            ".encrypted",
            ".md5",
            ".sha1",
            ".sha256",
            ".torrent",
            ".magnet",
        ],
        "min_music_files": 1,
        "min_image_files": 1,
        "min_documents": 1,
        "min_sample_size_mb": 50,
        "min_video_duration_seconds": 10,
        "max_sample_duration_seconds": 300,
        "dedupe_same_title": False,
        "output_layout": "{name}{ext}",
        "deobfuscate_names": True,
        "keep_subtitles": True,
        "dangerous_extensions": list(DEFAULT_DANGEROUS_EXTENSIONS),
        "incomplete_download_markers": list(DEFAULT_INCOMPLETE_MARKERS),
        "sample_folder_names": list(DEFAULT_SAMPLE_FOLDER_NAMES),
        "junk_name_patterns": list(DEFAULT_JUNK_NAME_PATTERNS),
        "delete_mode": "quarantine",
        "quarantine_retention_days": 14,
        "quarantine_warn_mb": 20480,
        "max_log_files": 3,
        "log_folder": "logs",
        "max_runtime_hours": 48,
        "max_videos_per_folder": 500,
        "max_subfolder_depth": 20,
        "stuck_timeout_hours": 3,
        "tool_stall_seconds": 120,
        "vhealth_reverify_percent": 5,
        "file_delete_max_attempts": 5,
        "file_delete_retry_delay": 1,
        "folder_delete_max_attempts": 2,
        "folder_delete_retry_delay": 5,
        "file_lock_wait_attempts": 10,
        "file_lock_wait_delay": 1,
        "archive_extraction_loop_limit": 100,
        "max_archive_entries": 50000,
        "max_decompression_ratio": 100,
        "allow_legacy_7z": False,
    }

    def __init__(self, config_path: Path | None = None) -> None:
        """
        Initialize configuration.

        Args:
            config_path: Path to config.json file. If None, uses defaults.
        """
        self.config_path = config_path
        self.config: dict[str, Any] = deepcopy(self.DEFAULT_CONFIG)
        self.is_valid = config_path is None

        if config_path is not None:
            try:
                config_exists = config_path.is_file()
            except OSError:
                config_exists = False
            if config_exists:
                self.is_valid = self.load_config(config_path)

    def load_config(self, config_path: Path) -> bool:
        """Load configuration from JSON file."""
        try:
            with open(config_path, encoding="utf-8") as f:
                user_config = json.load(f)
                if not isinstance(user_config, dict):
                    print("\nERROR: Config file must contain a JSON object at top level")
                    print(f"  Config file: {config_path.absolute()}")
                    print("Configuration is invalid and will block startup.")
                    return False

                # Validate loaded config before applying
                is_valid, errors = self._validate_config(cast(dict[str, Any], user_config))
                if not is_valid:
                    print("\nConfiguration validation failed:")
                    print(f"  Config file: {config_path.absolute()}")
                    print()
                    for error in errors:
                        print(error)
                        print()
                    print("Configuration is invalid and will block startup.")
                    return False

                self.config.update(cast(dict[str, Any], user_config))
                return True
        except json.JSONDecodeError as e:
            print("\nERROR: Invalid JSON in config file")
            print(f"  Config file: {config_path.absolute()}")
            print(f"  Problem: {e}")
            print(f"  Line: {e.lineno}, Column: {e.colno}")
            print()
            print("Fix the JSON syntax and try again.")
            print("Configuration is invalid and will block startup.")
            return False
        except Exception as e:
            print("\nERROR: Could not load config file")
            print(f"  Config file: {config_path.absolute()}")
            print(f"  Problem: {e}")
            print()
            print("Configuration is invalid and will block startup.")
            return False

    def save_config(self, config_path: Path) -> None:
        """Save current configuration to JSON file."""
        try:
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=4)
        except Exception as e:
            print(f"Error saving config to {config_path}: {e}")

    def get(self, key: str, default: Any = None) -> Any:
        """Get configuration value."""
        return self.config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set configuration value."""
        self.config[key] = value

    def _validate_config(self, config: dict[str, Any]) -> tuple[bool, list[str]]:
        """
        Validate configuration dictionary.

        Returns:
            Tuple of (is_valid, error_messages)
        """
        errors: list[str] = []

        # Validate numeric ranges
        numeric_fields = {
            "min_music_files": (0, 1000, "Music files that make a folder without videos worth keeping", 1),
            "min_image_files": (0, 1000, "Images that make a folder without videos worth keeping", 1),
            "min_documents": (0, 1000, "Documents that make a folder without videos worth keeping", 1),
            "min_sample_size_mb": (1, 10000, "Minimum sample size", 50),
            "min_video_duration_seconds": (0, 3600, "Minimum video duration", 10),
            "quarantine_retention_days": (0, 3650, "Quarantine retention days", 14),
            "max_sample_duration_seconds": (0, 7200, "Maximum sample duration", 300),
            "quarantine_warn_mb": (0, 10_000_000, "Quarantine warning size (MB)", 20480),
            "max_log_files": (1, 100, "Maximum log files", 3),
            "max_runtime_hours": (1, 168, "Maximum runtime hours", 48),
            "max_videos_per_folder": (1, 10000, "Maximum videos per folder", 500),
            "max_subfolder_depth": (1, 50, "Maximum subfolder depth", 20),
            "stuck_timeout_hours": (1, 24, "Stuck timeout hours", 3),
            "tool_stall_seconds": (10, 86400, "Tool stall timeout seconds", 120),
            "vhealth_reverify_percent": (0, 100, "vhealth incremental re-verify percent", 5),
            "file_delete_max_attempts": (1, 100, "File deletion attempts", 5),
            "file_delete_retry_delay": (1, 3600, "File deletion retry delay", 1),
            "folder_delete_max_attempts": (1, 100, "Folder deletion attempts", 2),
            "folder_delete_retry_delay": (1, 3600, "Folder deletion retry delay", 5),
            "file_lock_wait_attempts": (1, 1000, "File lock wait attempts", 10),
            "file_lock_wait_delay": (1, 3600, "File lock wait delay", 1),
            "archive_extraction_loop_limit": (1, 10000, "Archive extraction loop limit", 100),
            "max_archive_entries": (0, 1_000_000, "Maximum entries allowed in an archive", 50000),
            "max_decompression_ratio": (0, 10_000, "Maximum unpacked-to-archive size ratio", 100),
        }

        for field, (min_val, max_val, _display_name, example) in numeric_fields.items():
            if field in config:
                value = config[field]
                if not isinstance(value, int) or isinstance(value, bool):
                    errors.append(
                        f"ERROR: Invalid config value\n"
                        f"  Field: {field}\n"
                        f"  Value: {repr(value)} ({type(value).__name__})\n"
                        f"  Expected: number (integer)\n"
                        f"  Example: {example}\n"
                        f"  Valid range: {min_val} to {max_val}"
                    )
                elif value < min_val or value > max_val:
                    errors.append(
                        f"ERROR: Invalid config value\n"
                        f"  Field: {field}\n"
                        f"  Value: {value}\n"
                        f"  Expected: number between {min_val} and {max_val}\n"
                        f"  Example: {example}"
                    )

        layout = config.get("output_layout")
        if "output_layout" in config and (not isinstance(layout, str) or not layout.strip()):
            errors.append(
                "ERROR: Invalid config value\n"
                "  Field: output_layout\n"
                f"  Value: {layout!r}\n"
                '  Expected: a preset ("flat", "release", "movies", "tv", "auto") or a template string\n'
                '  Example: "auto"'
            )
        elif isinstance(layout, str) and layout.strip() and layout.strip() not in LAYOUT_PRESETS:
            try:
                parsed = list(string.Formatter().parse(layout))
            except ValueError as exc:
                errors.append(
                    "ERROR: Invalid config value\n"
                    "  Field: output_layout\n"
                    f"  Value: {layout!r}\n"
                    f"  Problem: invalid format template ({exc})"
                )
            else:
                unknown_fields = [
                    fname.split(".", 1)[0].split("[", 1)[0]
                    for _, fname, _, _ in parsed
                    if fname is not None and fname.split(".", 1)[0].split("[", 1)[0] not in _KNOWN_LAYOUT_FIELDS
                ]
                if unknown_fields:
                    errors.append(
                        "ERROR: Invalid config value\n"
                        "  Field: output_layout\n"
                        f"  Value: {layout!r}\n"
                        f"  Problem: unknown template field(s): {', '.join(unknown_fields)}"
                    )
        for flag in ("deobfuscate_names", "keep_subtitles", "dedupe_same_title", "allow_legacy_7z"):
            if flag in config and not isinstance(config[flag], bool):
                errors.append(
                    f"ERROR: Invalid config value\n  Field: {flag}\n  Value: {config[flag]!r}\n  Expected: true or false"
                )

        if "delete_mode" in config and config["delete_mode"] not in ("quarantine", "trash", "permanent"):
            errors.append(
                "ERROR: Invalid config value\n"
                "  Field: delete_mode\n"
                f"  Value: {config['delete_mode']!r}\n"
                '  Expected: "quarantine", "trash" or "permanent"\n'
                '  Example: "quarantine"'
            )

        # Validate extension list fields (must be lists of dot-prefixed strings)
        extension_fields = {
            "video_extensions": [".mp4", ".mkv", ".avi"],
            "music_extensions": [".mp3", ".flac", ".wav"],
            "image_extensions": [".jpg", ".png", ".gif"],
            "document_extensions": [".pdf", ".doc", ".txt"],
            "removable_extensions": [".nfo", ".sfv", ".txt"],
            "dangerous_extensions": [".exe", ".lnk", ".scr"],
            "incomplete_download_markers": [".!qB", ".part", ".crdownload"],
        }

        # Validate name/pattern list fields (plain strings, no leading dot required)
        name_list_fields = {
            "sample_folder_names": ["sample", "proof"],
            "junk_name_patterns": ["RARBG*.txt", "Thumbs.db"],
        }

        for field, examples in {**extension_fields, **name_list_fields}.items():
            if field in config:
                value = config[field]
                if not isinstance(value, list):
                    errors.append(
                        f"ERROR: Invalid config value\n"
                        f"  Field: {field}\n"
                        f"  Value: {repr(value)} ({type(value).__name__})\n"
                        f"  Expected: list of strings\n"
                        f"  Example: {examples}"
                    )
                elif not _is_str_list(value):
                    errors.append(
                        f"ERROR: Invalid config value\n"
                        f"  Field: {field}\n"
                        f"  Problem: List contains non-string values\n"
                        f"  Expected: All entries must be strings\n"
                        f"  Example: {examples}"
                    )
                elif field in extension_fields and not all(ext.startswith(".") for ext in value):
                    errors.append(
                        f"ERROR: Invalid config value\n"
                        f"  Field: {field}\n"
                        f"  Problem: Extensions must start with '.'\n"
                        f"  Example: {examples} (note the dots)"
                    )

        # Validate tool_paths (if present)
        if "tool_paths" in config:
            tool_paths = config["tool_paths"]
            if not isinstance(tool_paths, dict):
                errors.append("tool_paths must be a dictionary")
            else:
                for tool, paths in cast(dict[str, Any], tool_paths).items():
                    if not isinstance(paths, list):
                        errors.append(f"tool_paths['{tool}'] must be a list of paths")
                    elif not _is_str_list(paths):
                        errors.append(f"tool_paths['{tool}'] must contain only strings")

        # Validate string fields
        if "log_folder" in config:
            log_folder = config["log_folder"]
            if not isinstance(log_folder, str):
                errors.append(f"log_folder must be a string, got {type(log_folder).__name__}")
            elif not log_folder.strip():
                errors.append("log_folder must be a non-empty string")
            elif "\x00" in log_folder:
                errors.append("log_folder must not contain null bytes")

        if "animations" in config and config["animations"] not in ("auto", "off", "light", "full"):
            errors.append(
                "ERROR: Invalid config value\n"
                "  Field: animations\n"
                f"  Value: {config['animations']!r}\n"
                '  Expected: "auto", "off", "light", or "full"'
            )
        if "no_color" in config and not isinstance(config["no_color"], bool):
            errors.append(
                f"ERROR: Invalid config value\n  Field: no_color\n  Value: {config['no_color']!r}\n  Expected: true or false"
            )

        self._warn_unknown_keys(config)
        return (len(errors) == 0, errors)

    @classmethod
    def validate_dict(cls, config: dict[str, Any]) -> tuple[bool, list[str]]:
        """Validate a parsed JSON configuration dictionary without loading defaults from disk."""
        validator = cls.__new__(cls)
        return validator._validate_config(config)

    @classmethod
    def unknown_key_warnings(cls, config: dict[str, Any]) -> list[str]:
        """Return warning messages for unknown or removed config keys without printing."""
        removed = {
            "settle_minutes": "no longer used",
            "notify": "no longer used",
        }
        # tool_paths, animations, and no_color are supported optional keys without mandatory defaults.
        known = set(cls.DEFAULT_CONFIG) | {"tool_paths", "animations", "no_color", "allow_legacy_7z"}
        warnings: list[str] = []
        for key in sorted(config):
            if key in known:
                continue
            if key in removed:
                warnings.append(f"Config key '{key}' is {removed[key]}.")
                continue
            matches = difflib.get_close_matches(key, sorted(known), n=1, cutoff=0.6)
            hint = f" Did you mean '{matches[0]}'?" if matches else ""
            warnings.append(f"Unknown config key '{key}'.{hint}")
        return warnings

    def _warn_unknown_keys(self, config: dict[str, Any]) -> None:
        """Warn about keys that are not in the defaults. Do not block loading."""
        for message in self.unknown_key_warnings(config):
            print(f"WARNING: {message}")

    def validate_tool_paths(self) -> tuple[bool, list[str]]:
        """
        Validate that configured tool paths exist and are executable.

        Returns:
            Tuple of (all_valid, error_messages)
        """
        errors: list[str] = []
        tool_paths = self.config.get("tool_paths", {})
        if not isinstance(tool_paths, dict):
            return False, ["tool_paths must be a dictionary"]

        for tool_name, paths in cast(dict[str, Any], tool_paths).items():
            if not _is_str_list(paths):
                continue  # Already caught by _validate_config

            str_paths = paths
            unsafe_relative = [
                path_str
                for path_str in str_paths
                if not Path(path_str).is_absolute()
                and ("/" in path_str or "\\" in path_str or path_str.startswith("."))
            ]
            if unsafe_relative:
                errors.append(
                    f"Tool '{tool_name}' has unsafe relative executable path(s): {', '.join(unsafe_relative)}\n"
                    "  Fix: Use an absolute path or a command name that resolves from PATH"
                )
                continue

            found_valid = False
            for path_str in str_paths:
                path = Path(path_str)
                if path.is_absolute() and path.exists():
                    found_valid = True
                    break
                if not path.is_absolute():
                    resolved_cmd = (
                        shutil.which(path_str) if shutil.which is not _REAL_SHUTIL_WHICH else safe_which(path_str)
                    )
                    if resolved_cmd:
                        found_valid = True
                        break

            if not found_valid:
                errors.append(
                    f"Tool '{tool_name}' not found at any configured path:\n"
                    f"  Paths tried: {', '.join(str_paths)}\n"
                    f"  Fix: Install {tool_name} or update tool_paths['{tool_name}'] in config.json"
                )

        return (len(errors) == 0, errors)

    @property
    def video_extensions(self) -> list[str]:
        """Get list of video file extensions."""
        return self._get_str_list("video_extensions", cast(list[str], self.DEFAULT_CONFIG["video_extensions"]))

    @property
    def image_extensions(self) -> list[str]:
        """Get list of image file extensions."""
        return self._get_str_list("image_extensions", cast(list[str], self.DEFAULT_CONFIG["image_extensions"]))

    @property
    def removable_extensions(self) -> list[str]:
        """Get list of removable file extensions."""
        return self._get_str_list("removable_extensions", cast(list[str], self.DEFAULT_CONFIG["removable_extensions"]))

    @property
    def music_extensions(self) -> list[str]:
        """Get list of music file extensions."""
        return self._get_str_list("music_extensions", cast(list[str], self.DEFAULT_CONFIG["music_extensions"]))

    @property
    def document_extensions(self) -> list[str]:
        """Get list of document file extensions."""
        return self._get_str_list("document_extensions", cast(list[str], self.DEFAULT_CONFIG["document_extensions"]))

    @property
    def min_music_files(self) -> int:
        """Get minimum number of music files to preserve folder."""
        return self._get_int("min_music_files", 1)

    @property
    def min_image_files(self) -> int:
        """Get minimum number of image files to preserve folder."""
        return self._get_int("min_image_files", 1)

    @property
    def min_documents(self) -> int:
        """Get minimum number of documents to preserve folder."""
        return self._get_int("min_documents", 1)

    @property
    def min_video_duration_seconds(self) -> int:
        """Videos shorter than this many seconds are previews or samples and are removed. 0 disables."""
        return self._get_int("min_video_duration_seconds", 10)

    @property
    def delete_mode(self) -> str:
        """quarantine (default, reversible), trash, or permanent."""
        return self._get_str("delete_mode", "quarantine")

    @property
    def quarantine_retention_days(self) -> int:
        """Days to keep quarantined runs before purging them; 0 keeps them."""
        return self._get_int("quarantine_retention_days", 14)

    @property
    def quarantine_warn_mb(self) -> int:
        """unpackr-doctor warns when the quarantine grows past this size."""
        return self._get_int("quarantine_warn_mb", 20480)

    @property
    def max_log_files(self) -> int:
        """Get maximum number of log files to keep."""
        return self._get_int("max_log_files", 3)

    @property
    def log_folder(self) -> str:
        """Get log folder path."""
        return self._get_str("log_folder", "logs")

    @property
    def max_runtime_hours(self) -> int:
        """Get maximum runtime in hours."""
        return self._get_int("max_runtime_hours", 48)

    @property
    def max_videos_per_folder(self) -> int:
        """Get maximum videos per folder safety limit."""
        return self._get_int("max_videos_per_folder", 500)

    @property
    def max_subfolder_depth(self) -> int:
        """Get maximum subfolder recursion depth."""
        return self._get_int("max_subfolder_depth", 20)

    @property
    def stuck_timeout_hours(self) -> int:
        """Get stuck detection timeout in hours."""
        return self._get_int("stuck_timeout_hours", 3)

    @property
    def tool_stall_seconds(self) -> int:
        """Seconds without tool progress before declaring a subprocess stalled."""
        return self._get_int("tool_stall_seconds", 120)

    @property
    def vhealth_reverify_percent(self) -> int:
        """Percentage of ledger-cached videos to re-verify on each incremental vhealth scan."""
        return self._get_int("vhealth_reverify_percent", 5)

    @property
    def file_delete_max_attempts(self) -> int:
        """Get maximum attempts for deleting a file."""
        return self._get_int("file_delete_max_attempts", 5)

    @file_delete_max_attempts.setter
    def file_delete_max_attempts(self, value: int) -> None:
        self.set("file_delete_max_attempts", value)

    @property
    def file_delete_retry_delay(self) -> int:
        """Get initial file deletion retry delay in seconds."""
        return self._get_int("file_delete_retry_delay", 1)

    @file_delete_retry_delay.setter
    def file_delete_retry_delay(self, value: int) -> None:
        self.set("file_delete_retry_delay", value)

    @property
    def folder_delete_max_attempts(self) -> int:
        """Get maximum attempts for deleting a folder."""
        return self._get_int("folder_delete_max_attempts", 2)

    @folder_delete_max_attempts.setter
    def folder_delete_max_attempts(self, value: int) -> None:
        self.set("folder_delete_max_attempts", value)

    @property
    def folder_delete_retry_delay(self) -> int:
        """Get folder deletion retry delay in seconds."""
        return self._get_int("folder_delete_retry_delay", 5)

    @folder_delete_retry_delay.setter
    def folder_delete_retry_delay(self, value: int) -> None:
        self.set("folder_delete_retry_delay", value)

    @property
    def file_lock_wait_attempts(self) -> int:
        """Get maximum checks while waiting for a file lock."""
        return self._get_int("file_lock_wait_attempts", 10)

    @file_lock_wait_attempts.setter
    def file_lock_wait_attempts(self, value: int) -> None:
        self.set("file_lock_wait_attempts", value)

    @property
    def file_lock_wait_delay(self) -> int:
        """Get delay between file lock checks in seconds."""
        return self._get_int("file_lock_wait_delay", 1)

    @file_lock_wait_delay.setter
    def file_lock_wait_delay(self, value: int) -> None:
        self.set("file_lock_wait_delay", value)

    @property
    def archive_extraction_loop_limit(self) -> int:
        """Get the maximum archive extraction loop iterations."""
        return self._get_int("archive_extraction_loop_limit", 100)

    @archive_extraction_loop_limit.setter
    def archive_extraction_loop_limit(self, value: int) -> None:
        self.set("archive_extraction_loop_limit", value)

    def _get_str_list(self, key: str, default: list[str]) -> list[str]:
        value = self.config.get(key, default)
        if _is_str_list(value):
            return value
        return default

    def _get_int(self, key: str, default: int) -> int:
        value = self.config.get(key, default)
        return value if isinstance(value, int) and not isinstance(value, bool) else default

    def _get_str(self, key: str, default: str) -> str:
        value = self.config.get(key, default)
        return value if isinstance(value, str) else default
