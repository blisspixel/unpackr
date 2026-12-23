"""
Video processing for Unpackr.
Handles video file health checks and validation.
"""

import contextlib
import logging
import re
import struct
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast, overload

from unpackr.core.config import ConfigSource
from unpackr.core.safety_invariants import ValidationCache, ValidationDecision, ValidationResult
from unpackr.core.tool_evidence import EndReason, ToolEvidence, infer_end_reason
from unpackr.utils.error_messages import log_error
from unpackr.utils.safety import ProcessTracker, SafetyLimits, SubprocessSafety
from unpackr.utils.system_check import SystemCheck

type Resolution = tuple[int, int] | None
# (is_healthy, is_low_quality, quality_reason, resolution)
type QualityResult = tuple[bool, bool, str | None, Resolution]
type HealthResult = bool | QualityResult

# ffmpeg stderr phrases that mean the file is damaged or incomplete.
CORRUPTION_INDICATORS = (
    "invalid data",
    "corrupt",
    "truncated",
    "incomplete",
    "error while decoding",
    "moov atom not found",
    "header missing",
    "premature end",
    "ended prematurely",
    "partial file",
    "unexpected end",
)

# A demux pass that reaches less than this share of the declared duration
# (and falls short by more than TRUNCATION_MIN_GAP_SECONDS) is truncated.
TRUNCATION_MIN_RATIO = 0.9
TRUNCATION_MIN_GAP_SECONDS = 2.0


@dataclass(frozen=True)
class VideoVerdict:
    """Outcome of one video check.

    category is one of "healthy", "preview", "corrupt", "truncated", "held" or "unverified".
    "preview" means the file is a real video that is too short to be the wanted
    content (a preview, sample or trailer); it is removed like a sample, not
    reported as damage. "held" means the check did not finish (for example a
    timeout, OS permission error, or cancel) so the video is kept for retry rather than removed.
    """

    ok: bool
    category: str
    reason_code: str
    detail: str = ""
    evidence: ToolEvidence | None = None


_FFMPEG_MACHINE_EXIT_BYTES = frozenset({243, 251, 244, 254})  # -EACCES, -EIO, -ENOMEM, -ENOENT
_FFMPEG_MACHINE_PHRASES = (
    "permission denied",
    "access is denied",
    "input/output error",
    "i/o error",
    "cannot allocate memory",
    "resource temporarily unavailable",
    "stale file handle",
    "operation not permitted",
)
_FFMPEG_MEDIA_ERROR_PHRASES = (
    "invalid data",
    "moov atom not found",
    "could not find codec parameters",
    "error opening input",
    "invalid argument",
    "does not contain any stream",
    "no such stream",
)


def _classify_ffmpeg_machine_or_cancel(
    stderr: str, code: int, end_reason: EndReason, duration_s: float = 0.0
) -> tuple[str, str, ToolEvidence] | None:
    """Return (reason_code, detail, evidence) when ffmpeg ended by cancel, timeout, or OS/machine failure."""
    lower = (stderr or "").lower()
    low_byte = code & 0xFF
    if end_reason == "cancel" or (code != -1 and low_byte == 255):
        ev = ToolEvidence("ffmpeg", code, "cancel", "cancelled", "ffmpeg stopped on cancel", duration_s)
        return "video_cancelled", "ffmpeg stopped on cancel", ev
    if end_reason in ("stall", "cap") or (code == -1 and not _looks_like_missing_executable(stderr)):
        detail = "ffmpeg stalled with no progress" if end_reason == "stall" else "ffmpeg timed out"
        ev = ToolEvidence("ffmpeg", code, end_reason, "machine_failure", detail, duration_s)
        return "video_check_timeout", detail, ev
    for phrase in _FFMPEG_MACHINE_PHRASES:
        if phrase in lower:
            line = next((ln.strip() for ln in stderr.splitlines() if phrase in ln.lower()), phrase)
            ev = ToolEvidence("ffmpeg", code, end_reason, "machine_failure", line, duration_s)
            return "video_unreadable", line, ev
    if code not in (0, 1, -1) and low_byte in _FFMPEG_MACHINE_EXIT_BYTES:
        detail = _summarize_ffmpeg_stderr(stderr) or f"ffmpeg OS error exit {code} (byte {low_byte})"
        ev = ToolEvidence("ffmpeg", code, end_reason, "machine_failure", detail, duration_s)
        return "video_unreadable", detail, ev
    return None


def _config_value(config: Any, key: str, default: Any) -> Any:
    if isinstance(config, dict):
        return cast(dict[str, Any], config).get(key, default)
    getter = getattr(config, "get", None)
    if callable(getter):
        value = getter(key, default)
        return default if value is None else value
    return getattr(config, key, default)


def parse_ffmpeg_duration(stderr: str) -> float | None:
    """Return the container duration in seconds from ffmpeg -i output, or None."""
    for line in stderr.split("\n"):
        if "Duration:" not in line:
            continue
        try:
            duration_str = line.split("Duration:")[1].split(",")[0].strip()
            h, m, sec = duration_str.split(":")
            return int(h) * 3600 + int(m) * 60 + float(sec)
        except ValueError, IndexError:
            continue
    return None


_INPUT_HEADER_LINE_RE = re.compile(r"(?im)^Input #\d+,.*?\bfrom\s+'[^']*':?\s*$")


def _strip_input_path_from_stderr(stderr: str, video_file: Path) -> str:
    """Remove echoed input paths/filenames from ffmpeg stderr before keyword checks."""
    cleaned = _INPUT_HEADER_LINE_RE.sub("", stderr or "")
    for token in (str(video_file), video_file.name):
        if token:
            cleaned = re.sub(re.escape(token), "<input>", cleaned, flags=re.IGNORECASE)
    return cleaned


def parse_progress_seconds(stdout: str) -> float | None:
    """Return the last media position reported by ffmpeg -progress, in seconds."""
    last: float | None = None
    for line in stdout.splitlines():
        key, _, value = line.partition("=")
        raw = value.strip()
        if key in ("out_time_us", "out_time_ms") and raw.isdigit():
            # ffmpeg reports both keys in microseconds; negative sentinels (AV_NOPTS_VALUE) are ignored.
            last = int(raw) / 1_000_000
    return last


_AVI_HEADER_READ_BYTES = 256 * 1024


def parse_avi_header_duration(video_file: Path) -> float | None:
    """Return the declared duration in seconds from an AVI RIFF header, or None.

    Reads only the container header (``avih``, OpenDML ``dmlh``, and video ``strh``)
    without external dependencies. For truncated AVI files where ffmpeg estimates
    duration from the bytes present, the AVI header still carries the original
    declared frame count.
    """
    try:
        with video_file.open("rb") as fh:
            data = fh.read(_AVI_HEADER_READ_BYTES)
    except OSError:
        return None

    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"AVI ":
        return None

    avih_us_per_frame = 0
    avih_total_frames = 0
    odml_total_frames = 0
    strh_durations: list[float] = []

    def walk(start: int, end: int, depth: int = 0) -> None:
        nonlocal avih_us_per_frame, avih_total_frames, odml_total_frames
        if depth >= 16:
            return
        pos = start
        while pos + 8 <= end:
            fourcc = data[pos : pos + 4]
            chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
            payload_start = pos + 8
            payload_end = min(payload_start + chunk_size, end)

            if fourcc == b"LIST" and payload_start + 4 <= payload_end:
                list_type = data[payload_start : payload_start + 4]
                if list_type in (b"hdrl", b"strl", b"odml"):
                    walk(payload_start + 4, payload_end, depth + 1)
            elif fourcc == b"avih" and payload_start + 20 <= payload_end:
                avih_us_per_frame = struct.unpack_from("<I", data, payload_start)[0]
                avih_total_frames = struct.unpack_from("<I", data, payload_start + 16)[0]
            elif fourcc == b"dmlh" and payload_start + 4 <= payload_end:
                odml_total_frames = struct.unpack_from("<I", data, payload_start)[0]
            elif fourcc == b"strh" and payload_start + 36 <= payload_end:
                fcc_type = data[payload_start : payload_start + 4]
                if fcc_type == b"vids":
                    scale, rate = struct.unpack_from("<II", data, payload_start + 20)
                    length = struct.unpack_from("<I", data, payload_start + 32)[0]
                    if scale > 0 and rate > 0 and length > 0:
                        strh_durations.append((length * scale) / rate)

            # RIFF chunks are word-aligned (even byte boundary).
            step = chunk_size + (chunk_size & 1)
            next_pos = payload_start + step
            if next_pos <= pos or next_pos >= end:
                break
            pos = next_pos

    walk(12, len(data))

    candidates: list[float] = list(strh_durations)
    total_frames = max(avih_total_frames, odml_total_frames)
    if avih_us_per_frame > 0 and total_frames > 0:
        candidates.append((avih_us_per_frame * total_frames) / 1_000_000)

    positive = [d for d in candidates if d > 0]
    return max(positive) if positive else None


def _looks_like_missing_executable(stderr: str) -> bool:
    lower = stderr.lower()
    return any(
        marker in lower
        for marker in (
            "no such file or directory",
            "cannot find the file",
            "command not found",
            "not recognized as an internal or external command",
            "winerror 2",
        )
    )


def _summarize_ffmpeg_stderr(stderr: str, limit: int = 200) -> str:
    """Condense non-fatal ffmpeg stderr messages into a single short note."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return ""
    summary = "; ".join(lines)
    return summary if len(summary) <= limit else f"{summary[: limit - 3]}..."


class VideoProcessor:
    """Handles video file validation and health checks."""

    def __init__(self, config: ConfigSource | None = None, process_tracker: ProcessTracker | None = None) -> None:
        """Initialize the video processor.

        Args:
            config: Configuration object
            process_tracker: Object with 'active_process' attribute for cancellation support
        """
        self.config: ConfigSource = config or {}
        self.system_check = SystemCheck(config)
        self.process_tracker = process_tracker
        self.last_verdict: VideoVerdict | None = None
        self.last_duration_seconds: float | None = None

    @property
    def min_duration_seconds(self) -> float:
        """Shortest duration kept as real content; shorter videos are previews."""
        value = _config_value(self.config, "min_video_duration_seconds", 10)
        try:
            return max(0.0, float(value))
        except TypeError, ValueError:
            return 10.0

    def _stall_seconds(self) -> float:
        value = _config_value(self.config, "tool_stall_seconds", 120)
        try:
            return max(0.05, float(value))
        except TypeError, ValueError:
            return 120.0

    def _ffmpeg_cmd(self) -> list[str]:
        return self.system_check.get_tool_command("ffmpeg") or ["ffmpeg"]

    def probe_duration(self, video_file: Path) -> float | None:
        """Read the container duration without decoding (fast, read-only)."""
        try:
            _ok, _out, stderr, _code = SubprocessSafety.run_with_timeout(
                self._ffmpeg_cmd() + ["-nostdin", "-hide_banner", "-protocol_whitelist", "file", "-i", str(video_file)],
                timeout=10,
                operation=f"Video metadata check: {video_file.name}",
                expected_codes=[0, 1],
                process_tracker=self.process_tracker,
            )
        except FileNotFoundError:
            return None
        return parse_ffmpeg_duration(stderr or "")

    def classify_preview(self, duration_seconds: float | None) -> VideoVerdict | None:
        """Return a preview verdict when a known duration is under the minimum."""
        minimum = self.min_duration_seconds
        if duration_seconds and minimum > 0 and duration_seconds < minimum:
            return VideoVerdict(
                ok=False,
                category="preview",
                reason_code="video_too_short",
                detail=f"{duration_seconds:.1f}s is under the {minimum:g}s minimum (preview or sample)",
            )
        return None

    def _fail(self, verdict: VideoVerdict, check_quality: bool, resolution: Resolution = None) -> HealthResult:
        self.last_verdict = verdict
        if check_quality:
            return (False, False, None, resolution)
        return False

    @overload
    def check_video_health(self, video_file: Path, check_quality: Literal[False] = False) -> bool: ...
    @overload
    def check_video_health(self, video_file: Path, check_quality: Literal[True]) -> QualityResult: ...
    @overload
    def check_video_health(self, video_file: Path, check_quality: bool) -> HealthResult: ...

    def check_video_health(self, video_file: Path, check_quality: bool = False) -> HealthResult:
        """
        Check if a video file is healthy and fully playable (not corrupted or partial).

        Validation steps:
        1. File size sanity check (not 0 bytes, reasonable for video)
        2. Read container metadata (duration, bitrate, resolution)
        3. Classify videos shorter than ``min_video_duration_seconds`` as previews
        4. Demux the first video stream to the end, failing on ffmpeg corruption
           messages and on streams that end well before the declared duration
        5. Optional: check for low quality (resolution, bitrate)

        The detailed outcome of the most recent call is kept in ``last_verdict``.

        Args:
            video_file: Path to video file
            check_quality: If True, also check for low quality (resolution < 480p or bitrate < 1000 kb/s)

        Returns:
            If check_quality is False: bool (True if healthy)
            If check_quality is True: tuple (is_healthy: bool, is_low_quality: bool, quality_reason: str, resolution: tuple)
        """
        self.last_verdict = None
        self.last_duration_seconds = None
        try:
            file_size_bytes = video_file.stat().st_size
        except OSError as exc:
            ev = ToolEvidence("preflight", None, "error", "machine_failure", str(exc)[:160])
            return self._fail(
                VideoVerdict(False, "held", "video_unreadable", str(exc)[:160], evidence=ev),
                check_quality,
            )
        file_size_mb = file_size_bytes / (1024 * 1024)

        if file_size_bytes == 0:
            log_error(
                what_failed=f"Video file rejected: {video_file.name}",
                reason="File is empty (0 bytes)",
                action="Check if download completed or extraction failed",
                location=video_file.parent,
            )
            ev = ToolEvidence("preflight", None, "exit", "positive_damage", "0 bytes (empty file)")
            return self._fail(
                VideoVerdict(False, "corrupt", "video_empty_file", "0 bytes (empty file)", evidence=ev), check_quality
            )

        try:
            ffmpeg_cmd = self._ffmpeg_cmd()

            # Step 1: container metadata (ffmpeg prints it to stderr and exits 1 without an output).
            logging.debug(f"Checking video metadata: {video_file.name}")
            SubprocessSafety.clear_last_meta()
            meta_success, _stdout, stderr, meta_code = SubprocessSafety.run_with_timeout(
                ffmpeg_cmd + ["-nostdin", "-protocol_whitelist", "file", "-i", str(video_file)],
                timeout=10,
                operation=f"Video metadata check: {video_file.name}",
                expected_codes=[0, 1],
                process_tracker=self.process_tracker,
            )

            stderr = stderr or ""
            if not meta_success and meta_code == -1 and _looks_like_missing_executable(stderr):
                logging.warning("FFMPEG is not installed. Skipping health check - ASSUMING VIDEO IS GOOD")
                self.last_verdict = VideoVerdict(True, "unverified", "video_unverified_no_ffmpeg", "ffmpeg not found")
                if check_quality:
                    return (True, False, None, None)
                return True

            meta_meta = SubprocessSafety.get_last_meta()
            meta_end = infer_end_reason(
                self.process_tracker,
                code=meta_code,
                success=meta_success,
                meta_end_reason=meta_meta.end_reason if meta_meta is not None else None,
            )
            meta_issue = _classify_ffmpeg_machine_or_cancel(
                stderr, meta_code, meta_end, meta_meta.duration_s if meta_meta is not None else 0.0
            )
            if meta_issue is not None:
                reason_code, detail, ev = meta_issue
                if reason_code == "video_check_timeout":
                    detail = "metadata probe timed out" if "timeout" in stderr.lower() or not stderr else stderr[:160]
                    ev = ToolEvidence("ffmpeg", meta_code, meta_end, "machine_failure", detail)
                log_error(
                    what_failed=f"Video metadata check did not finish: {video_file.name}",
                    reason=detail,
                    action="File kept for retry; check disk/NAS throughput, permissions, and ffmpeg availability",
                    location=video_file.parent,
                )
                return self._fail(
                    VideoVerdict(False, "held", reason_code, detail, evidence=ev),
                    check_quality,
                )

            duration_seconds = parse_ffmpeg_duration(stderr)
            bitrate_kbps = None
            resolution: Resolution = None  # (width, height)
            has_video_stream = False
            for line in stderr.split("\n"):
                if "bitrate:" in line:
                    with contextlib.suppress(ValueError, IndexError):
                        bitrate_kbps = float(line.split("bitrate:")[1].strip().split()[0])
                if "Stream" in line and "Video:" in line and "(attached pic)" not in line.lower():
                    has_video_stream = True
                    if resolution is None:
                        match = re.search(r"(\d{3,5})x(\d{3,5})", line)
                        if match:
                            resolution = (int(match.group(1)), int(match.group(2)))

            allow_na_duration = (not duration_seconds) and has_video_stream and ("duration: n/a" in stderr.lower())
            if not duration_seconds and not allow_na_duration:
                stderr_summary = _summarize_ffmpeg_stderr(stderr)
                if not stderr_summary:
                    ev = ToolEvidence("ffmpeg", meta_code, meta_end, "not_judged", "no ffmpeg metadata output")
                    return self._fail(
                        VideoVerdict(
                            False,
                            "held",
                            "video_unreadable",
                            "ffmpeg returned no diagnostic output",
                            evidence=ev,
                        ),
                        check_quality,
                        resolution,
                    )
                log_error(
                    what_failed=f"Video validation failed: {video_file.name}",
                    reason="Missing or zero duration",
                    action="File may be corrupted or incomplete - re-extract or re-download",
                    location=video_file.parent,
                )
                ev = ToolEvidence("ffmpeg", meta_code, meta_end, "positive_damage", stderr_summary)
                return self._fail(
                    VideoVerdict(False, "corrupt", "video_duration_missing", "no readable duration", evidence=ev),
                    check_quality,
                    resolution,
                )

            if duration_seconds:
                preview = self.classify_preview(duration_seconds)
                if preview is not None:
                    logging.info(f"Preview or sample video: {video_file.name} ({preview.detail})")
                    return self._fail(preview, check_quality, resolution)

            # Step 2: demux the first video stream to the end. -progress reports how far
            # the stream actually reaches, which exposes files cut short even when ffmpeg
            # exits 0 (a truncated Matroska file does). Use temp files so -progress output
            # flushes incrementally on disk and the progress supervisor sees live growth.
            read_timeout = SafetyLimits.calculate_video_timeout(file_size_bytes)
            logging.debug(f"Stream read test: {video_file.name} (timeout {read_timeout}s)")
            SubprocessSafety.clear_last_meta()
            success, stdout, stderr, code = SubprocessSafety.run_with_timeout(
                ffmpeg_cmd
                + [
                    "-nostdin",
                    "-v",
                    "error",
                    "-nostats",
                    "-progress",
                    "pipe:1",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(video_file),
                    "-map",
                    "0:V:0",
                    "-c:v",
                    "copy",
                    "-f",
                    "null",
                    "-",
                ],
                timeout=read_timeout,
                operation=f"Video decode test: {video_file.name}",
                use_temp_files=True,
                process_tracker=self.process_tracker,
                stall_seconds=self._stall_seconds(),
            )

            demux_meta = SubprocessSafety.get_last_meta()
            demux_end = infer_end_reason(
                self.process_tracker,
                code=code,
                success=success,
                meta_end_reason=demux_meta.end_reason if demux_meta is not None else None,
            )
            demux_issue = _classify_ffmpeg_machine_or_cancel(
                stderr or "", code, demux_end, demux_meta.duration_s if demux_meta is not None else 0.0
            )
            if demux_issue is not None:
                reason_code, detail, ev = demux_issue
                if reason_code == "video_check_timeout":
                    detail = f"ffmpeg read check timed out after {read_timeout}s"
                    ev = ToolEvidence("ffmpeg", code, demux_end, "machine_failure", detail)
                log_error(
                    what_failed=f"Video decode test did not finish: {video_file.name}",
                    reason=detail,
                    action="File kept for retry; check disk/NAS throughput, permissions, and ffmpeg availability",
                    location=video_file.parent,
                )
                return self._fail(
                    VideoVerdict(False, "held", reason_code, detail, evidence=ev),
                    check_quality,
                    resolution,
                )

            stderr_lower = _strip_input_path_from_stderr(stderr or "", video_file).lower()
            if not success or code != 0:
                for keyword in CORRUPTION_INDICATORS:
                    if keyword in stderr_lower:
                        category = (
                            "truncated" if keyword in ("ended prematurely", "partial file", "truncated") else "corrupt"
                        )
                        log_error(
                            what_failed=f"Video corruption detected: {video_file.name}",
                            reason=f"Corruption indicator found: {keyword}",
                            action="Re-extract archive or re-download file",
                            location=video_file.parent,
                            details=f"ffmpeg output: {(stderr or '')[:300]}",
                        )
                        ev = ToolEvidence("ffmpeg", code, demux_end, "positive_damage", keyword)
                        return self._fail(
                            VideoVerdict(
                                False, category, f"video_{category}", f"ffmpeg reported '{keyword}'", evidence=ev
                            ),
                            check_quality,
                            resolution,
                        )
                stderr_summary = _summarize_ffmpeg_stderr(stderr or "")
                if any(p in stderr_lower for p in _FFMPEG_MEDIA_ERROR_PHRASES) or stderr_summary:
                    log_error(
                        what_failed=f"Video decode failed: {video_file.name}",
                        reason=f"ffmpeg returned error code {code}",
                        action="File may be corrupted - re-extract or re-download",
                        location=video_file.parent,
                    )
                    ev = ToolEvidence("ffmpeg", code, demux_end, "positive_damage", stderr_summary)
                    return self._fail(
                        VideoVerdict(False, "corrupt", "video_read_failed", f"ffmpeg exit code {code}", evidence=ev),
                        check_quality,
                        resolution,
                    )
                ev = ToolEvidence("ffmpeg", code, demux_end, "not_judged", f"ffmpeg exit {code} with no stderr")
                return self._fail(
                    VideoVerdict(
                        False, "held", "video_tool_error", f"ffmpeg exited {code} without diagnostics", evidence=ev
                    ),
                    check_quality,
                    resolution,
                )

            for keyword in CORRUPTION_INDICATORS:
                if keyword in stderr_lower:
                    log_error(
                        what_failed=f"Video corruption detected: {video_file.name}",
                        reason=f"Corruption indicator found: {keyword}",
                        action="Re-extract archive or re-download file",
                        location=video_file.parent,
                        details=f"ffmpeg output: {(stderr or '')[:300]}",
                    )
                    category = (
                        "truncated" if keyword in ("ended prematurely", "partial file", "truncated") else "corrupt"
                    )
                    ev = ToolEvidence("ffmpeg", code, demux_end, "positive_damage", keyword)
                    return self._fail(
                        VideoVerdict(False, category, f"video_{category}", f"ffmpeg reported '{keyword}'", evidence=ev),
                        check_quality,
                        resolution,
                    )

            reached = parse_progress_seconds(stdout or "")
            if allow_na_duration or not duration_seconds:
                if reached is None or reached <= 0:
                    ev = ToolEvidence("ffmpeg", code, demux_end, "positive_damage", "no readable duration")
                    return self._fail(
                        VideoVerdict(False, "corrupt", "video_duration_missing", "no readable duration", evidence=ev),
                        check_quality,
                        resolution,
                    )
                preview = self.classify_preview(reached)
                if preview is not None:
                    logging.info(f"Preview or sample video: {video_file.name} ({preview.detail})")
                    return self._fail(preview, check_quality, resolution)
                effective_duration = reached
            else:
                declared_duration = duration_seconds
                avi_duration = parse_avi_header_duration(video_file)
                if avi_duration is not None and avi_duration > declared_duration:
                    declared_duration = avi_duration

                if (
                    reached is not None
                    and reached < declared_duration * TRUNCATION_MIN_RATIO
                    and declared_duration - reached > TRUNCATION_MIN_GAP_SECONDS
                ):
                    detail = f"stream ends at {reached:.1f}s of a declared {declared_duration:.1f}s"
                    log_error(
                        what_failed=f"Video appears truncated: {video_file.name}",
                        reason=detail,
                        action="Re-extract archive or re-download file",
                        location=video_file.parent,
                    )
                    ev = ToolEvidence("ffmpeg", code, demux_end, "positive_damage", detail)
                    return self._fail(
                        VideoVerdict(False, "truncated", "video_truncated", detail, evidence=ev),
                        check_quality,
                        resolution,
                    )
                effective_duration = duration_seconds

            is_low_quality = False
            quality_reason: str | None = None
            if check_quality:
                if resolution:
                    width, height = resolution
                    if height <= 480:
                        is_low_quality = True
                        quality_reason = f"Low resolution ({width}x{height})"
                if not is_low_quality and bitrate_kbps and bitrate_kbps < 1000:
                    is_low_quality = True
                    quality_reason = f"Low bitrate ({bitrate_kbps:.0f} kb/s)"
                if not is_low_quality and resolution and bitrate_kbps:
                    width, height = resolution
                    if height >= 1080 and bitrate_kbps < 3000:
                        is_low_quality = True
                        quality_reason = f"Low bitrate for 1080p ({bitrate_kbps:.0f} kb/s)"
                    elif height >= 720 and bitrate_kbps < 1500:
                        is_low_quality = True
                        quality_reason = f"Low bitrate for 720p ({bitrate_kbps:.0f} kb/s)"

            ffmpeg_note = _summarize_ffmpeg_stderr(stderr or "")
            if ffmpeg_note:
                logging.warning(f"Video passed demux with ffmpeg messages: {video_file.name} ({ffmpeg_note})")
            verdict_detail = (
                f"{effective_duration:.1f}s; ffmpeg stderr: {ffmpeg_note}"
                if ffmpeg_note
                else f"{effective_duration:.1f}s"
            )

            quality_suffix = f" - {quality_reason}" if quality_reason else ""
            logging.info(
                f"Video health check PASSED: {video_file.name} ({file_size_mb:.1f}MB, "
                f"{effective_duration:.1f}s){quality_suffix}"
            )
            self.last_verdict = VideoVerdict(True, "healthy", "video_ok", verdict_detail)
            self.last_duration_seconds = effective_duration

            # Register validated video with ValidationCache to prevent accidental deletion
            metadata: dict[str, Any] = {"size_mb": file_size_mb, "duration_s": effective_duration}
            if check_quality:
                metadata["resolution"] = resolution
            decision = ValidationDecision.FAIL_LOW_QUALITY if is_low_quality else ValidationDecision.PASS
            ValidationCache.set(
                video_file,
                ValidationResult(path=video_file, decision=decision, timestamp=datetime.now(), metadata=metadata),
            )

            if check_quality:
                return (True, is_low_quality, quality_reason, resolution)
            return True

        except FileNotFoundError:
            logging.warning("FFMPEG is not installed. Skipping health check - ASSUMING VIDEO IS GOOD")
            self.last_verdict = VideoVerdict(True, "unverified", "video_unverified_no_ffmpeg", "ffmpeg not found")
            if check_quality:
                return (True, False, None, None)
            return True
        except Exception as e:
            log_error(
                what_failed=f"Video health check failed: {video_file.name}",
                reason=str(e),
                action="Check if file is accessible and ffmpeg is working",
                location=video_file.parent,
            )
            ev = ToolEvidence("ffmpeg", None, "error", "machine_failure", str(e)[:200])
            return self._fail(
                VideoVerdict(False, "held", "video_check_error", str(e)[:200], evidence=ev), check_quality
            )

    def is_sample_file(self, video_file: Path, min_size_mb: int = 50) -> bool:
        """
        Check if a video file is likely a sample (too small).

        Args:
            video_file: Path to video file
            min_size_mb: Minimum size in MB to not be considered a sample

        Returns:
            True if file is likely a sample, False otherwise
        """
        # Check if file exists first
        if not video_file.exists():
            return False

        # Check filename for 'sample' keyword
        if "sample" in video_file.name.lower():
            return True

        # Check file size
        try:
            size_mb = video_file.stat().st_size / (1024 * 1024)
            return size_mb < min_size_mb
        except OSError, FileNotFoundError:
            return False
