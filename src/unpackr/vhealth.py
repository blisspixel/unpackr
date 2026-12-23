r"""
vhealth - Check videos for corruption, find duplicates, detect samples.

Works on Windows, Linux, and macOS. Requires Python 3.14+ and prefers ffmpeg
on PATH for full health validation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict

from colorama import Fore, Style, init

from unpackr.bundled import config_file
from unpackr.core import Config
from unpackr.core.junk_rules import decide_release_samples, looks_like_sample
from unpackr.core.remover import DELETE_MODES, Remover, is_internal
from unpackr.core.verification_ledger import LedgerEntry, VerificationLedger
from unpackr.core.video_processor import VideoProcessor, VideoVerdict
from unpackr.core.write_activity import probe_writer
from unpackr.utils.cli_runtime import configure_windows_console_utf8, existing_file_path
from unpackr.utils.filesystem_policy import is_linklike
from unpackr.utils.platform_support import (
    example_destination_path,
    platform_label,
    resolve_first_available_tool,
    tool_missing_hint,
)
from unpackr.utils.presentation import (
    argument_parser_kwargs,
    format_bytes,
    quote_cli_path,
    removal_past,
    removal_verb,
    terminal_width,
)
from unpackr.utils.safety import SubprocessSafety
from unpackr.version import __version__

init(autoreset=True)

type Resolution = tuple[int, int]


class VHealthCounts(TypedDict):
    healthy: int
    corrupt: int
    samples: int
    low_quality: int
    duplicates: int
    potential_duplicates: int
    held: NotRequired[int]
    deleted: NotRequired[int]
    checked_fresh: NotRequired[int]
    reused_from_ledger: NotRequired[int]


_COPY_MARKER_SUFFIXES = (" copy", " duplicate", "(1)", "(2)", "(3)", " - copy", "-copy")
_COPY_MARKER_PATTERNS = (
    r"\(\s*copy\s*\)",
    r"\(\s*duplicate\s*\)",
    r"\(\s*\d+\s*\)",
    r"\s*-\s*copy\b",
    r"\s+copy\b",
    r"\s*-\s*duplicate\b",
    r"\s+duplicate\b",
)
_COPY_MARKER_RE = re.compile("|".join(_COPY_MARKER_PATTERNS), re.IGNORECASE)


def _has_copy_marker(path: Path) -> bool:
    stem_low = path.stem.lower()
    if any(stem_low.endswith(suffix) for suffix in _COPY_MARKER_SUFFIXES):
        return True
    return _COPY_MARKER_RE.search(path.stem) is not None


def _fast_sample_hash(path: Path, size: int) -> str:
    """Hash up to 64 KiB from start, middle, and end to reject non-identical files quickly."""
    block = 64 * 1024
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        digest.update(fh.read(block))
        if size > block * 2:
            fh.seek(size // 2)
            digest.update(fh.read(block))
        if size > block:
            fh.seek(max(0, size - block))
            digest.update(fh.read(block))
    return digest.hexdigest()


def _full_file_hash(path: Path) -> str:
    """Compute a full-file SHA-256 digest for byte-exact duplicate verification."""
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VALID_MIN_RESOLUTIONS = ("480p", "720p", "1080p", "1440p", "4k", "2160p")


def _min_resolution_arg(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned not in _VALID_MIN_RESOLUTIONS:
        valid = ", ".join(_VALID_MIN_RESOLUTIONS)
        raise argparse.ArgumentTypeError(f"unsupported resolution '{value}'; expected one of: {valid}")
    return cleaned


class VHealthSummary(TypedDict):
    """The `vhealth --json` output."""

    tool: str
    version: str
    path: str | None
    exit_code: int
    error: NotRequired[str]
    counts: NotRequired[VHealthCounts]
    corrupt: NotRequired[list[str]]
    samples: NotRequired[list[str]]
    low_quality: NotRequired[list[str]]
    duplicates: NotRequired[list[str]]
    duplicate_pairs: NotRequired[list[dict[str, str]]]
    potential_duplicate_pairs: NotRequired[list[dict[str, object]]]
    deleted: NotRequired[list[str]]
    removal: NotRequired[dict[str, str]]
    held: NotRequired[list[str]]


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except AttributeError, ValueError:
        return False


def _safe_size(path: Path) -> int:
    """Return file byte size or 0 if the file disappeared mid-run."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _inode_key(path: Path) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` when the filesystem provides non-zero inode IDs."""
    try:
        st = path.lstat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino != 0 else None


class VideoHealthChecker:
    """Check video health and quality."""

    def __init__(self, config: Config | None = None, *, ledger: VerificationLedger | None = None) -> None:
        """Initialize the health checker."""
        self.config = config or Config()
        self.video_processor = VideoProcessor(self.config)
        self.sample_threshold_mb: float = self.config.get("min_sample_size_mb", 50)
        self.ledger: VerificationLedger | None = ledger

        # Results tracking
        self.healthy_videos: list[Path] = []
        self.corrupt_videos: list[Path] = []
        self.held_videos: list[Path] = []
        self.sample_videos: list[Path] = []
        # Resolution is None when only the bitrate marked the video as low quality.
        self.low_res_videos: list[tuple[Path, Resolution | None]] = []
        self.duplicate_videos: list[tuple[Path, Path, str]] = []  # (video, duplicate_of, reason)
        self.potential_duplicates: list[tuple[Path, Path, float]] = []  # (video1, video2, similarity_score)
        self.deleted_videos: list[Path] = []
        self.checked_fresh: int = 0
        self.reused_from_ledger: int = 0
        self._freshly_checked_paths: set[Path] = set()
        self._ledger_hit_paths: set[Path] = set()
        self._probe_cache: dict[Path, tuple[float | None, Resolution | None]] = {}
        self.remover: Remover | None = None
        self._active_root: Path | None = None
        # Answer for prompts: True (--yes), False (--no) or None (ask when a terminal is attached).
        self.assume: bool | None = None
        self.skip_samples = False
        self._prescanned_samples: bool = False

    def _get_ledger(self) -> VerificationLedger:
        if self.ledger is None:
            self.ledger = VerificationLedger()
        return self.ledger

    def _reverify_percent(self) -> int:
        raw = getattr(self.config, "vhealth_reverify_percent", None)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return max(0, min(100, raw))
        getter = getattr(self.config, "get", None)
        if callable(getter):
            val = getter("vhealth_reverify_percent", 5)
            if isinstance(val, int) and not isinstance(val, bool):
                return max(0, min(100, val))
        return 5

    def _delete_mode(self) -> str:
        mode = getattr(self.config, "delete_mode", None)
        if not isinstance(mode, str):
            getter = getattr(self.config, "get", None)
            mode = getter("delete_mode", "quarantine") if callable(getter) else "quarantine"
        return mode if isinstance(mode, str) and mode in DELETE_MODES else "quarantine"

    def _get_remover(self, videos: list[Path]) -> Remover:
        if self.remover is not None:
            return self.remover
        mode = self._delete_mode()
        root = self._active_root
        if root is None and videos:
            root = videos[0].parent.resolve(strict=False)
        if mode == "quarantine" and root is None:
            mode = "permanent"
        self.remover = Remover(mode=mode, source_root=root)
        return self.remover

    def _reason_for_video(self, video: Path) -> str:
        if video in self.corrupt_videos:
            return "vhealth_corrupt"
        if video in self.sample_videos:
            return "vhealth_sample"
        if any(v == video for v, _, _ in self.duplicate_videos):
            return "vhealth_duplicate"
        if any(v == video for v, _ in self.low_res_videos):
            return "vhealth_low_quality"
        return "vhealth_delete"

    def _detect_library_samples(self, video_files: list[Path]) -> list[Path]:
        """Classify samples using the same evidence as unpackr (never size alone).

        Groups videos by parent directory so relative-length and release rules apply
        per folder, and flags previews shorter than ``min_video_duration_seconds``.
        """
        by_parent: dict[Path, list[Path]] = {}
        sizes: dict[Path, int] = {}
        for video in video_files:
            try:
                sizes[video] = video.stat().st_size
            except OSError as e:
                logging.warning(f"Skipping inaccessible file during pre-scan: {video} ({e})")
                continue
            by_parent.setdefault(video.parent, []).append(video)

        found_samples: list[Path] = []
        classify_preview = getattr(self.video_processor, "classify_preview", None)
        raw_cap = self.config.get("max_sample_duration_seconds", 300)
        cap = float(raw_cap) if isinstance(raw_cap, (int, float)) else 300.0
        for group in by_parent.values():
            durations: dict[Path, float | None] = {}
            for video in group:
                durations[video] = self._duration_for(video)
            if len(group) == 1:
                # Single-video folder (such as Movie/Sample/movie-sample.mkv): evaluate with
                # evidence rules directly since decide_release_samples protects a lone main video.
                video = group[0]
                duration = durations.get(video)
                if callable(classify_preview) and classify_preview(duration) is not None:
                    found_samples.append(video)
                    continue
                if looks_like_sample(video, self.config, root=self._active_root):
                    size_mb = sizes.get(video, 0) / (1024 * 1024)
                    if (duration is not None and duration <= cap) or (
                        duration is None and size_mb < self.sample_threshold_mb
                    ):
                        found_samples.append(video)
                continue
            decided = decide_release_samples(group, durations, sizes, self.config, root=self._active_root)
            for video in group:
                if video in decided:
                    found_samples.append(video)
                    continue
                if callable(classify_preview) and classify_preview(durations.get(video)) is not None:
                    found_samples.append(video)
        return found_samples

    def _is_single_library_sample(self, video_file: Path) -> bool:
        """Check whether a single library video has sample evidence (never size alone)."""
        reason = looks_like_sample(video_file, self.config, root=self._active_root)
        duration = self._duration_for(video_file)
        classify_preview = getattr(self.video_processor, "classify_preview", None)
        if callable(classify_preview) and classify_preview(duration) is not None:
            return True
        if not reason:
            return False
        raw_cap = self.config.get("max_sample_duration_seconds", 300)
        cap = float(raw_cap) if isinstance(raw_cap, (int, float)) else 300.0
        if duration is not None:
            return duration <= cap
        try:
            size_mb = video_file.stat().st_size / (1024 * 1024)
        except OSError:
            return False
        return size_mb < self.sample_threshold_mb

    def _confirm(self, question: str) -> bool:
        """Ask a yes/no question; without a terminal (or at end of input) the answer is No."""
        if self.assume is not None:
            flag = "--yes" if self.assume else "--no"
            print(f"{question} {'yes' if self.assume else 'no'} {Style.DIM}(from {flag}){Style.RESET_ALL}")
            return self.assume
        if not _stdin_is_tty():
            print(f"{question} no {Style.DIM}(no terminal; pass --yes to delete){Style.RESET_ALL}")
            return False
        try:
            return input(f"{question} [y/N]: ").strip().lower() in ("y", "yes")
        except EOFError:
            print()
            return False

    def check_path(
        self,
        path: Path,
        min_resolution: str | None = None,
        skip_samples: bool = False,
        skip_health: bool = False,
        delete_bad: bool = False,
        incremental: bool = False,
        recheck: bool = False,
    ) -> None:
        """
        Check video(s) at given path.

        Args:
            path: File or directory path
            min_resolution: Minimum resolution (e.g., "720p", "1080p")
            skip_samples: Skip sample detection, go straight to health check
            skip_health: Skip health check (only check samples/resolution)
            delete_bad: Auto-delete bad files immediately without prompting
            incremental: Reuse verification ledger entries for unchanged healthy files
            recheck: Bypass verification ledger and freshly verify every video
        """
        if path.is_file():
            self._probe_cache.clear()
            self._active_root = path.parent.resolve(strict=False)
            self.skip_samples = skip_samples
            self._prescanned_samples = False
            if self._is_unsafe_path(path, self._active_root):
                print(f"{Fore.RED}Refusing to process symlinked or out-of-root file: {path}{Style.RESET_ALL}")
                return
            self._check_video(
                path,
                min_resolution,
                skip_health=skip_health,
                incremental=incremental,
                recheck=recheck,
            )
        elif path.is_dir():
            if self._is_linklike_path(path):
                print(f"{Fore.RED}Refusing to scan symlinked or junctioned directory: {path}{Style.RESET_ALL}")
                return
            self._probe_cache.clear()
            self._active_root = path.resolve(strict=False)
            self._prescanned_samples = not skip_samples
            video_files = self._find_videos(path)
            print(f"{Fore.CYAN}{path}{Style.RESET_ALL}")
            print(f"{Style.DIM}Found {len(video_files)} videos{Style.RESET_ALL}")

            self.skip_samples = skip_samples
            delete_bad_now = delete_bad
            auto_clean = delete_bad  # Auto-delete only when explicitly enabled
            tty = sys.stdout.isatty()
            use_ledger = incremental and not recheck
            ledger = self._get_ledger()
            ledger_entries: dict[Path, LedgerEntry] = {}
            reverify_set: set[Path] = set()
            if use_ledger and video_files:
                ledger_entries = ledger.lookup_many(video_files)
                if not skip_health:
                    reverify_set = ledger.select_reverify_paths(
                        video_files,
                        self._reverify_percent(),
                        entries=ledger_entries,
                        min_age_seconds=3600.0,
                    )
                for cached_path, entry in ledger_entries.items():
                    if cached_path not in reverify_set and (
                        entry.duration_s is not None or entry.resolution is not None
                    ):
                        self._probe_cache[cached_path] = (entry.duration_s, entry.resolution)

            if not skip_samples or min_resolution:
                detected_samples: list[Path] = []
                if not skip_samples:
                    detected_samples = self._detect_library_samples(video_files)

                # Check resolution if specified
                if min_resolution:
                    detected_sample_set = set(detected_samples)
                    non_sample = [v for v in video_files if v not in detected_sample_set]
                    if non_sample:
                        print(f"{Style.DIM}Checking resolution ({len(non_sample)} files)...{Style.RESET_ALL}\n")
                        for i, video in enumerate(non_sample, 1):
                            filename = video.name[:70] + "..." if len(video.name) > 70 else video.name
                            if tty:
                                print(
                                    f"\r  {Style.DIM}[{i}/{len(non_sample)}]{Style.RESET_ALL} {filename}",
                                    end="",
                                    flush=True,
                                )
                            cached = ledger_entries.get(video) if (use_ledger and video not in reverify_set) else None
                            if (
                                cached is not None
                                and cached.resolution is not None
                                and "_get_resolution" not in self.__dict__
                            ):
                                cached_res = cached.resolution
                                resolution = (
                                    self._resolution_for(video)
                                    if (delete_bad_now and not self._meets_min_resolution(cached_res, min_resolution))
                                    else cached_res
                                )
                            else:
                                resolution = self._resolution_for(video)
                            if resolution and not self._meets_min_resolution(resolution, min_resolution):
                                res_str = f"{resolution[0]}x{resolution[1]}"
                                prefix = "\r" if tty else ""
                                print(
                                    f"{prefix}  {Style.DIM}[{i}/{len(non_sample)}]{Style.RESET_ALL} "
                                    f"{filename[:50]}... {Fore.YELLOW}{res_str}{Style.RESET_ALL}"
                                )
                                self.low_res_videos.append((video, resolution))
                                self._freshly_checked_paths.add(video)
                            elif tty:
                                print(f"\r{' ' * max(1, terminal_width() - 1)}\r", end="", flush=True)
                        if tty:
                            print(f"\r{' ' * max(1, terminal_width() - 1)}\r", end="", flush=True)

                # Store results
                self.sample_videos = detected_samples

                # Show what we found
                total_bad = len(self.sample_videos) + len(self.low_res_videos)
                if total_bad > 0:
                    remaining_count = len(video_files) - total_bad
                    print(f"\n{Fore.YELLOW}Pre-scan results:{Style.RESET_ALL}")
                    if self.sample_videos:
                        print(f"  {len(self.sample_videos)} samples")
                    if self.low_res_videos:
                        print(
                            f"  {len(self.low_res_videos)} low-res {Style.DIM}(below {min_resolution}){Style.RESET_ALL}"
                        )
                    print(f"  {remaining_count} {Style.DIM}remaining{Style.RESET_ALL}\n")

                    verb = removal_verb(self._delete_mode())
                    if auto_clean:
                        delete_bad_now = True
                        print(f"{Style.DIM}Removing samples/low-res and continuing health check...{Style.RESET_ALL}\n")
                    elif self._confirm(f"{verb} these and continue health check?"):
                        delete_bad_now = True
                    else:
                        print(f"{Style.DIM}Keeping all files, checking everything...{Style.RESET_ALL}\n")

            # Remove pre-scan bad files now if requested
            if delete_bad_now:
                deleted_set = set(self.deleted_videos)
                bad_files = [
                    v
                    for v in self.sample_videos + [vv for vv, _ in self.low_res_videos]
                    if v.exists() and v not in deleted_set
                ]
                if bad_files:
                    self._delete_videos(bad_files)
                    print()

            # Step 1: Health checks FIRST so a healthy file is never deleted as a duplicate of a broken one.
            if not skip_health:
                pre_excluded: set[Path] = (
                    set(self.sample_videos) | {vv for vv, _ in self.low_res_videos} if delete_bad_now else set()
                )
                deleted_set = set(self.deleted_videos)
                videos_to_check = [
                    v for v in video_files if v.exists() and v not in pre_excluded and v not in deleted_set
                ]

                if videos_to_check:
                    print(f"\n{Style.DIM}Health check ({len(videos_to_check)} files)...{Style.RESET_ALL}\n")

                    problems: list[tuple[Path, str]] = []
                    healthy_count = 0
                    bad_count = 0
                    checked_count = 0

                    import time

                    start_time = time.time()
                    spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
                    total_checks = len(videos_to_check)

                    def _make_spinner(
                        stop_event: threading.Event,
                        eta_label: str,
                        current_file: str,
                        progress_index: int,
                    ) -> Callable[[], None]:
                        spinner_state = [0]

                        def animate_spinner(
                            stop_event: threading.Event = stop_event,
                            counters: Callable[[], tuple[int, int]] = lambda: (healthy_count, bad_count),
                            spinner_state: list[int] = spinner_state,
                            eta_label: str = eta_label,
                            current_file: str = current_file,
                            progress_index: int = progress_index,
                        ) -> None:
                            """Update spinner while video check runs."""
                            while not stop_event.is_set():
                                healthy, bad = counters()
                                counts = f"{Fore.GREEN}{healthy} ok{Style.RESET_ALL}"
                                if bad > 0:
                                    counts += f"  {Fore.RED}{bad} bad{Style.RESET_ALL}"

                                spinner = spinner_frames[spinner_state[0] % len(spinner_frames)]
                                status_line = (
                                    f"  {counts}  {Style.DIM}[{progress_index}/{total_checks}]{Style.RESET_ALL}"
                                )
                                if eta_label:
                                    status_line += f"  {eta_label}"
                                status_line += f"  {Fore.CYAN}{spinner}{Style.RESET_ALL} {current_file[:45]}"

                                print(f"\r{' ' * max(1, terminal_width() - 1)}\r{status_line}", end="", flush=True)
                                spinner_state[0] += 1
                                time.sleep(0.1)

                        return animate_spinner

                    for i, video in enumerate(videos_to_check, 1):
                        filename = video.name[:60] + "..." if len(video.name) > 60 else video.name

                        if not video.exists():
                            continue

                        # Calculate ETA after 5 finished files: elapsed / finished * remaining (including current).
                        eta_str = ""
                        if checked_count >= 5:
                            elapsed = time.time() - start_time
                            avg_time_per_file = elapsed / checked_count
                            eta_remaining_files = total_checks - i + 1
                            eta_seconds = avg_time_per_file * eta_remaining_files

                            if eta_seconds >= 3600:
                                eta_str = f"{Style.DIM}~{eta_seconds / 3600:.1f}h{Style.RESET_ALL}"
                            elif eta_seconds >= 60:
                                eta_str = f"{Style.DIM}~{eta_seconds / 60:.0f}m{Style.RESET_ALL}"
                            else:
                                eta_str = f"{Style.DIM}~{eta_seconds:.0f}s{Style.RESET_ALL}"

                        stop_spinner = threading.Event()
                        spinner_target = _make_spinner(stop_spinner, eta_str, filename, i)

                        animate = sys.stdout.isatty()
                        cached_entry = ledger_entries.get(video) if (use_ledger and video not in reverify_set) else None
                        if cached_entry is not None:
                            self.reused_from_ledger += 1
                            self._ledger_hit_paths.add(video)
                            checked_count += 1
                            if video in self.sample_videos:
                                cached_label = f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL}"
                            elif any(v == video for v, _ in self.low_res_videos):
                                cached_label = f"{Fore.YELLOW}LOW RES{Style.RESET_ALL}"
                            else:
                                self.healthy_videos.append(video)
                                healthy_count += 1
                                cached_label = "healthy (ledger)"
                            if not animate:
                                print(f"  [{i}/{len(videos_to_check)}] {video.name}: {cached_label}")
                            continue

                        spinner_thread = threading.Thread(target=spinner_target, daemon=True)
                        if animate:
                            spinner_thread.start()

                        result = self._check_video_silent(video)
                        checked_count += 1

                        stop_spinner.set()
                        if animate:
                            spinner_thread.join(timeout=0.2)
                        else:
                            print(f"  [{i}/{len(videos_to_check)}] {video.name}: {result}")

                        if result == "healthy":
                            healthy_count += 1
                        elif video in self.held_videos:
                            # Timed-out checks are held, never deleted as corrupt.
                            continue
                        else:
                            bad_count += 1
                            problems.append((video, result))

                    if sys.stdout.isatty():
                        print(f"\r{' ' * max(1, terminal_width() - 1)}\r", end="", flush=True)
                    print(f"{Fore.GREEN}{healthy_count} healthy{Style.RESET_ALL}", end="")
                    if bad_count > 0:
                        print(
                            f"  |  {Fore.RED}{bad_count} with problems{Style.RESET_ALL} {Style.DIM}(details below){Style.RESET_ALL}\n"
                        )
                    else:
                        print("\n")

                    if delete_bad_now and problems:
                        bad_to_remove = [
                            v
                            for v, _ in problems
                            if v.exists() and v not in self.deleted_videos and v not in self._ledger_hit_paths
                        ]
                        if bad_to_remove:
                            self._delete_videos(bad_to_remove)
                            print()

                # Step 2: Duplicate detection AFTER health checks so corrupt files are excluded.
                excluded_from_dupes = (
                    set(self.deleted_videos)
                    | set(self.corrupt_videos)
                    | set(self.sample_videos)
                    | set(self.held_videos)
                )
                remaining_files = [v for v in video_files if v not in excluded_from_dupes and v.exists()]
                print(f"\n{Style.DIM}Checking for duplicates...{Style.RESET_ALL}")
                self._detect_duplicates(remaining_files)

                # Prune confirmed duplicates from healthy/low-res lists so summary totals don't double-count.
                if self.duplicate_videos:
                    dupe_paths = {d for d, _, _ in self.duplicate_videos}
                    self.healthy_videos = [v for v in self.healthy_videos if v not in dupe_paths]
                    self.low_res_videos = [(v, r) for v, r in self.low_res_videos if v not in dupe_paths]

                if self.duplicate_videos:
                    deleted_set = set(self.deleted_videos)
                    dupes_to_delete = [v for v, _, _ in self.duplicate_videos if v not in deleted_set and v.exists()]
                    if delete_bad_now and dupes_to_delete:
                        print(f"{Fore.YELLOW}Found {len(dupes_to_delete)} exact duplicate(s){Style.RESET_ALL}")
                        self._delete_videos(dupes_to_delete)
                    else:
                        print(f"{Fore.YELLOW}Found {len(self.duplicate_videos)} exact duplicate(s){Style.RESET_ALL}")
                else:
                    print(f"{Fore.GREEN}No exact duplicates found{Style.RESET_ALL}")
        else:
            print(f"{Fore.RED}Path not found: {path}{Style.RESET_ALL}")

    def _detect_duplicates(self, video_files: list[Path]) -> None:
        """
        Detect duplicate videos safely:
        1. Exact byte-for-byte content equality (same size + full SHA-256) -> ``duplicate_videos`` (eligible for removal).
        2. Similar size + same duration + matching head bytes -> ``potential_duplicates`` (report only, never deleted).
        3. Filename copy/duplicate patterns -> ``potential_duplicates`` (report only, never deleted).

        Among byte-identical files, prefers healthy copies, then ``fav`` prefix,
        then names without a copy marker (keeping originals over ``(1)`` / ``copy``).
        """
        corrupt_set = set(self.corrupt_videos)
        healthy_set = set(self.healthy_videos)
        sample_set = set(self.sample_videos)

        def is_favorite(path: Path) -> bool:
            return path.name.lower().startswith("fav")

        def keeper_rank(path: Path) -> tuple[int, int, int, int, str]:
            """Higher tuple is preferred as keeper between two byte-identical files."""
            is_healthy = 1 if (path in healthy_set or path not in corrupt_set) else 0
            fav = 1 if is_favorite(path) else 0
            clean_name = 0 if _has_copy_marker(path) else 1
            return (is_healthy, fav, clean_name, -len(path.name), path.name.lower())

        def pick_keeper(existing_keeper: Path, candidate: Path) -> tuple[Path, Path]:
            """Return (duplicate_to_remove, keeper_to_retain)."""
            # Prefer healthy, fav, clean (non-copy) name, then shorter/earlier name.
            rank_existing = keeper_rank(existing_keeper)
            rank_candidate = keeper_rank(candidate)
            if rank_candidate[:4] > rank_existing[:4]:
                return (existing_keeper, candidate)
            return (candidate, existing_keeper)

        # Filter to existing, non-corrupt, non-sample videos
        valid_videos = [v for v in video_files if v.exists() and v not in corrupt_set and v not in sample_set]

        # Collapse hardlinks sharing the same (dev, ino) to one physical representative so
        # two names pointing to identical data blocks are never treated as wasted duplicates.
        physical_videos: list[Path] = []
        inode_reps: dict[tuple[int, int], Path] = {}
        for video in valid_videos:
            ikey = _inode_key(video)
            if ikey is None:
                physical_videos.append(video)
                continue
            existing = inode_reps.get(ikey)
            if existing is None:
                inode_reps[ikey] = video
            else:
                _unused_loser, keeper = pick_keeper(existing, video)
                inode_reps[ikey] = keeper
        seen_reps: set[Path] = set(physical_videos)
        for rep in inode_reps.values():
            if rep not in seen_reps:
                seen_reps.add(rep)
                physical_videos.append(rep)

        # Strategy 1 (ONLY deletion-eligible strategy): exact size + full SHA-256 match.
        size_groups: dict[int, list[Path]] = {}
        for video in physical_videos:
            try:
                size = video.stat().st_size
                if size <= 0:
                    continue
                size_groups.setdefault(size, []).append(video)
            except OSError:
                continue

        confirmed_dupes: set[Path] = set()
        for size, videos in size_groups.items():
            if len(videos) < 2:
                continue
            sample_buckets: dict[str, list[Path]] = {}
            for video in videos:
                try:
                    sample_buckets.setdefault(_fast_sample_hash(video, size), []).append(video)
                except OSError:
                    continue
            for bucket in sample_buckets.values():
                if len(bucket) < 2:
                    continue
                full_hashes: dict[str, Path] = {}
                for video in bucket:
                    try:
                        full_digest = _full_file_hash(video)
                    except OSError:
                        continue
                    if full_digest in full_hashes:
                        dupe, keeper = pick_keeper(full_hashes[full_digest], video)
                        full_hashes[full_digest] = keeper
                        confirmed_dupes.add(dupe)
                        self.duplicate_videos.append((dupe, keeper, "Exact match (size + full SHA-256)"))
                    else:
                        full_hashes[full_digest] = video

        # Track unordered pairs already recorded as potential duplicates
        potential_pairs: set[frozenset[Path]] = {frozenset((a, b)) for a, b, _ in self.potential_duplicates}

        def record_potential(a: Path, b: Path, score: float) -> None:
            pair = frozenset((a, b))
            if a == b or pair in potential_pairs:
                return
            ka, kb = _inode_key(a), _inode_key(b)
            if ka is not None and ka == kb:
                return
            potential_pairs.add(pair)
            self.potential_duplicates.append((a, b, score))

        # Strategy 2 (report-only): similar size + same duration + matching first 1 MiB.
        print(f"{Style.DIM}Checking durations for similar-sized videos...{Style.RESET_ALL}", flush=True)
        size_buckets: dict[int, list[Path]] = {}
        for video in physical_videos:
            if video in confirmed_dupes:
                continue
            try:
                size = video.stat().st_size
                if size <= 0:
                    continue
                bucket_found = False
                for bucket_size in list(size_buckets.keys()):
                    if abs(size - bucket_size) / max(size, bucket_size) <= 0.10:
                        size_buckets[bucket_size].append(video)
                        bucket_found = True
                        break
                if not bucket_found:
                    size_buckets[size] = [video]
            except OSError:
                continue

        duration_candidates: list[Path] = []
        for bucket_videos in size_buckets.values():
            if len(bucket_videos) > 1:
                duration_candidates.extend(bucket_videos)

        duration_map: dict[Path, float] = {}
        total_to_check = len(duration_candidates)
        if total_to_check > 0:
            tty = sys.stdout.isatty()
            for i, video in enumerate(duration_candidates, 1):
                if tty:
                    print(f"\r{Style.DIM}  {i}/{total_to_check}{Style.RESET_ALL}", end="", flush=True)
                duration = self._duration_for(video)
                if duration:
                    duration_map[video] = duration
            if tty:
                print(f"\r{' ' * 20}\r", end="", flush=True)

        duration_groups: dict[int, list[Path]] = {}
        for video, duration in duration_map.items():
            duration_groups.setdefault(round(duration), []).append(video)

        for _duration, videos in duration_groups.items():
            if len(videos) < 2:
                continue
            duration_hashes: dict[str, Path] = {}
            for video in videos:
                try:
                    with open(video, "rb") as f:
                        chunk = f.read(1024 * 1024)
                    head_hash = hashlib.sha256(chunk).hexdigest()
                    if head_hash in duration_hashes:
                        record_potential(duration_hashes[head_hash], video, 0.90)
                    else:
                        duration_hashes[head_hash] = video
                except OSError:
                    continue

        # Strategy 3 & 4 (report-only): filename copy/duplicate markers -> potential_duplicates only.
        for video in physical_videos:
            if video in confirmed_dupes:
                continue
            name_stem = video.stem
            name_lower = name_stem.lower()
            matched_pattern = next((p for p in _COPY_MARKER_SUFFIXES if name_lower.endswith(p)), None)
            if matched_pattern:
                original_stem = name_stem[: len(name_stem) - len(matched_pattern)].strip()
                potential_original = video.parent / (original_stem + video.suffix)
                if potential_original.exists() and potential_original != video:
                    record_potential(potential_original, video, 0.80)
                    continue

            if _COPY_MARKER_RE.search(name_stem):
                cleaned_stem = re.sub(r"\s{2,}", " ", _COPY_MARKER_RE.sub("", name_stem)).strip()
                original_path = video.parent / (cleaned_stem + video.suffix)
                if original_path.exists() and original_path != video:
                    record_potential(original_path, video, 0.75)

        # Deduplicate confirmed exact duplicates by path
        seen_dupes: set[Path] = set()
        unique_duplicates: list[tuple[Path, Path, str]] = []
        for dupe, keeper, reason in self.duplicate_videos:
            if dupe not in seen_dupes and dupe != keeper:
                seen_dupes.add(dupe)
                unique_duplicates.append((dupe, keeper, reason))
        self.duplicate_videos = unique_duplicates

    def _iter_directory_entries(self, directory: Path) -> list[Path]:
        """Return directory entries via os.scandir or raise OSError for unreadable directories."""
        with os.scandir(directory) as entries:
            return [Path(entry.path) for entry in entries]

    def _is_linklike_path(self, path: Path) -> bool:
        """Return True for symlinks, junctions, and other reparse points."""
        return bool(is_linklike(path))

    def resolve_ffmpeg_command(self) -> list[str] | None:
        """Resolve ffmpeg from config/PATH; return None when unavailable."""
        command = self.video_processor.system_check.get_tool_command("ffmpeg")
        if command:
            return list(command)
        # Ensure platform defaults are still tried when config omits tool_paths.
        found = resolve_first_available_tool("ffmpeg")
        return [found] if found else None

    def _is_unsafe_path(self, path: Path, root: Path | None) -> bool:
        """Return True when a path is symlink-like or resolves outside root."""
        if self._is_linklike_path(path):
            return True

        if root is None:
            return False

        try:
            resolved_path = path.resolve(strict=False)
            resolved_root = root.resolve(strict=False)
            resolved_path.relative_to(resolved_root)
            return False
        except OSError, RuntimeError, ValueError:
            return True

    def _find_videos(self, directory: Path) -> list[Path]:
        """Find all video files in directory and subdirectories (iterative walk)."""
        video_extensions = {ext.lower() for ext in self.config.video_extensions}
        root = directory.resolve(strict=False)
        videos: list[Path] = []
        seen: set[Path] = set()
        stack: list[Path] = [directory]

        while stack:
            current = stack.pop()
            try:
                entries = self._iter_directory_entries(current)
            except OSError as e:
                logging.warning(f"Skipping unreadable path while scanning {current}: {e}")
                continue

            subdirs: list[Path] = []
            for entry in entries:
                if is_internal(Path(entry.name)):
                    continue
                if self._is_unsafe_path(entry, root):
                    logging.warning(f"Skipping symlinked, junctioned, or out-of-root path in vhealth scan: {entry}")
                    continue

                try:
                    if entry.is_dir():
                        subdirs.append(entry)
                    elif entry.is_file() and entry.suffix.lower() in video_extensions and entry not in seen:
                        seen.add(entry)
                        videos.append(entry)
                except OSError as e:
                    logging.warning(f"Skipping unreadable path while scanning {entry}: {e}")
            stack.extend(reversed(subdirs))

        # Sort by size (largest first) for better UX
        def safe_size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return -1

        return sorted(videos, key=safe_size, reverse=True)

    def _prescan_videos(
        self,
        video_files: list[Path],
        min_resolution: str | None = None,
        skip_samples: bool = False,
    ) -> None:
        """
        Quick pre-scan to identify samples and low-res videos without full health check.

        Args:
            video_files: List of video files to scan
            min_resolution: Minimum resolution requirement
            skip_samples: Skip sample detection
        """
        for video in video_files:
            # Check for samples (fast - just file size)
            if not skip_samples and self.video_processor.is_sample_file(video):
                self.sample_videos.append(video)
                continue

            # Check resolution if specified (requires ffmpeg metadata check)
            if min_resolution:
                resolution = self._resolution_for(video)
                if resolution and not self._meets_min_resolution(resolution, min_resolution):
                    self.low_res_videos.append((video, resolution))

    def _check_video_silent(self, video_file: Path, min_resolution: str | None = None) -> str:
        """
        Check single video file and return status string (for silent processing).

        Returns:
            'healthy', 'sample', 'corrupt', 'low_quality:<reason>' status string
        """
        # Check if it's a sample file using evidence (never size alone). Skip re-probing
        # when the directory pre-scan already classified samples across the release.
        if not self.skip_samples and not self._prescanned_samples and self._is_single_library_sample(video_file):
            if video_file not in self.sample_videos:
                self.sample_videos.append(video_file)
            size_text = format_bytes(_safe_size(video_file))
            return f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL} ({size_text})"

        # Check video health with quality detection
        self.checked_fresh += 1
        self._freshly_checked_paths.add(video_file)
        result = self.video_processor.check_video_health(video_file, check_quality=True)
        is_healthy, is_low_quality, quality_reason, resolution = result
        duration_s = getattr(self.video_processor, "last_duration_seconds", None)
        if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool):
            duration_s = self._probe_cache.get(video_file, (None, None))[0]
        if resolution is not None or duration_s is not None:
            self._probe_cache[video_file] = (float(duration_s) if duration_s is not None else None, resolution)

        if not is_healthy:
            verdict: VideoVerdict | None = getattr(self.video_processor, "last_verdict", None)
            if verdict is not None and verdict.category == "held":
                if video_file not in self.held_videos:
                    self.held_videos.append(video_file)
                return f"{Fore.YELLOW}HELD{Style.RESET_ALL} ({verdict.reason_code})"
            if verdict is not None and verdict.category == "preview":
                if video_file not in self.sample_videos:
                    self.sample_videos.append(video_file)
                return f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL} (preview, {verdict.detail.split(' ')[0]})"
            if video_file in self.sample_videos:
                return f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL}"
            self.corrupt_videos.append(video_file)
            self._get_ledger().record(
                video_file,
                verdict="corrupt",
                resolution=resolution,
                duration_s=float(duration_s) if duration_s is not None else None,
                is_low_quality=is_low_quality,
                tool_version=__version__,
            )
            return f"{Fore.RED}CORRUPT{Style.RESET_ALL}"

        # Check if video is low quality (auto-detected: <= 480p or < 1000 kb/s)
        if is_low_quality:
            if video_file in self.sample_videos:
                return f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL}"
            if not any(v == video_file for v, _ in self.low_res_videos):
                self.low_res_videos.append((video_file, resolution))
            return f"{Fore.YELLOW}LOW QUALITY{Style.RESET_ALL} ({quality_reason})"

        # Check resolution if min_resolution specified (user wants specific threshold)
        if min_resolution:
            if resolution is None or "_get_resolution" in self.__dict__:
                resolution = self._resolution_for(video_file)
            if resolution and not self._meets_min_resolution(resolution, min_resolution):
                if not any(v == video_file for v, _ in self.low_res_videos):
                    self.low_res_videos.append((video_file, resolution))
                return f"{Fore.YELLOW}LOW RES{Style.RESET_ALL} ({resolution[0]}x{resolution[1]})"

        # Don't double-count files already classified as samples or low-res during pre-scan.
        if video_file in self.sample_videos:
            return f"{Fore.YELLOW}SAMPLE{Style.RESET_ALL}"
        if any(v == video_file for v, _ in self.low_res_videos):
            return f"{Fore.YELLOW}LOW RES{Style.RESET_ALL}"

        # Video is healthy
        self.healthy_videos.append(video_file)
        self._get_ledger().record(
            video_file,
            verdict="healthy",
            resolution=resolution,
            duration_s=float(duration_s) if duration_s is not None else None,
            is_low_quality=False,
            tool_version=__version__,
        )
        return "healthy"

    def _check_video(
        self,
        video_file: Path,
        min_resolution: str | None = None,
        skip_health: bool = False,
        incremental: bool = False,
        recheck: bool = False,
    ) -> None:
        """
        Check single video file.

        Args:
            video_file: Video file to check
            min_resolution: Minimum resolution requirement
            skip_health: Skip health check (only check samples/resolution)
            incremental: Reuse verification ledger entries for unchanged healthy files
            recheck: Force fresh verification even when incremental is enabled
        """
        # Check if it's a sample file using evidence (never size alone)
        if not self.skip_samples and self._is_single_library_sample(video_file):
            if video_file not in self.sample_videos:
                self.sample_videos.append(video_file)
            size_text = format_bytes(_safe_size(video_file))
            print(f"  {Fore.YELLOW}SAMPLE{Style.RESET_ALL} ({size_text})")
            return

        resolution: Resolution | None = None
        # Check video health (unless skipping)
        if not skip_health:
            if incremental and not recheck:
                entry = self._get_ledger().lookup(video_file)
                if entry is not None:
                    if min_resolution:
                        res = entry.resolution or self._resolution_for(video_file)
                        if res and not self._meets_min_resolution(res, min_resolution):
                            res = self._resolution_for(video_file) or res
                            if not self._meets_min_resolution(res, min_resolution):
                                self._freshly_checked_paths.add(video_file)
                                self.low_res_videos.append((video_file, res))
                                print(f"  {Fore.YELLOW}LOW RES{Style.RESET_ALL} ({res[0]}x{res[1]})")
                                return
                    self.reused_from_ledger += 1
                    self._ledger_hit_paths.add(video_file)
                    self.healthy_videos.append(video_file)
                    print(f"  {Fore.GREEN}HEALTHY{Style.RESET_ALL} {Style.DIM}(ledger){Style.RESET_ALL}")
                    return

            # Enable quality checking to automatically detect low-res/low-bitrate videos
            self.checked_fresh += 1
            self._freshly_checked_paths.add(video_file)
            result = self.video_processor.check_video_health(video_file, check_quality=True)
            is_healthy, is_low_quality, quality_reason, resolution = result
            duration_s = getattr(self.video_processor, "last_duration_seconds", None)
            if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool):
                duration_s = self._probe_cache.get(video_file, (None, None))[0]
            if resolution is not None or duration_s is not None:
                self._probe_cache[video_file] = (float(duration_s) if duration_s is not None else None, resolution)

            if not is_healthy:
                verdict: VideoVerdict | None = getattr(self.video_processor, "last_verdict", None)
                if verdict is not None and verdict.category == "held":
                    if video_file not in self.held_videos:
                        self.held_videos.append(video_file)
                    print(f"  {Fore.YELLOW}HELD{Style.RESET_ALL} ({verdict.reason_code})")
                    return
                if verdict is not None and verdict.category == "preview":
                    if video_file not in self.sample_videos:
                        self.sample_videos.append(video_file)
                    print(f"  {Fore.YELLOW}SAMPLE{Style.RESET_ALL} (preview, {verdict.detail.split(' ')[0]})")
                    return
                self.corrupt_videos.append(video_file)
                self._get_ledger().record(
                    video_file,
                    verdict="corrupt",
                    resolution=resolution,
                    duration_s=float(duration_s) if duration_s is not None else None,
                    is_low_quality=is_low_quality,
                    tool_version=__version__,
                )
                print(f"  {Fore.RED}CORRUPT{Style.RESET_ALL}")
                return

            # Check if video is low quality (auto-detected: <= 480p or < 1000 kb/s)
            if is_low_quality:
                self.low_res_videos.append((video_file, resolution))
                print(f"  {Fore.YELLOW}LOW QUALITY{Style.RESET_ALL} ({quality_reason})")
                return

        # Check resolution if min_resolution specified (user wants specific threshold)
        if min_resolution:
            if resolution is None or "_get_resolution" in self.__dict__:
                resolution = self._resolution_for(video_file)
            if resolution and not self._meets_min_resolution(resolution, min_resolution):
                self._freshly_checked_paths.add(video_file)
                self.low_res_videos.append((video_file, resolution))
                print(f"  {Fore.YELLOW}LOW RES{Style.RESET_ALL} ({resolution[0]}x{resolution[1]})")
                return

        # Video is healthy
        if not skip_health:
            self.healthy_videos.append(video_file)
            dur_val = getattr(self.video_processor, "last_duration_seconds", None)
            if not isinstance(dur_val, (int, float)) or isinstance(dur_val, bool):
                dur_val = self._probe_cache.get(video_file, (None, None))[0]
            self._get_ledger().record(
                video_file,
                verdict="healthy",
                resolution=resolution,
                duration_s=float(dur_val) if dur_val is not None else None,
                is_low_quality=False,
                tool_version=__version__,
            )
            print(f"  {Fore.GREEN}HEALTHY{Style.RESET_ALL}")

    def _probe_video_metadata(self, video_file: Path) -> tuple[float | None, Resolution | None]:
        """Probe duration and resolution in one ffmpeg -i call, caching non-empty results."""
        cached = self._probe_cache.get(video_file)
        if cached is not None:
            return cached
        try:
            ffmpeg_cmd = self.resolve_ffmpeg_command()
            if not ffmpeg_cmd:
                return (None, None)

            _success, stdout, stderr, _code = SubprocessSafety.run_with_timeout(
                ffmpeg_cmd + ["-nostdin", "-protocol_whitelist", "file", "-i", str(video_file)],
                timeout=10,
                operation=f"Metadata probe: {video_file.name}",
                expected_codes=[0, 1],
            )
            stderr_text = stderr or ""
            output = f"{stdout}\n{stderr_text}"
            duration: float | None = None
            resolution: Resolution | None = None
            for line in stderr_text.splitlines():
                if duration is None and "Duration:" in line:
                    try:
                        duration_str = line.split("Duration:")[1].split(",")[0].strip()
                        h, m, s = duration_str.split(":")
                        duration = int(h) * 3600 + int(m) * 60 + float(s)
                    except ValueError, IndexError:
                        pass
            for line in output.splitlines():
                if "Stream" in line and "Video:" in line and "(attached pic)" not in line.lower():
                    match = re.search(r"(\d{3,5})x(\d{3,5})", line)
                    if match:
                        resolution = (int(match.group(1)), int(match.group(2)))
                        break
            if resolution is None:
                match = re.search(r"(\d{3,5})x(\d{3,5})", output)
                if match:
                    resolution = (int(match.group(1)), int(match.group(2)))
            result = (duration, resolution)
            if duration is not None or resolution is not None:
                self._probe_cache[video_file] = result
            return result
        except Exception:
            return (None, None)

    def _duration_for(self, video_file: Path) -> float | None:
        if "_get_duration" in self.__dict__:
            return self._get_duration(video_file)
        cached = self._probe_cache.get(video_file)
        if cached is not None and cached[0] is not None:
            return cached[0]
        return self._probe_video_metadata(video_file)[0]

    def _resolution_for(self, video_file: Path) -> Resolution | None:
        if "_get_resolution" in self.__dict__:
            return self._get_resolution(video_file)
        cached = self._probe_cache.get(video_file)
        if cached is not None and cached[1] is not None:
            return cached[1]
        return self._probe_video_metadata(video_file)[1]

    def _get_duration(self, video_file: Path) -> float | None:
        """Get video duration in seconds."""
        try:
            ffmpeg_cmd = self.resolve_ffmpeg_command()
            if not ffmpeg_cmd:
                return None

            _success, _stdout, stderr, _code = SubprocessSafety.run_with_timeout(
                ffmpeg_cmd + ["-nostdin", "-protocol_whitelist", "file", "-i", str(video_file)],
                timeout=10,
                operation=f"Duration check: {video_file.name}",
                expected_codes=[0, 1],
            )

            # Parse duration from ffmpeg output
            if stderr:
                for line in stderr.split("\n"):
                    if "Duration:" in line:
                        try:
                            duration_str = line.split("Duration:")[1].split(",")[0].strip()
                            h, m, s = duration_str.split(":")
                            return int(h) * 3600 + int(m) * 60 + float(s)
                        except ValueError, IndexError:
                            pass
            return None
        except Exception:
            return None

    def _get_resolution(self, video_file: Path) -> tuple[int, int] | None:
        """Get video resolution (width, height)."""
        try:
            import re

            ffmpeg_cmd = self.resolve_ffmpeg_command()
            if not ffmpeg_cmd:
                return None

            _success, stdout, stderr, _code = SubprocessSafety.run_with_timeout(
                ffmpeg_cmd + ["-nostdin", "-protocol_whitelist", "file", "-i", str(video_file)],
                timeout=10,
                operation=f"Resolution check: {video_file.name}",
                expected_codes=[0, 1],
            )

            # Parse resolution from the primary video stream line (skip attached cover art).
            output = f"{stdout}\n{stderr}"
            for line in output.splitlines():
                if "Stream" in line and "Video:" in line and "(attached pic)" not in line.lower():
                    match = re.search(r"(\d{3,5})x(\d{3,5})", line)
                    if match:
                        return (int(match.group(1)), int(match.group(2)))
            # Fallback for minimal mocked outputs without a full ffmpeg Stream header.
            match = re.search(r"(\d{3,5})x(\d{3,5})", output)
            if match:
                return (int(match.group(1)), int(match.group(2)))
            return None
        except Exception as e:
            logging.debug(f"Could not get resolution for {video_file.name}: {e}")
            return None

    def _meets_min_resolution(self, resolution: tuple[int, int], min_res: str) -> bool:
        """Check if resolution meets minimum requirement (accounts for widescreen cropped cinema ratios)."""
        width, height = resolution

        thresholds: dict[str, tuple[int, int]] = {
            "480p": (640, 480),
            "720p": (1280, 720),
            "1080p": (1920, 1080),
            "1440p": (2560, 1440),
            "4k": (3840, 2160),
            "2160p": (3840, 2160),
        }

        pair = thresholds.get(min_res.lower())
        if pair is None:
            print(f"{Fore.YELLOW}Warning: Unknown resolution '{min_res}', using 720p{Style.RESET_ALL}")
            pair = (1280, 720)

        min_w, min_h = pair
        return height >= min_h or width >= min_w

    def print_summary(self, auto_delete: bool = False) -> None:
        """Print summary of results."""
        print(f"\n{Fore.CYAN}Summary{Style.RESET_ALL}\n")

        total = (
            len(self.healthy_videos)
            + len(self.corrupt_videos)
            + len(self.sample_videos)
            + len(self.low_res_videos)
            + len(self.duplicate_videos)
            + len(self.held_videos)
        )

        print(f"  {Fore.GREEN}Healthy{Style.RESET_ALL}          {len(self.healthy_videos)}")
        print(f"  {Fore.RED}Corrupt{Style.RESET_ALL}          {len(self.corrupt_videos)}")
        print(f"  {Fore.YELLOW}Samples{Style.RESET_ALL}          {len(self.sample_videos)}")
        print(f"  {Fore.YELLOW}Low quality{Style.RESET_ALL}      {len(self.low_res_videos)}")
        print(f"  {Fore.YELLOW}Duplicates{Style.RESET_ALL}       {len(self.duplicate_videos)}")
        if self.held_videos:
            print(f"  {Fore.YELLOW}Held (retry){Style.RESET_ALL}     {len(self.held_videos)}")
        if self.reused_from_ledger:
            print(f"  {Style.DIM}Checked fresh{Style.RESET_ALL}    {self.checked_fresh}")
            print(f"  {Style.DIM}Reused (ledger){Style.RESET_ALL}  {self.reused_from_ledger}")

        if self.potential_duplicates:
            print(f"  {Style.DIM}Potential dupes{Style.RESET_ALL}  {len(self.potential_duplicates)}")
        if self.deleted_videos:
            print(f"  {Fore.CYAN}Removed{Style.RESET_ALL}          {len(self.deleted_videos)}")
        print(f"  {Style.DIM}Total{Style.RESET_ALL}            {total}\n")

        # Show details for problem videos still on disk
        if self.corrupt_videos:
            existing_corrupt = [v for v in self.corrupt_videos if v.exists()]
            if existing_corrupt:
                print(f"{Fore.RED}Corrupt{Style.RESET_ALL}")
                for video in existing_corrupt:
                    print(f"  {video.name} {Style.DIM}({format_bytes(_safe_size(video))}){Style.RESET_ALL}")
                print()

        if self.sample_videos:
            existing_samples = [v for v in self.sample_videos if v.exists()]
            if existing_samples:
                print(f"{Fore.YELLOW}Samples{Style.RESET_ALL}")
                for video in existing_samples:
                    print(f"  {video.name} {Style.DIM}({format_bytes(_safe_size(video))}){Style.RESET_ALL}")
                print()

        if self.low_res_videos:
            existing_low_res = [(v, r) for v, r in self.low_res_videos if v.exists()]
            if existing_low_res:
                print(f"{Fore.YELLOW}Low quality{Style.RESET_ALL}")
                for video, resolution in existing_low_res:
                    size_text = format_bytes(_safe_size(video))
                    if resolution:
                        width, height = resolution
                        print(f"  {video.name} {Style.DIM}({width}x{height}, {size_text}){Style.RESET_ALL}")
                    else:
                        print(f"  {video.name} {Style.DIM}({size_text}){Style.RESET_ALL}")
                print()

        if self.duplicate_videos:
            existing_dupes = [(v, o, r) for v, o, r in self.duplicate_videos if v.exists()]
            if existing_dupes:
                print(f"{Fore.YELLOW}Duplicates{Style.RESET_ALL}")
                for video, original, reason in existing_dupes:
                    size_text = format_bytes(_safe_size(video))
                    print(f"  {video.name} {Style.DIM}-> {original.name}{Style.RESET_ALL}")
                    print(f"    {Style.DIM}{reason} ({size_text}){Style.RESET_ALL}")
                print()

        if self.held_videos:
            existing_held = [v for v in self.held_videos if v.exists()]
            if existing_held:
                print(f"{Fore.YELLOW}Held (timed out; kept for retry){Style.RESET_ALL}")
                for video in existing_held:
                    print(f"  {video.name} {Style.DIM}({format_bytes(_safe_size(video))}){Style.RESET_ALL}")
                print()

        if self.potential_duplicates:
            print(f"{Style.DIM}Potential duplicates (kept; review manually){Style.RESET_ALL}")
            for video1, video2, similarity in self.potential_duplicates:
                s1 = format_bytes(_safe_size(video1)) if video1.exists() else "?"
                s2 = format_bytes(_safe_size(video2)) if video2.exists() else "?"
                print(f"  {video1.name} {Style.DIM}({s1}){Style.RESET_ALL}")
                print(f"  {video2.name} {Style.DIM}({s2}){Style.RESET_ALL}")
                print(f"    {Style.DIM}Similarity: {similarity:.0%}{Style.RESET_ALL}")
            print()

        # Offer to remove remaining bad videos (never re-deleting already-removed files or unverified ledger hits)
        deleted_set = set(self.deleted_videos)
        candidates = (
            [v for v in self.corrupt_videos if v not in self._ledger_hit_paths]
            + self.sample_videos
            + [v for v, _ in self.low_res_videos]
            + [v for v, _, _ in self.duplicate_videos]
        )
        bad_videos: list[Path] = []
        seen_bad: set[Path] = set()
        for video in candidates:
            if video not in seen_bad and video not in deleted_set and video.exists():
                seen_bad.add(video)
                bad_videos.append(video)

        if bad_videos:
            if auto_delete:
                self._delete_videos(bad_videos)
            else:
                self._prompt_delete(bad_videos)
        elif not (
            self.corrupt_videos
            or self.sample_videos
            or self.low_res_videos
            or self.duplicate_videos
            or self.deleted_videos
            or self.held_videos
        ):
            print(f"{Fore.GREEN}All videos healthy{Style.RESET_ALL}")

        if self.remover is not None and self.remover.quarantined_files > 0 and self.remover.source_root is not None:
            print(
                f"{Style.DIM}Undo: unpackr restore {self.remover.run_id} --source {quote_cli_path(self.remover.source_root)}{Style.RESET_ALL}"
            )

    def _prompt_delete(self, videos: list[Path]) -> None:
        """Prompt user to remove bad videos."""
        total_bytes = sum(_safe_size(v) for v in videos if v.exists())
        verb = removal_verb(self._delete_mode())
        if self._confirm(f"{verb} {len(videos)} videos? {Style.DIM}({format_bytes(total_bytes)}){Style.RESET_ALL}"):
            self._delete_videos(videos)
        else:
            print(f"{Style.DIM}Skipped{Style.RESET_ALL}")

    def _delete_videos(self, videos: list[Path]) -> None:
        """Remove specified videos via Unpackr's Remover (quarantine by default)."""
        deleted_count = 0
        failed_count = 0
        total_bytes = 0
        root = self._active_root
        remover = self._get_remover(videos)
        effective_root = root or remover.source_root
        if effective_root is not None and self._is_linklike_path(effective_root):
            print(
                f"{Fore.RED}Refusing to delete inside symlinked or junctioned root: {effective_root}{Style.RESET_ALL}"
            )
            return
        past = removal_past(remover.mode)
        verb = removal_verb(remover.mode)

        print(f"\n{Style.DIM}{verb}: {len(videos)} files ({remover.mode})...{Style.RESET_ALL}\n")
        tty = sys.stdout.isatty()

        for i, video in enumerate(videos, 1):
            filename = video.name[:55] + "..." if len(video.name) > 55 else video.name
            try:
                if self._is_unsafe_path(video, effective_root):
                    raise RuntimeError(f"Refusing to delete symlinked or out-of-root file: {video}")
                writer = probe_writer(video)
                if writer.status == "active":
                    logging.warning(f"Holding actively written video during cleanup: {video} ({writer.reason})")
                    if video not in self.held_videos:
                        self.held_videos.append(video)
                    continue

                size_bytes = video.stat().st_size

                if tty:
                    status_line = f"  {Style.DIM}[{i}/{len(videos)}]{Style.RESET_ALL} {filename}  {Fore.GREEN}{deleted_count} {past}{Style.RESET_ALL}"
                    if failed_count > 0:
                        status_line += f"  {Fore.RED}{failed_count} failed{Style.RESET_ALL}"
                    print(f"\r{status_line}", end="", flush=True)

                remover.remove(video, self._reason_for_video(video))
                deleted_count += 1
                total_bytes += size_bytes
                if video not in self.deleted_videos:
                    self.deleted_videos.append(video)

                if tty:
                    status_line = f"  {Style.DIM}[{i}/{len(videos)}]{Style.RESET_ALL} {filename}  {Fore.GREEN}{deleted_count} {past}{Style.RESET_ALL}"
                    if failed_count > 0:
                        status_line += f"  {Fore.RED}{failed_count} failed{Style.RESET_ALL}"
                    print(f"\r{status_line}", end="", flush=True)
            except Exception as e:
                failed_count += 1
                logging.warning(f"Skipping unsafe or undeletable video in vhealth: {video} ({e})")
                if tty:
                    print(f"\r{' ' * max(1, terminal_width() - 1)}\r", end="", flush=True)
                print(
                    f"  {Style.DIM}[{i}/{len(videos)}]{Style.RESET_ALL} {filename[:50]}... {Fore.RED}failed{Style.RESET_ALL}"
                )

        if tty:
            print(f"\r{' ' * max(1, terminal_width() - 1)}\r", end="", flush=True)
        size_label = (
            f"{format_bytes(total_bytes)} moved to quarantine"
            if remover.mode == "quarantine"
            else f"{format_bytes(total_bytes)} freed"
        )
        print(f"{Fore.GREEN}{deleted_count} {past}{Style.RESET_ALL} {Style.DIM}({size_label}){Style.RESET_ALL}")

        if failed_count > 0:
            print(f"{Fore.YELLOW}{failed_count} failed{Style.RESET_ALL}")


def build_vhealth_arg_parser() -> argparse.ArgumentParser:
    """Create the vhealth CLI parser with platform-appropriate examples."""
    sample_root = example_destination_path()
    sample_movie = str(Path(sample_root) / "movie.mkv")
    parser = argparse.ArgumentParser(
        **argument_parser_kwargs(),
        description=(
            "Check videos for corruption, find duplicates, and detect samples/low-res files. "
            f"Runs on {platform_label()} (Windows/Linux/macOS supported)."
        ),
        epilog=(
            "Examples:\n"
            f'  vhealth "{sample_root}"\n'
            f'  vhealth "{sample_movie}"\n'
            f'  vhealth "{sample_root}" --delete-bad\n'
            f'  vhealth "{sample_root}" --min-resolution 720p\n'
            "\n"
            "ffmpeg is recommended for full health/resolution checks. "
            "Exact-duplicate hashing and sample-name heuristics still work without it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", nargs="?", help="Video file or folder to check")
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Quick clean: remove detected samples/low-res without prompting (skips full ffmpeg health checks)",
    )
    parser.add_argument(
        "--delete-bad",
        action="store_true",
        help="Automatically remove unhealthy, sample, low-res, and exact-duplicate videos (honors delete_mode)",
    )
    parser.add_argument(
        "--min-resolution",
        metavar="RES",
        type=_min_resolution_arg,
        help="Flag videos below this resolution (480p, 720p, 1080p, 1440p, 4k, 2160p)",
    )
    parser.add_argument(
        "--skip-samples", action="store_true", help="Skip sample detection, go straight to health check"
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Reuse verification ledger entries for unchanged files (rolling re-verification still runs)",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="Force fresh verification of every file even when --incremental is set",
    )
    answers = parser.add_mutually_exclusive_group()
    answers.add_argument("--yes", "-y", action="store_true", help="Answer yes to delete prompts (no terminal needed)")
    answers.add_argument("--no", "-n", action="store_true", help="Answer no to delete prompts (read-only)")
    parser.add_argument("--json", action="store_true", help="Print a JSON summary instead of the report")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors (also respects NO_COLOR)")
    parser.add_argument("-c", "--config", type=existing_file_path, help="Path to an existing custom config file")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show verbose output (ffmpeg messages, etc.)")
    parser.add_argument("--version", action="version", version=f"vhealth {__version__}")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Main entry point for vhealth command."""
    configure_windows_console_utf8()
    parser = build_vhealth_arg_parser()
    args = parser.parse_args(argv)

    if not args.path:
        parser.error("path is required")
    if getattr(args, "no", False) and (getattr(args, "delete_bad", False) or getattr(args, "clean", False)):
        parser.error("--no cannot be combined with --delete-bad or --clean")

    env_unpackr_no_color = os.environ.get("UNPACKR_NO_COLOR", "").strip().lower() in {"1", "true", "yes", "on"}
    if (
        getattr(args, "no_color", False)
        or env_unpackr_no_color
        or os.environ.get("NO_COLOR") is not None
        or os.environ.get("TERM", "").strip().lower() == "dumb"
    ):
        os.environ.setdefault("NO_COLOR", "1")
        init(autoreset=True, strip=True)
    if getattr(args, "json", False):
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        error_text: str | None = None
        with redirect_stdout(buffer):
            try:
                checker = _run(args)
                code = 0
            except SystemExit as e:
                checker, code = None, int(e.code or 0)
                if code != 0:
                    cleaned_lines = [
                        _ANSI_RE.sub("", line).strip() for line in buffer.getvalue().splitlines() if line.strip()
                    ]
                    cleaned_lines = [line for line in cleaned_lines if line]
                    error_text = cleaned_lines[-1] if cleaned_lines else f"vhealth exited with code {code}"
        print(json.dumps(_json_summary(checker, args, code, error=error_text), indent=2))
        sys.exit(code)
    _run(args)


def _json_summary(
    checker: VideoHealthChecker | None,
    args: argparse.Namespace,
    code: int,
    *,
    error: str | None = None,
) -> VHealthSummary:
    summary: VHealthSummary = {"tool": "vhealth", "version": __version__, "path": args.path, "exit_code": code}
    if error:
        summary["error"] = error
    if checker is not None:
        summary["counts"] = {
            "healthy": len(checker.healthy_videos),
            "corrupt": len(checker.corrupt_videos),
            "samples": len(checker.sample_videos),
            "low_quality": len(checker.low_res_videos),
            "duplicates": len(checker.duplicate_videos),
            "potential_duplicates": len(checker.potential_duplicates),
            "held": len(checker.held_videos),
            "deleted": len(checker.deleted_videos),
            "checked_fresh": checker.checked_fresh,
            "reused_from_ledger": checker.reused_from_ledger,
        }
        summary["corrupt"] = [str(video) for video in checker.corrupt_videos]
        summary["samples"] = [str(video) for video in checker.sample_videos]
        summary["low_quality"] = [str(video) for video, _ in checker.low_res_videos]
        summary["duplicates"] = [str(video) for video, _, _ in checker.duplicate_videos]
        summary["duplicate_pairs"] = [
            {"duplicate": str(dup), "keeper": str(keeper), "reason": reason}
            for dup, keeper, reason in checker.duplicate_videos
        ]
        summary["potential_duplicate_pairs"] = [
            {"file1": str(a), "file2": str(b), "similarity": round(score, 3)}
            for a, b, score in checker.potential_duplicates
        ]
        summary["deleted"] = [str(video) for video in checker.deleted_videos]
        if checker.remover is not None:
            summary["removal"] = {"mode": checker.remover.mode, "run_id": checker.remover.run_id}
        if checker.held_videos:
            summary["held"] = [str(video) for video in checker.held_videos]
    return summary


def _run(args: argparse.Namespace) -> VideoHealthChecker:
    """Run vhealth with parsed arguments and return the checker."""

    # Setup logging
    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(message)s")
    else:
        logging.basicConfig(level=logging.CRITICAL, format="%(message)s")  # Suppress all but critical

    # Print header
    print(f"\n{Fore.CYAN}vhealth{Style.RESET_ALL} {Style.DIM}v{__version__}{Style.RESET_ALL}")
    print(f"{Style.DIM}Check videos for corruption, duplicates, samples · {platform_label()}{Style.RESET_ALL}\n")

    # Load config
    config_path = Path(args.config) if args.config else config_file("config.json")
    config = Config(config_path)
    if not getattr(config, "is_valid", True):
        print(f"\n{Fore.RED}Error: Configuration file is invalid or unavailable: {config_path}{Style.RESET_ALL}")
        sys.exit(1)

    # Validate path (expand ~ and relative segments first).
    path = Path(args.path).expanduser()
    try:
        path_exists = path.exists()
    except OSError as e:
        print(f"\n{Fore.RED}Error: Cannot access path: {path} ({e}){Style.RESET_ALL}")
        sys.exit(1)

    if not path_exists:
        print(f"\n{Fore.RED}Error: Path does not exist: {path}{Style.RESET_ALL}")
        sys.exit(1)

    checker = VideoHealthChecker(config)
    if getattr(args, "yes", False):
        checker.assume = True
    elif getattr(args, "no", False) or getattr(args, "json", False):
        checker.assume = False
    auto_delete = args.clean or args.delete_bad
    # Warn when ffmpeg is missing for any mode that relies on decode/metadata checks.
    if checker.resolve_ffmpeg_command() is None:
        print(f"{Fore.YELLOW}WARNING:{Style.RESET_ALL} ffmpeg not found on {platform_label()}.")
        print(f"  {Style.DIM}{tool_missing_hint('ffmpeg')}{Style.RESET_ALL}")
        print(
            f"  {Style.DIM}Continuing with sample/duplicate heuristics; full corruption checks will be limited.{Style.RESET_ALL}\n"
        )

    # Show mode and countdown
    delete_mode_getter = getattr(checker, "_delete_mode", None)
    raw_mode = delete_mode_getter() if callable(delete_mode_getter) else "quarantine"
    delete_mode = raw_mode if isinstance(raw_mode, str) else "quarantine"
    if auto_delete:
        verb_low = removal_verb(delete_mode).lower()
        print(f"{Fore.YELLOW}WARNING:{Style.RESET_ALL} vhealth will automatically {verb_low} ({delete_mode}):")
        if not args.skip_samples:
            print(f"  {Fore.RED}•{Style.RESET_ALL} Sample and preview videos")
        if not args.clean:
            print(f"  {Fore.RED}•{Style.RESET_ALL} Duplicate videos (byte-exact copies)")
            print(f"  {Fore.RED}•{Style.RESET_ALL} Corrupt videos (failed health checks)")
            print(f"  {Fore.RED}•{Style.RESET_ALL} Low-quality videos (<= 480p or < 1000 kb/s)")
        if args.min_resolution:
            print(f"  {Fore.RED}•{Style.RESET_ALL} Low-resolution videos (below {args.min_resolution})")
    else:
        print(f"{Fore.CYAN}Read-only scan mode:{Style.RESET_ALL} no files will be removed unless you confirm prompts.")
    print(f"\n{Style.DIM}Scanning: {path}{Style.RESET_ALL}")
    print(f"{Style.DIM}Press Ctrl+C to cancel{Style.RESET_ALL}\n")

    # Countdown (only when someone at a terminal could still cancel)
    if auto_delete and _stdin_is_tty() and not getattr(args, "yes", False):
        import time

        for i in range(5, 0, -1):
            print(f"\r{Style.DIM}Starting delete-enabled scan in {i}...{Style.RESET_ALL}", end="", flush=True)
            time.sleep(1)
        print(f"\r{' ' * 45}\r", end="", flush=True)  # Clear countdown line
    elif auto_delete:
        print(f"{Style.DIM}Starting delete-enabled scan ({delete_mode})...{Style.RESET_ALL}")
    else:
        print(f"{Style.DIM}Starting read-only scan...{Style.RESET_ALL}")

    # Run health check
    try:
        checker.check_path(
            path,
            min_resolution=args.min_resolution,
            skip_samples=args.skip_samples,
            skip_health=args.clean,  # --clean flag enables skip_health for auto-delete
            delete_bad=auto_delete,
            incremental=getattr(args, "incremental", False),
            recheck=getattr(args, "recheck", False),
        )
        checker.print_summary(auto_delete=auto_delete)
    except KeyboardInterrupt:
        print(f"\n{Fore.YELLOW}Cancelled by user{Style.RESET_ALL}")
        sys.exit(1)
    except Exception as e:
        print(f"\n{Fore.RED}Error: {e}{Style.RESET_ALL}")
        logging.error("Health check failed", exc_info=True)
        sys.exit(1)

    print()
    return checker


if __name__ == "__main__":
    main()
