"""
Unpackr Doctor - Diagnostic tool to check system health and configuration.
Run this to verify everything is set up correctly before processing.
"""

import argparse
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal, TypedDict, cast

from colorama import Fore, Style, init

from unpackr.bundled import config_dir as bundled_config_dir
from unpackr.utils.cli_runtime import configure_windows_console_utf8, existing_file_path
from unpackr.utils.filesystem_policy import probe_filesystem
from unpackr.utils.platform_support import (
    detect_running_helpers,
    example_destination_path,
    example_source_path,
    merge_tool_candidates,
    package_manager_install_hint,
    platform_label,
    safe_which,
    tool_missing_hint,
)
from unpackr.utils.presentation import argument_parser_kwargs, ascii_marks, format_bytes, paint, quote_cli_path
from unpackr.version import MIN_PYTHON, __version__

init(autoreset=True)

type Version = tuple[int, ...]


def _mark(kind: str, text: str) -> str:
    """ok / warn / fail. Words, with no escapes, when the terminal cannot show glyphs."""
    if ascii_marks():
        label = {"ok": "ok", "warn": "warn", "fail": "fail"}.get(kind, "warn")
        return f"{label} {text}"
    role = {"ok": "success", "warn": "warning", "fail": "error"}.get(kind, "warning")
    glyph = {"ok": "✓", "warn": "⚠", "fail": "✗"}.get(kind, "⚠")
    return paint(role, f"{glyph} {text}")


class DoctorCounts(TypedDict):
    passed: int
    warnings: int
    issues: int


class DoctorReport(TypedDict):
    """The `unpackr-doctor --json` contract (see docs/DOCTOR_JSON.md)."""

    timestamp_utc: str
    exit_code: int
    status: Literal["ready", "blocked"]
    counts: DoctorCounts
    passed: list[str]
    warnings: list[str]
    issues: list[str]
    recommended_actions: list[str]


class UnpackrDoctor:
    """Diagnostic tool for Unpackr setup."""

    MIN_TOOL_VERSIONS: ClassVar[dict[str, Version]] = {
        "7z": (25, 1),
        "par2": (0, 8, 1),
        "ffmpeg": (4, 4),
    }
    LEGACY_SEVENZIP_MIN_VERSION: ClassVar[Version] = (22, 0)

    def __init__(
        self,
        config_path: Path | None = None,
        source: Path | None = None,
        destination: Path | None = None,
    ) -> None:
        self.config_path = config_path
        self.source = source
        self.destination = destination
        self.issues: list[str] = []
        self.warnings: list[str] = []
        self.passed: list[str] = []

    def _target_paths(self) -> list[tuple[str, Path]]:
        """Return named target directories to probe (--source / --destination, or cwd)."""
        targets: list[tuple[str, Path]] = []
        seen: set[Path] = set()
        for label, raw in (("source", self.source), ("destination", self.destination)):
            if raw is None:
                continue
            probe = raw if raw.is_dir() else (raw.parent if not raw.exists() and raw.parent.is_dir() else raw)
            resolved = probe.resolve(strict=False)
            if resolved not in seen:
                seen.add(resolved)
                targets.append((label, probe))
        return targets or [("current directory", Path.cwd())]

    def _config_file(self) -> Path:
        """Return the explicit config path or the bundled default."""
        return self.config_path or bundled_config_dir() / "config.json"

    def _step(self, number: int) -> str:
        total = 10 + (1 if self.source is not None else 0)
        return f"{Fore.YELLOW}[{number}/{total}]{Style.RESET_ALL}"

    def print_header(self) -> None:
        """Print diagnostic header."""
        print(f"\n{Fore.CYAN}{'=' * 60}{Style.RESET_ALL}")
        print(f"{Fore.CYAN}Unpackr Doctor - System Diagnostic{Style.RESET_ALL}")
        print(f"{Style.DIM}Checks runtime, tools, config, and safety prerequisites{Style.RESET_ALL}")
        print(f"{Fore.CYAN}{'=' * 60}{Style.RESET_ALL}\n")

    def _build_recommended_actions(self) -> list[str]:
        """Generate actionable remediation steps from current findings."""
        actions: list[str] = []
        issue_text = " ".join(self.issues).lower()
        warning_text = " ".join(self.warnings).lower()

        if "python version too old" in issue_text:
            actions.append(f"Install Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ and run doctor again.")
        if "7-zip not found" in issue_text:
            actions.append(tool_missing_hint("7z", include_recipe=False))
        if "7-zip version too old" in issue_text:
            actions.append("Upgrade 7-Zip/7zz to 25.01+ (fixes symlink extraction CVEs).")
        if "par2cmdline not found" in issue_text or "par2cmdline not found" in warning_text:
            actions.append(tool_missing_hint("par2", include_recipe=False))
        if "par2cmdline version too old" in warning_text:
            actions.append("Upgrade par2cmdline to 0.8.1+ for stable repair behavior.")
        if "missing packages:" in issue_text:
            actions.append(
                "Install Unpackr with `uv tool install .` from a checkout, or `uv tool install git+https://github.com/blisspixel/unpackr`."
            )
        if "config" in issue_text and "json" in issue_text:
            actions.append(f"Fix the active config file: `{self._config_file()}`.")
        if "write permissions" in issue_text:
            actions.append("Run from a writable directory or adjust folder permissions.")
        if "disk space" in issue_text or "gb free" in issue_text or "gib free" in issue_text:
            actions.append("Free disk space before processing large archives.")
        if "ffmpeg not found" in warning_text:
            actions.append(tool_missing_hint("ffmpeg", include_recipe=False))
        if "ffmpeg version too old" in warning_text:
            actions.append("Upgrade ffmpeg to 4.4+ for expected validation support.")

        # Platform recipe once when any external tool is missing/outdated.
        if any(
            token in issue_text or token in warning_text
            for token in ("7-zip not found", "par2cmdline not found", "ffmpeg not found")
        ):
            actions.append(f"{platform_label()} package hint: {package_manager_install_hint()}")

        if not self.issues:
            source = quote_cli_path(self.source) if self.source is not None else example_source_path()
            destination = (
                quote_cli_path(self.destination) if self.destination is not None else example_destination_path()
            )
            actions.append(f"Preview a run: unpackr --dry-run --source {source} --destination {destination}")
        else:
            actions.append("Re-run `unpackr-doctor` and confirm zero issues before live run.")
        return actions

    def check_python_version(self) -> None:
        """Check Python version."""
        print(f"{self._step(1)} Checking Python version...", end=" ")
        version = sys.version_info
        need = f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}+"
        if (version.major, version.minor) >= MIN_PYTHON:
            print(_mark("ok", f"Python {version.major}.{version.minor}.{version.micro}"))
            self.passed.append("Python version")
        else:
            print(_mark("fail", f"Python {version.major}.{version.minor} (need {need})"))
            self.issues.append("Python version too old")

    def check_dependencies(self) -> None:
        """Check required Python packages."""
        print(f"{self._step(2)} Checking Python dependencies...", end=" ")
        required = ["tqdm", "psutil", "colorama"]
        missing: list[str] = []

        for package in required:
            try:
                __import__(package)
            except ImportError:
                missing.append(package)

        if not missing:
            print(_mark("ok", "All packages installed"))
            self.passed.append("Python dependencies")
        else:
            print(_mark("fail", f"Missing: {', '.join(missing)}"))
            self.issues.append(f"Missing packages: {', '.join(missing)}")
            print(f"  {Style.DIM}Fix: python -m pip install {' '.join(missing)}{Style.RESET_ALL}")

    def check_config_file(self) -> None:
        """Check config file exists and is valid."""
        print(f"{self._step(3)} Checking configuration file...", end=" ")
        config_path = self._config_file()

        if not config_path.exists():
            print(_mark("fail", "Config file not found"))
            self.issues.append("Missing config.json")
            return

        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)

            if not isinstance(config, dict):
                print(_mark("fail", "Config must contain a JSON object"))
                self.issues.append("Config file must contain a JSON object")
                return

            # Check for required keys
            required_keys = ["tool_paths", "video_extensions", "removable_extensions"]
            missing_keys = [k for k in required_keys if k not in config]

            from unpackr.core.config import Config

            valid_schema, schema_errors = Config.validate_dict(cast(dict[str, object], config))
            key_warnings = Config.unknown_key_warnings(cast(dict[str, object], config))
            for warn_msg in key_warnings:
                if warn_msg not in self.warnings:
                    self.warnings.append(warn_msg)
            if not valid_schema:
                first_err = schema_errors[0].splitlines()[0] if schema_errors else "Invalid config values"
                print(_mark("fail", first_err))
                self.issues.append(f"Config validation failed: {first_err}")
            elif missing_keys:
                print(_mark("warn", f"Missing keys: {', '.join(missing_keys)}"))
                self.warnings.append(f"Config missing keys: {', '.join(missing_keys)}")
            elif key_warnings:
                print(_mark("warn", key_warnings[0]))
            else:
                print(_mark("ok", "Valid configuration"))
                self.passed.append("Configuration file")

        except json.JSONDecodeError as e:
            print(_mark("fail", f"Invalid JSON: {e}"))
            self.issues.append("Config file has invalid JSON")
        except OSError as e:
            print(_mark("fail", f"Cannot read config: {e}"))
            self.issues.append("Config file cannot be read")

    def check_tool(self, tool_name: str, commands: Sequence[str], critical: bool = True) -> tuple[bool, str | None]:
        """Check if external tool is available without executing relative CWD binaries."""
        for cmd in commands:
            candidate = (cmd or "").strip()
            if not candidate:
                continue
            path_obj = Path(candidate)
            if path_obj.is_absolute():
                resolved = candidate if path_obj.is_file() else ""
            elif os.sep in candidate or "/" in candidate or candidate.startswith("."):
                # Refuse relative filesystem paths (CWD hijacking protection).
                continue
            else:
                resolved = safe_which(candidate)
            if not resolved:
                continue
            try:
                test_cmd = [resolved]
                if tool_name == "ffmpeg":
                    test_cmd.append("-version")
                elif tool_name == "par2":
                    test_cmd.append("-V")
                proc = subprocess.run(test_cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=2)
                rc = getattr(proc, "returncode", None)
                try:
                    crashed = rc is not None and (rc < 0 or rc in (126, 127))
                except TypeError:
                    crashed = False
                if crashed:
                    continue
                return True, resolved
            except OSError, ValueError, subprocess.TimeoutExpired:  # missing, not executable, malformed, or hung
                continue

        return False, None

    @staticmethod
    def _extract_version_tuple(text: str) -> Version | None:
        """Extract numeric version tuple from arbitrary tool output."""
        match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
        if not match:
            return None
        major = int(match.group(1))
        minor = int(match.group(2))
        patch = int(match.group(3)) if match.group(3) is not None else 0
        return (major, minor, patch)

    @staticmethod
    def _is_version_at_least(found: Version, minimum: Version) -> bool:
        """Compare versions using zero-padded tuple semantics."""
        max_len = max(len(found), len(minimum))
        found_norm = found + (0,) * (max_len - len(found))
        min_norm = minimum + (0,) * (max_len - len(minimum))
        return found_norm >= min_norm

    @staticmethod
    def _format_version(version: Version) -> str:
        """Format version tuple for display."""
        if len(version) >= 3 and version[2] == 0:
            return f"{version[0]}.{version[1]}"
        return ".".join(str(v) for v in version)

    def _get_tool_version(self, tool_name: str, tool_path: str) -> Version | None:
        """Best-effort runtime version check for external tools."""
        command = [tool_path]
        if tool_name == "ffmpeg":
            command.append("-version")
        elif tool_name == "par2":
            # par2cmdline 1.x prints only usage without -V.
            command.append("-V")
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=3,
            )
        except OSError, subprocess.TimeoutExpired:
            return None

        combined = f"{result.stdout}\n{result.stderr}"
        return self._extract_version_tuple(combined)

    def _check_tool_min_version(
        self,
        tool_name: str,
        display_name: str,
        tool_path: str,
        critical: bool,
        *,
        allow_legacy_7z: bool = False,
    ) -> None:
        """Enforce minimum supported version policy for a detected tool."""
        minimum = self.MIN_TOOL_VERSIONS.get(tool_name)
        if minimum is None:
            return

        found = self._get_tool_version(tool_name, tool_path)
        if found is None:
            self.warnings.append(f"{display_name} version could not be detected")
            return

        if self._is_version_at_least(found, minimum):
            # Fold the version into the tool's own entry so each check counts once.
            label = f"{display_name} {self._format_version(found)}"
            self.passed = [label if entry == display_name else entry for entry in self.passed]
            return

        found_text = self._format_version(found)
        min_text = self._format_version(minimum)
        if tool_name == "7z" and allow_legacy_7z and self._is_version_at_least(found, self.LEGACY_SEVENZIP_MIN_VERSION):
            self.warnings.append(
                f"{display_name} {found_text} allowed via allow_legacy_7z (upgrade to {min_text}+ recommended)"
            )
            print(f"    {_mark('warn', f'Version {found_text} allowed via allow_legacy_7z ({min_text}+ recommended)')}")
            return
        if critical:
            self.passed = [entry for entry in self.passed if entry != display_name]
            self.issues.append(f"{display_name} version too old: {found_text} (need {min_text}+)")
            print(f"    {_mark('fail', f'Version {found_text} is too old (need {min_text}+)')}")
        else:
            self.warnings.append(f"{display_name} version too old: {found_text} (need {min_text}+)")
            print(f"    {_mark('warn', f'Version {found_text} is below recommended {min_text}+')}")

    def check_external_tools(self) -> None:
        """Check external tools (7z, par2, ffmpeg)."""
        print(f"{self._step(4)} Checking external tools...")

        # Load config to get tool paths
        config_path = self._config_file()
        tool_paths: dict[str, object] = {}
        allow_legacy_7z = False
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
            if isinstance(config, dict):
                configured = cast(dict[str, object], config).get("tool_paths", {})
                if isinstance(configured, dict):
                    tool_paths = cast(dict[str, object], configured)
                allow_legacy_7z = bool(cast(dict[str, object], config).get("allow_legacy_7z", False))
        except OSError, json.JSONDecodeError, AttributeError, TypeError:
            pass

        # Check 7-Zip
        print(f"  {Style.DIM}7-Zip:{Style.RESET_ALL} ", end="")
        commands = merge_tool_candidates(tool_paths.get("7z"), "7z")

        found, path = self.check_tool("7z", commands, critical=True)
        if found and path:
            print(_mark("ok", f"Found at: {path}"))
            self.passed.append("7-Zip")
            self._check_tool_min_version("7z", "7-Zip", path, critical=True, allow_legacy_7z=allow_legacy_7z)
        else:
            print(_mark("fail", "Not found (CRITICAL)"))
            self.issues.append("7-Zip not found - required for archive extraction")
            print(f"    {Style.DIM}{tool_missing_hint('7z')}{Style.RESET_ALL}")

        # Check par2
        print(f"  {Style.DIM}par2cmdline:{Style.RESET_ALL} ", end="")
        commands = merge_tool_candidates(tool_paths.get("par2"), "par2")

        found, path = self.check_tool("par2", commands, critical=True)
        if found and path:
            print(_mark("ok", f"Found at: {path}"))
            self.passed.append("par2cmdline")
            self._check_tool_min_version("par2", "par2cmdline", path, critical=False)
        else:
            print(
                _mark(
                    "warn",
                    "Not found (recommended - damaged or renamed volumes cannot be repaired; "
                    "archives still extract and 7-Zip checks every file's CRC)",
                )
            )
            self.warnings.append(
                "par2cmdline not found - damaged or renamed volumes cannot be repaired (archives still extract)"
            )
            print(f"    {Style.DIM}{tool_missing_hint('par2')}{Style.RESET_ALL}")

        # Check ffmpeg
        print(f"  {Style.DIM}ffmpeg:{Style.RESET_ALL} ", end="")
        commands = merge_tool_candidates(tool_paths.get("ffmpeg"), "ffmpeg")

        found, path = self.check_tool("ffmpeg", commands, critical=False)
        if found and path:
            print(_mark("ok", f"Found at: {path}"))
            self.passed.append("ffmpeg")
            self._check_tool_min_version("ffmpeg", "ffmpeg", path, critical=False)
        else:
            print(_mark("warn", "Not found (optional - video validation disabled)"))
            self.warnings.append("ffmpeg not found - video validation will be skipped")
            print(f"    {Style.DIM}{tool_missing_hint('ffmpeg')}{Style.RESET_ALL}")

    def check_write_permissions(self) -> None:
        """Check write permissions in configured target directories (or cwd)."""
        print(f"{self._step(5)} Checking write permissions...", end=" ")

        targets = self._target_paths()
        failed: list[str] = []
        for label, target_dir in targets:
            try:
                with tempfile.NamedTemporaryFile(prefix=".unpackr-doctor-", dir=target_dir):
                    pass
            except Exception as e:
                failed.append(f"{label} ({target_dir}): {e}")
                self.issues.append(f"No write permissions in {label}: {target_dir}")
        if not failed:
            if len(targets) == 1 and targets[0][0] == "current directory":
                print(_mark("ok", "Can write to current directory"))
            else:
                names = ", ".join(lbl for lbl, _ in targets)
                print(_mark("ok", f"Can write to {names}"))
            self.passed.append("Write permissions")
        else:
            print(_mark("fail", f"Cannot write ({failed[0]})"))

    def check_filesystem_quirks(self) -> None:
        """Probe case sensitivity, symlink, and non-ASCII filename support."""
        print(f"{self._step(6)} Checking filesystem quirks...", end=" ")
        targets = self._target_paths()
        try:
            summaries: list[str] = []
            for label, target_dir in targets:
                probe = probe_filesystem(target_dir)
                bits = [
                    f"case_sensitive={probe.case_sensitive}",
                    f"symlinks={probe.supports_symlinks}",
                    f"non_ascii={probe.supports_non_ascii_names}",
                ]
                prefix = f"{label}: " if len(targets) > 1 or targets[0][0] != "current directory" else ""
                summaries.append(f"{prefix}{', '.join(bits)}")
                if not probe.case_sensitive:
                    self.warnings.append(
                        f"{label.capitalize()} is case-insensitive; names that differ only by case can collide"
                        if targets[0][0] != "current directory"
                        else "Working directory is case-insensitive; names that differ only by case can collide"
                    )
                if not probe.supports_symlinks:
                    self.warnings.append(
                        f"Symlink creation unavailable on {label}; junction/symlink refusal still applies to existing links"
                        if targets[0][0] != "current directory"
                        else "Symlink creation unavailable here; junction/symlink refusal still applies to existing links"
                    )
                if not probe.supports_non_ascii_names:
                    self.warnings.append(
                        f"{label.capitalize()} rejected non-ASCII test names; prefer ASCII-safe filenames"
                        if targets[0][0] != "current directory"
                        else "Filesystem rejected non-ASCII test names; prefer ASCII-safe filenames"
                    )
            print(_mark("ok", "; ".join(summaries)))
            self.passed.append("Filesystem probe")
        except Exception as e:
            print(_mark("warn", f"Could not probe: {e}"))
            self.warnings.append("Filesystem quirk probe failed")

    def check_disk_space(self) -> None:
        """Check available disk space."""
        print(f"{self._step(7)} Checking disk space...", end=" ")
        targets = self._target_paths()
        try:
            import shutil

            ok_msgs: list[str] = []
            had_issue = False
            for label, target_dir in targets:
                _total, _used, free = shutil.disk_usage(target_dir)
                free_gib = free // (2**30)
                prefix = f"{label}: " if len(targets) > 1 or targets[0][0] != "current directory" else ""
                if free_gib > 10:
                    ok_msgs.append(f"{prefix}{free_gib} GiB available")
                elif free_gib > 5:
                    ok_msgs.append(f"{prefix}{free_gib} GiB available (getting low)")
                    self.warnings.append(f"Only {free_gib} GiB free" + (f" on {label}" if prefix else ""))
                else:
                    had_issue = True
                    self.issues.append(
                        f"Only {free_gib} GiB free" + (f" on {label}" if prefix else "") + " - may not be enough"
                    )
                    print(_mark("fail", f"{prefix}{free_gib} GiB available (very low!)"))
            if not had_issue:
                print(_mark("ok", "; ".join(ok_msgs)))
                self.passed.append("Disk space")
        except Exception:
            print(_mark("warn", "Could not check"))

    def check_comments_file(self) -> None:
        """Comments are decoration. A missing or empty file is a log line, not a diagnostic step."""
        config_dir = self._config_file().parent
        bundled_dir = bundled_config_dir()
        candidates = [
            config_dir / "comments.json",
            config_dir / "comments.sample.json",
            bundled_dir / "comments.sample.json",
        ]
        comments_path = next((path for path in candidates if path.is_file()), None)
        if comments_path is None:
            logging.info("No comments file; easter eggs disabled")
            return
        try:
            with open(comments_path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                logging.info("Comments file is not usable: expected an object")
                return
            comments = cast(dict[str, object], data).get("comments", [])
            if not comments:
                logging.info("Comments file is empty; easter eggs disabled")
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logging.info(f"Comments file is not usable: {exc}")

    def check_core_modules(self) -> None:
        """Check core Python modules are present."""
        print(f"{self._step(8)} Checking core modules...", end=" ")
        required_modules = [
            "unpackr.core.config",
            "unpackr.core.file_handler",
            "unpackr.core.archive_processor",
            "unpackr.core.video_processor",
            "unpackr.utils.system_check",
            "unpackr.utils.safety",
        ]

        missing: list[str] = []
        for module in required_modules:
            try:
                __import__(module)
            except ImportError:
                missing.append(module)

        if not missing:
            print(_mark("ok", "All core modules found"))
            self.passed.append("Core modules")
        else:
            print(_mark("fail", f"Missing: {', '.join(missing)}"))
            self.issues.append(f"Missing modules: {', '.join(missing)}")

    def check_log_directory(self) -> None:
        """Check log directory can be created."""
        print(f"{self._step(9)} Checking log directory...", end=" ")
        log_folder = "logs"
        try:
            with open(self._config_file(), encoding="utf-8") as config_file:
                payload = json.load(config_file)
            configured_log_folder: object = (
                cast(dict[str, object], payload).get("log_folder") if isinstance(payload, dict) else None
            )
            if (
                isinstance(configured_log_folder, str)
                and configured_log_folder.strip()
                and "\x00" not in configured_log_folder
            ):
                log_folder = configured_log_folder.strip()
        except OSError, json.JSONDecodeError, AttributeError, TypeError:
            pass

        from unpackr.core.logger import resolve_log_dir

        log_dir = resolve_log_dir(log_folder).resolve()

        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            print(_mark("ok", f"Log directory ready: {log_dir}"))
            self.passed.append("Log directory")
        except Exception as e:
            print(_mark("fail", f"Cannot create: {e}"))
            self.issues.append("Cannot create log directory")

    def check_running_processes(self) -> None:
        """Check for conflicting helper processes on the current platform."""
        print(f"{self._step(10)} Checking for process conflicts...", end=" ")

        try:
            conflicts = detect_running_helpers(["7-Zip", "par2"])
            if conflicts:
                print(_mark("warn", f"Running on {platform_label()}: {', '.join(conflicts)}"))
                self.warnings.append(
                    f"Processes running: {', '.join(conflicts)} (unpackr only stops helpers locked on its source folder)"
                )
            else:
                print(_mark("ok", f"No conflicts ({platform_label()})"))
                self.passed.append("Process check")
        except Exception:
            print(_mark("warn", "Could not check"))

    def check_quarantine(self) -> None:
        """Report quarantine size for --source and warn when it passes quarantine_warn_mb."""
        if self.source is None:
            return
        print(f"{self._step(11)} Checking quarantine in {self.source}...")
        if not self.source.is_dir():
            print(f"  {_mark('fail', f'Source directory not found: {self.source}')}")
            self.issues.append(f"Source directory not found: {self.source}")
            return
        from unpackr.core.config import Config
        from unpackr.core.remover import list_runs

        config_bad = any("config" in i.lower() for i in self.issues)
        config = Config(self.config_path) if (self.config_path and not config_bad) else Config()
        runs = list_runs(self.source)
        held_files = sum(r.quarantine_files for r in runs)
        held_bytes = sum(r.quarantine_bytes for r in runs)
        held_mib = held_bytes / (1024 * 1024)
        limit_mb = config.quarantine_warn_mb
        print(
            f"  mode: {config.delete_mode}, retention: {config.quarantine_retention_days} days, "
            f"held: {held_files} files, {format_bytes(held_bytes)} in {sum(1 for r in runs if r.quarantine_files)} run(s)"
        )
        if limit_mb and held_mib > limit_mb:
            self.warnings.append(
                f"Quarantine holds {format_bytes(held_bytes)} (over quarantine_warn_mb {limit_mb} MiB); "
                f"it is purged after quarantine_retention_days, or review with `unpackr runs --source {quote_cli_path(self.source)}`"
            )
        else:
            self.passed.append("Quarantine size")

    def print_summary(self) -> None:
        """Print diagnostic summary."""
        print(f"\n{paint('accent', '=' * 60)}")
        print(paint("accent", "Summary"))
        print(f"{paint('accent', '=' * 60)}\n")

        steps = 10 + (1 if self.source is not None else 0)
        print(
            _mark("ok", f"Passed: {len(self.passed)} checks in {steps} steps")
            + " "
            + paint("muted", "(the tools step checks 7-Zip, par2 and ffmpeg separately)")
        )
        print(_mark("warn", f"Warnings: {len(self.warnings)}"))
        print(_mark("fail", f"Issues: {len(self.issues)}"))
        status = paint("success", "READY") if not self.issues else paint("error", "BLOCKED")
        print(f"Status: {status}")

        bullet = "-" if ascii_marks() else "•"
        if self.warnings:
            print(f"\n{Fore.YELLOW}Warnings:{Style.RESET_ALL}")
            for w in self.warnings:
                print(f"  {bullet} {w}")

        if self.issues:
            print(f"\n{Fore.RED}Critical Issues:{Style.RESET_ALL}")
            for i in self.issues:
                print(f"  {bullet} {i}")
            print(f"\n{Fore.RED}Fix blocking issues before running Unpackr.{Style.RESET_ALL}")
        else:
            print(paint("success", "Ready."))

        actions = self._build_recommended_actions()
        if actions:
            print(f"\n{Fore.CYAN}Recommended Next Steps:{Style.RESET_ALL}")
            for idx, action in enumerate(actions, 1):
                print(f"  {idx}. {action}")

        print()

    def run(self) -> int:
        """Run all diagnostic checks."""
        self.print_header()

        self.check_python_version()
        self.check_dependencies()
        self.check_config_file()
        self.check_external_tools()
        self.check_write_permissions()
        self.check_filesystem_quirks()
        self.check_disk_space()
        self.check_comments_file()
        self.check_core_modules()
        self.check_log_directory()
        self.check_running_processes()
        self.check_quarantine()

        self.print_summary()

        # Return exit code
        return 0 if not self.issues else 1

    def to_dict(self, exit_code: int | None = None) -> DoctorReport:
        """Return diagnostic results as structured data."""
        if exit_code is None:
            exit_code = 0 if not self.issues else 1

        return {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "exit_code": exit_code,
            "status": "ready" if not self.issues else "blocked",
            "counts": {
                "passed": len(self.passed),
                "warnings": len(self.warnings),
                "issues": len(self.issues),
            },
            "passed": self.passed,
            "warnings": self.warnings,
            "issues": self.issues,
            "recommended_actions": self._build_recommended_actions(),
        }


def main() -> None:
    """Main entry point for unpackr-doctor command."""
    configure_windows_console_utf8()
    parser = argparse.ArgumentParser(
        **argument_parser_kwargs(),
        description="Diagnose unpackr runtime requirements and setup.",
    )
    parser.add_argument("--version", action="version", version=f"unpackr-doctor {__version__}")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON results")
    parser.add_argument("-c", "--config", type=existing_file_path, help="Path to an existing custom config file")
    parser.add_argument("-s", "--source", help="Also probe this source directory and inspect its quarantine")
    parser.add_argument("-d", "--destination", help="Also probe destination write permissions and disk space")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors (also respects NO_COLOR)")
    args = parser.parse_args()

    env_unpackr_no_color = os.environ.get("UNPACKR_NO_COLOR", "").strip().lower() in {"1", "true", "yes", "on"}
    if (
        getattr(args, "no_color", False)
        or env_unpackr_no_color
        or os.environ.get("NO_COLOR") is not None
        or os.environ.get("TERM", "").strip().lower() == "dumb"
    ):
        os.environ.setdefault("NO_COLOR", "1")
        init(autoreset=True, strip=True)

    source = Path(args.source).expanduser() if args.source else None
    destination = Path(args.destination).expanduser() if getattr(args, "destination", None) else None
    config_path = Path(args.config) if args.config else None
    if source is None and destination is None:
        doctor = UnpackrDoctor(config_path)
    elif destination is None:
        doctor = UnpackrDoctor(config_path, source=source)
    else:
        doctor = UnpackrDoctor(config_path, source=source, destination=destination)
    if args.json:
        # Suppress human-readable output in JSON mode.
        with redirect_stdout(io.StringIO()):
            exit_code = doctor.run()
        print(json.dumps(doctor.to_dict(exit_code), indent=2))
        sys.exit(exit_code)

    exit_code = doctor.run()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
