"""
Safety mechanisms for Unpackr.
Prevents infinite loops, deadlocks, and runaway processes.
"""

from __future__ import annotations

import codecs
import ctypes
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self

if TYPE_CHECKING:
    from unpackr.core.tool_evidence import EndReason

_REAL_POPEN = subprocess.Popen


class TimeoutException(Exception):
    """Exception raised when operation exceeds timeout."""

    pass


class ProcessTracker(Protocol):
    """Minimal protocol for cancellation-aware subprocess tracking."""

    active_process: Any | None


@dataclass(frozen=True)
class SubprocessMeta:
    """How the most recent SubprocessSafety call on this thread completed."""

    end_reason: EndReason
    duration_s: float
    max_idle_s: float
    returncode: int


_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobObjectBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobObjectExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInfo),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win32_kernel32() -> Any | None:
    if sys.platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    k32 = windll.kernel32
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k32.SetInformationJobObject.restype = ctypes.c_int
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateJobObject.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32


class _ManagedProcess:
    """Owns a child process group / Win32 Job Object so orphans and cancels are handled cleanly."""

    def __init__(self, process: Any, *, isolated: bool) -> None:
        self.process = process
        self.isolated = isolated
        self.pgid: int | None = None
        self.job_handle: int | None = None
        self._lock = threading.Lock()
        self.terminated = False

        if not isolated:
            return
        if os.name == "posix":
            pid = getattr(process, "pid", None)
            getpgid_fn = getattr(os, "getpgid", None)
            if isinstance(pid, int) and pid > 0 and callable(getpgid_fn):
                with suppress(OSError):
                    pgid_val = getpgid_fn(pid)
                    if isinstance(pgid_val, int):
                        self.pgid = pgid_val
        elif sys.platform == "win32":
            raw_handle = getattr(process, "_handle", None)
            if raw_handle:
                self._attach_job(int(raw_handle))

    def _attach_job(self, proc_handle: int) -> None:
        k32 = _win32_kernel32()
        if k32 is None:
            return
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return
        info = _JobObjectExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            k32.CloseHandle(job)
            return
        if not k32.AssignProcessToJobObject(job, ctypes.c_void_p(proc_handle)):
            logging.debug("Could not assign subprocess to Win32 Job Object; falling back to process termination")
            k32.CloseHandle(job)
            return
        self.job_handle = int(job)

    def terminate_group(self, *, force: bool = False) -> None:
        with self._lock:
            self.terminated = True
            if sys.platform == "win32":
                k32 = _win32_kernel32()
                if self.job_handle and k32 is not None:
                    with suppress(OSError, ValueError):
                        k32.TerminateJobObject(ctypes.c_void_p(self.job_handle), 1)
                    with suppress(OSError, ValueError):
                        k32.CloseHandle(ctypes.c_void_p(self.job_handle))
                    self.job_handle = None
                with suppress(OSError):
                    self.process.kill()
                return

            killpg_fn = getattr(os, "killpg", None)
            if self.pgid is not None and callable(killpg_fn):
                sigterm = getattr(signal, "SIGTERM", 15)
                sigkill = getattr(signal, "SIGKILL", sigterm)
                with suppress(OSError):
                    killpg_fn(self.pgid, sigkill if force else sigterm)
                if not force:
                    deadline = time.monotonic() + 1.5
                    poll_fn = getattr(self.process, "poll", None)
                    while callable(poll_fn) and poll_fn() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    if callable(poll_fn) and poll_fn() is None:
                        with suppress(OSError):
                            killpg_fn(self.pgid, sigkill)
                return

            with suppress(OSError):
                if force:
                    self.process.kill()
                else:
                    self.process.terminate()

    def close(self) -> None:
        with self._lock:
            if sys.platform == "win32" and self.job_handle:
                k32 = _win32_kernel32()
                if k32 is not None:
                    with suppress(OSError, ValueError):
                        k32.CloseHandle(ctypes.c_void_p(self.job_handle))
                self.job_handle = None


_ACTIVE_MANAGED_LOCK = threading.Lock()
_ACTIVE_MANAGED: dict[int, _ManagedProcess] = {}


def _popen_group_kwargs() -> dict[str, Any]:
    """Subprocess creation kwargs for process-group isolation on the current OS."""
    if os.name == "posix":
        return {"start_new_session": True}
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {}


def _watch_dir_signature(watch_dir: Path | None) -> tuple[int, int, int]:
    """Cheap shallow+1 signature (file_count, total_bytes, max_mtime_ns) inside staging dir."""
    if watch_dir is None:
        return (0, 0, 0)
    count = 0
    total = 0
    max_mtime = 0
    stack: list[str] = [os.fspath(watch_dir)]
    visited = 0
    try:
        while stack and visited < 512:
            current = stack.pop()
            with os.scandir(current) as it:
                for entry in it:
                    visited += 1
                    if visited > 512:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            st = entry.stat(follow_symlinks=False)
                            count += 1
                            total += st.st_size
                            if st.st_mtime_ns > max_mtime:
                                max_mtime = st.st_mtime_ns
                    except OSError:
                        continue
    except OSError:
        return (0, 0, 0)
    return (count, total, max_mtime)


def _sample_io_total(pid: int | None) -> int:
    """Return read_bytes + write_bytes for ``pid`` and its descendants on Linux/Windows, or 0."""
    if not isinstance(pid, int) or pid <= 0:
        return 0
    try:
        import psutil

        proc = psutil.Process(pid)
        total = 0
        targets = [proc]
        with suppress(psutil.Error):
            targets.extend(proc.children(recursive=True))
        for target in targets:
            with suppress(psutil.Error, AttributeError):
                io_fn = getattr(target, "io_counters", None)
                if callable(io_fn):
                    counters = io_fn()
                    total += int(getattr(counters, "read_bytes", 0)) + int(getattr(counters, "write_bytes", 0))
        return total
    except Exception:
        return 0


def _drain_stream(stream: Any, chunks: list[str], byte_counter: list[int], lock: threading.Lock) -> None:
    if stream is None:
        return
    try:
        raw = getattr(stream, "buffer", None)
        if raw is not None and callable(getattr(raw, "read1", None)):
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                while True:
                    data = raw.read1(4096)
                    if not data:
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            chunks.append(tail)
                        break
                    text = decoder.decode(data, final=False)
                    if text:
                        chunks.append(text)
                    with lock:
                        byte_counter[0] += len(data)
            except Exception:
                return
            return

        read_fn = getattr(stream, "readline", None) or getattr(stream, "read", None)
        if not callable(read_fn):
            return
        try:
            while True:
                chunk = read_fn()
                if not chunk:
                    break
                chunks.append(str(chunk))
                with lock:
                    byte_counter[0] += len(str(chunk))
        except Exception:
            return
    finally:
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            with suppress(Exception):
                close_fn()


class SafetyLimits:
    """Centralized safety configuration."""

    # Process timeouts (seconds) - Defaults for small files
    RAR_EXTRACTION_TIMEOUT = 300  # 5 minutes per RAR (default, will be calculated dynamically)
    PAR2_REPAIR_TIMEOUT = 600  # 10 minutes per PAR2 (default, will be calculated dynamically)
    VIDEO_CHECK_TIMEOUT = 180  # 3 minutes minimum per video (scales with file size)
    VIDEO_CHECK_MAX_TIMEOUT = 7200  # 2 hours cap for full stream read check
    FFMPEG_TIMEOUT = 45  # 45 seconds for ffmpeg

    # PERFORMANCE: Dynamic timeout calculation parameters
    # Conservative speed assumptions for busy HDDs and NAS shares
    RAR_EXTRACTION_SPEED_MB_PER_SEC = 10
    PAR2_REPAIR_SPEED_MB_PER_SEC = 10  # Applied to total protected data size
    VIDEO_CHECK_SPEED_MB_PER_SEC = 20  # Conservative sequential demux rate (MiB/s)

    # Retry limits (defaults; runtime uses Config values when available)
    MAX_FILE_DELETE_RETRIES = 5
    MAX_FILE_RELEASE_WAIT = 10
    MAX_FOLDER_DELETE_RETRIES = 2

    # Process wait limits
    FILE_RELEASE_CHECK_DELAY = 1  # seconds
    DELETE_RETRY_DELAY = 1  # seconds
    FOLDER_CLEANUP_DELAY = 5  # seconds

    # Total operation limits (defaults; runtime uses Config values when available)
    MAX_VIDEOS_PER_FOLDER = 500  # Safety limit
    MAX_SUBFOLDERS_DEPTH = 20  # Prevent infinite recursion
    MAX_TOTAL_PROCESSING_TIME = 3600 * 48  # 48 hours total
    MAX_SUBPROCESS_CAPTURE_BYTES = 64 * 1024  # Bound stdout/stderr returned from temp files

    @staticmethod
    def calculate_rar_timeout(file_size_bytes: int) -> int:
        """
        Calculate dynamic timeout for RAR extraction based on file size.

        PERFORMANCE: Handles large archives (50GB+) that would timeout with fixed 5min limit.
        Uses conservative speed assumption (10MB/s) to allow for slower drives.

        Args:
            file_size_bytes: Size of archive file in bytes

        Returns:
            Timeout in seconds (minimum 300 = 5 minutes)
        """
        if file_size_bytes <= 0:
            return SafetyLimits.RAR_EXTRACTION_TIMEOUT

        size_mb = file_size_bytes / (1024 * 1024)
        # Calculate expected time + 50% buffer
        expected_seconds = size_mb / SafetyLimits.RAR_EXTRACTION_SPEED_MB_PER_SEC
        timeout = int(expected_seconds * 1.5)

        # Minimum 5 minutes, maximum 2 hours
        return max(300, min(timeout, 7200))

    @staticmethod
    def calculate_par2_timeout(protected_data_bytes: int) -> int:
        """
        Calculate dynamic timeout for PAR2 verify/repair based on protected data size.

        Verifying and repairing reads every protected file, so runtime scales with
        the protected data rather than the parity files alone.

        Args:
            protected_data_bytes: Combined size of the folder's protected data in bytes

        Returns:
            Timeout in seconds (minimum 600 = 10 minutes, cap 6 hours)
        """
        floor = SafetyLimits.PAR2_REPAIR_TIMEOUT
        if protected_data_bytes <= 0:
            return floor

        size_mb = protected_data_bytes / (1024 * 1024)
        # Conservative rate with 50% safety margin
        expected_seconds = size_mb / SafetyLimits.PAR2_REPAIR_SPEED_MB_PER_SEC
        timeout = int(expected_seconds * 1.5)

        # Minimum 10 minutes, maximum 6 hours
        return max(floor, min(timeout, max(floor, 21600)))

    @staticmethod
    def calculate_video_timeout(file_size_bytes: int) -> int:
        """
        Calculate dynamic timeout for a full video demux pass based on file size.

        Uses a 180s floor plus size divided by a conservative read rate, capped at 2 hours.

        Args:
            file_size_bytes: Size of video file in bytes

        Returns:
            Timeout in seconds (minimum VIDEO_CHECK_TIMEOUT, cap VIDEO_CHECK_MAX_TIMEOUT)
        """
        floor = SafetyLimits.VIDEO_CHECK_TIMEOUT
        if file_size_bytes <= 0:
            return floor

        size_mb = file_size_bytes / (1024 * 1024)
        timeout = int(floor + (size_mb / SafetyLimits.VIDEO_CHECK_SPEED_MB_PER_SEC))
        return max(floor, min(timeout, max(floor, SafetyLimits.VIDEO_CHECK_MAX_TIMEOUT)))


class TimeoutGuard:
    """Context manager for timeout protection."""

    def __init__(self, timeout: int, operation: str = "Operation") -> None:
        """
        Initialize timeout guard.

        Args:
            timeout: Timeout in seconds
            operation: Description of operation for logging
        """
        self.timeout = timeout
        self.operation = operation
        self.timer: threading.Timer | None = None
        self.timed_out = False

    def _timeout_handler(self) -> None:
        """Handle timeout event."""
        self.timed_out = True
        logging.error(f"{self.operation} exceeded timeout of {self.timeout} seconds")

    def __enter__(self) -> Self:
        """Start timeout timer."""
        self.timer = threading.Timer(self.timeout, self._timeout_handler)
        self.timer.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Literal[False]:
        """Cancel timeout timer."""
        if self.timer:
            self.timer.cancel()

        if self.timed_out:
            raise TimeoutException(f"{self.operation} timed out after {self.timeout} seconds")

        return False


def timeout_decorator(seconds: int, operation: str = "Operation") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Decorator to add timeout to functions.

    Args:
        seconds: Timeout in seconds
        operation: Description for logging
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with TimeoutGuard(seconds, operation):
                return func(*args, **kwargs)

        return wrapper

    return decorator


class SubprocessSafety:
    """Safe subprocess execution with progress supervision, timeout, and process-group ownership."""

    _meta_tls = threading.local()

    @classmethod
    def clear_last_meta(cls) -> None:
        cls._meta_tls.last = None

    @classmethod
    def get_last_meta(cls) -> SubprocessMeta | None:
        val = getattr(cls._meta_tls, "last", None)
        return val if isinstance(val, SubprocessMeta) else None

    @classmethod
    def _set_last_meta(cls, meta: SubprocessMeta) -> None:
        cls._meta_tls.last = meta

    @staticmethod
    def terminate_active(process_tracker: ProcessTracker | None, *, force: bool = False) -> bool:
        """Terminate the currently tracked process and its process group / Job Object."""
        if process_tracker is None:
            return False
        proc = getattr(process_tracker, "active_process", None)
        if proc is None:
            return False
        with _ACTIVE_MANAGED_LOCK:
            managed = _ACTIVE_MANAGED.get(id(proc))
        if managed is not None:
            managed.terminate_group(force=force)
            return True
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
            return True
        except Exception:
            return False

    @staticmethod
    def _wait_with_progress(
        process: Any,
        managed: _ManagedProcess,
        *,
        cap_seconds: float,
        stall_seconds: float | None,
        operation: str,
        process_tracker: ProcessTracker | None,
        stdout_path: Path | None = None,
        stderr_path: Path | None = None,
        watch_dir: Path | None = None,
        pipe_counter: list[int] | None = None,
        pipe_lock: threading.Lock | None = None,
    ) -> SubprocessMeta:
        start = time.monotonic()
        last_progress = start
        max_idle = 0.0

        # Compatibility path for minimal Popen test doubles that only expose wait()/kill().
        poll_fn = getattr(process, "poll", None)
        if not callable(poll_fn):
            try:
                rc = process.wait(timeout=cap_seconds)
                if managed.terminated or getattr(process_tracker, "cancellation_requested", False):
                    return SubprocessMeta("cancel", time.monotonic() - start, 0.0, -1)
                raw_rc = getattr(process, "returncode", None)
                rc_int = raw_rc if isinstance(raw_rc, int) else (rc if isinstance(rc, int) else 0)
                return SubprocessMeta("exit", time.monotonic() - start, 0.0, rc_int)
            except subprocess.TimeoutExpired:
                managed.terminate_group(force=True)
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=2)
                return SubprocessMeta("cap", time.monotonic() - start, time.monotonic() - start, -1)

        if managed.terminated or getattr(process_tracker, "cancellation_requested", False):
            managed.terminate_group()
            with suppress(subprocess.TimeoutExpired, OSError):
                process.wait(timeout=2)
            return SubprocessMeta("cancel", time.monotonic() - start, 0.0, -1)

        # Fast-exit check so short metadata probes and unit commands pay near-zero overhead.
        quick_wait = min(0.05, max(0.001, cap_seconds))
        try:
            rc = process.wait(timeout=quick_wait)
            if managed.terminated or getattr(process_tracker, "cancellation_requested", False):
                return SubprocessMeta("cancel", time.monotonic() - start, 0.0, -1)
            rc_val = rc if isinstance(rc, int) else (getattr(process, "returncode", 0) or 0)
            rc_int = rc_val if isinstance(rc_val, int) else 0
            return SubprocessMeta("exit", time.monotonic() - start, 0.0, rc_int)
        except subprocess.TimeoutExpired:
            pass

        def _read_pipe_bytes() -> int:
            if pipe_counter is None:
                return 0
            if pipe_lock is not None:
                with pipe_lock:
                    return pipe_counter[0]
            return pipe_counter[0]

        def _sample_progress() -> tuple[int, tuple[int, int, int], int]:
            out_bytes = _read_pipe_bytes()
            for p in (stdout_path, stderr_path):
                if p is not None:
                    with suppress(OSError):
                        out_bytes += p.stat().st_size
            dir_sig = _watch_dir_signature(watch_dir)
            io_bytes = _sample_io_total(getattr(process, "pid", None))
            return (out_bytes, dir_sig, io_bytes)

        prev_sig = _sample_progress()
        last_sample_at = time.monotonic()
        poll_step = min(0.25, max(0.005, cap_seconds / 2.0))
        sample_interval = 1.0
        if stall_seconds is not None:
            sample_interval = min(1.0, max(0.05, stall_seconds / 4.0))
            poll_step = min(poll_step, sample_interval)

        while True:
            if getattr(process_tracker, "cancellation_requested", False):
                logging.info(f"[SAFETY] {operation} cancelled by user - stopping process group")
                managed.terminate_group()
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=2)
                elapsed = time.monotonic() - start
                return SubprocessMeta("cancel", elapsed, max(max_idle, time.monotonic() - last_progress), -1)

            rc_now = poll_fn()
            if rc_now is not None:
                elapsed = time.monotonic() - start
                max_idle = max(max_idle, time.monotonic() - last_progress)
                if managed.terminated or getattr(process_tracker, "cancellation_requested", False):
                    return SubprocessMeta("cancel", elapsed, max_idle, -1)
                rc_now_int = rc_now if isinstance(rc_now, int) else 0
                logging.debug(
                    f"[SAFETY] {operation} ended=exit code={rc_now_int} duration={elapsed:.2f}s max_idle={max_idle:.2f}s"
                )
                return SubprocessMeta("exit", elapsed, max_idle, rc_now_int)

            now = time.monotonic()
            if now - last_sample_at >= sample_interval or (
                stall_seconds is not None and (now - last_progress) >= stall_seconds
            ):
                cur_sig = _sample_progress()
                last_sample_at = now
                if cur_sig != prev_sig:
                    prev_sig = cur_sig
                    last_progress = now

            idle = now - last_progress
            max_idle = max(max_idle, idle)
            elapsed = now - start

            if stall_seconds is not None and idle >= stall_seconds:
                logging.warning(f"[SAFETY] {operation} STALL ({idle:.1f}s without progress) - killing process group")
                managed.terminate_group(force=True)
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=2)
                return SubprocessMeta("stall", time.monotonic() - start, max_idle, -1)

            if elapsed >= cap_seconds:
                logging.warning(f"[SAFETY] {operation} TIMEOUT - killing process")
                managed.terminate_group(force=True)
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=2)
                return SubprocessMeta("cap", time.monotonic() - start, max_idle, -1)

            remaining_cap = max(0.001, cap_seconds - elapsed)
            sleep_for = min(poll_step, remaining_cap)
            if stall_seconds is not None:
                sleep_for = min(sleep_for, max(0.001, stall_seconds - idle))
            time.sleep(sleep_for)

    @staticmethod
    def _read_bounded_text(path: Path, max_bytes: int | None = None) -> str:
        """
        Read a bounded sample from subprocess output.

        Large archive tools can produce one line per file. Keep enough context for
        diagnostics without loading attacker-controlled output fully into memory.
        """
        if max_bytes is None:
            max_bytes = SafetyLimits.MAX_SUBPROCESS_CAPTURE_BYTES

        size = path.stat().st_size
        if size <= max_bytes:
            return path.read_text(encoding="utf-8", errors="replace")

        head_bytes = max_bytes // 2
        tail_bytes = max_bytes - head_bytes
        with path.open("rb") as output_file:
            head = output_file.read(head_bytes)
            output_file.seek(max(0, size - tail_bytes))
            tail = output_file.read(tail_bytes)

        omitted = max(0, size - len(head) - len(tail))
        head_text = head.decode("utf-8", errors="replace")
        tail_text = tail.decode("utf-8", errors="replace")
        return f"{head_text}\n... [truncated {omitted} bytes of subprocess output] ...\n{tail_text}"

    @staticmethod
    def run_with_timeout(
        cmd: list[str],
        timeout: int | float,
        cwd: Path | None = None,
        operation: str = "Subprocess",
        expected_codes: list[int] | None = None,
        use_temp_files: bool = False,
        process_tracker: ProcessTracker | None = None,
        stall_seconds: float | None = None,
        watch_dir: Path | None = None,
    ) -> tuple[bool, str, str, int]:
        """
        Run subprocess with progress supervision, process-group ownership, and buffer protection.

        Returns:
            Tuple of (success: bool, stdout: str, stderr: str, returncode: int)
        """
        SubprocessSafety.clear_last_meta()
        isolated = subprocess.Popen is _REAL_POPEN
        popen_kwargs: dict[str, Any] = _popen_group_kwargs() if isolated else {}
        cap_seconds = float(timeout)
        if stall_seconds is not None and cap_seconds >= 10:
            cap_seconds = max(cap_seconds, 86400.0)

        try:
            logging.debug(f"[SAFETY] Starting {operation} with cap={cap_seconds}s stall={stall_seconds}")

            if use_temp_files:
                with (
                    tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8") as stdout_file,
                    tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8") as stderr_file,
                ):
                    stdout_path = Path(stdout_file.name)
                    stderr_path = Path(stderr_file.name)
                    managed: _ManagedProcess | None = None
                    try:
                        process = subprocess.Popen(
                            cmd,
                            stdout=stdout_file,
                            stderr=stderr_file,
                            cwd=cwd,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            **popen_kwargs,
                        )
                        managed = _ManagedProcess(process, isolated=isolated)
                        with _ACTIVE_MANAGED_LOCK:
                            _ACTIVE_MANAGED[id(process)] = managed
                        if process_tracker:
                            process_tracker.active_process = process

                        meta = SubprocessSafety._wait_with_progress(
                            process,
                            managed,
                            cap_seconds=cap_seconds,
                            stall_seconds=stall_seconds,
                            operation=operation,
                            process_tracker=process_tracker,
                            stdout_path=stdout_path,
                            stderr_path=stderr_path,
                            watch_dir=watch_dir,
                        )
                        SubprocessSafety._set_last_meta(meta)

                        if meta.end_reason == "exit":
                            success = meta.returncode == 0
                            stdout = SubprocessSafety._read_bounded_text(stdout_path)
                            stderr = SubprocessSafety._read_bounded_text(stderr_path)
                            if not success and (expected_codes is None or meta.returncode not in expected_codes):
                                logging.warning(f"[SAFETY] {operation} failed with code {meta.returncode}")
                            return success, stdout, stderr, meta.returncode

                        try:
                            stdout = SubprocessSafety._read_bounded_text(stdout_path)
                            stderr = SubprocessSafety._read_bounded_text(stderr_path)
                        except OSError:
                            stdout, stderr = "", "Process stopped"
                        else:
                            if meta.end_reason in ("stall", "cap") and "timeout" not in stderr.lower():
                                marker = (
                                    "Process killed after stall (no progress)"
                                    if meta.end_reason == "stall"
                                    else "Process killed after timeout"
                                )
                                stderr = f"{stderr}\n{marker}".strip()
                        return False, stdout, stderr, -1
                    finally:
                        if managed is not None:
                            with _ACTIVE_MANAGED_LOCK:
                                _ACTIVE_MANAGED.pop(id(managed.process), None)
                            managed.close()
                        if process_tracker:
                            process_tracker.active_process = None
                        try:
                            stdout_path.unlink(missing_ok=True)
                            stderr_path.unlink(missing_ok=True)
                        except OSError:
                            pass

            else:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    **popen_kwargs,
                )
                managed = _ManagedProcess(process, isolated=isolated)
                with _ACTIVE_MANAGED_LOCK:
                    _ACTIVE_MANAGED[id(process)] = managed
                if process_tracker:
                    process_tracker.active_process = process

                stdout_chunks: list[str] = []
                stderr_chunks: list[str] = []
                pipe_counter = [0]
                pipe_lock = threading.Lock()
                t_out: threading.Thread | None = None
                t_err: threading.Thread | None = None
                use_readers = callable(getattr(process, "poll", None))
                try:
                    if use_readers:
                        t_out = threading.Thread(
                            target=_drain_stream,
                            args=(process.stdout, stdout_chunks, pipe_counter, pipe_lock),
                            daemon=True,
                        )
                        t_err = threading.Thread(
                            target=_drain_stream,
                            args=(process.stderr, stderr_chunks, pipe_counter, pipe_lock),
                            daemon=True,
                        )
                        t_out.start()
                        t_err.start()
                        meta = SubprocessSafety._wait_with_progress(
                            process,
                            managed,
                            cap_seconds=cap_seconds,
                            stall_seconds=stall_seconds,
                            operation=operation,
                            process_tracker=process_tracker,
                            watch_dir=watch_dir,
                            pipe_counter=pipe_counter,
                            pipe_lock=pipe_lock,
                        )
                        t_out.join(timeout=2)
                        t_err.join(timeout=2)
                        stdout = "".join(stdout_chunks)
                        stderr = "".join(stderr_chunks)
                    else:
                        try:
                            stdout, stderr = process.communicate(timeout=cap_seconds)
                            meta = SubprocessMeta("exit", 0.0, 0.0, int(process.returncode))
                        except subprocess.TimeoutExpired:
                            managed.terminate_group(force=True)
                            try:
                                stdout, stderr = process.communicate(timeout=5)
                            except subprocess.TimeoutExpired, OSError:
                                stdout, stderr = "", "Process killed after timeout"
                            meta = SubprocessMeta("cap", cap_seconds, cap_seconds, -1)

                    SubprocessSafety._set_last_meta(meta)
                    if meta.end_reason == "exit":
                        success = meta.returncode == 0
                        if not success and (expected_codes is None or meta.returncode not in expected_codes):
                            logging.warning(f"[SAFETY] {operation} failed with code {meta.returncode}")
                        return success, stdout, stderr, meta.returncode

                    if meta.end_reason in ("stall", "cap") and "timeout" not in stderr.lower():
                        marker = (
                            "Process killed after stall (no progress)"
                            if meta.end_reason == "stall"
                            else "Process killed after timeout"
                        )
                        stderr = f"{stderr}\n{marker}".strip()
                    return False, stdout, stderr, -1
                finally:
                    with _ACTIVE_MANAGED_LOCK:
                        _ACTIVE_MANAGED.pop(id(process), None)
                    managed.close()
                    if process_tracker:
                        process_tracker.active_process = None

        except Exception as e:
            logging.error(f"[SAFETY] {operation} exception: {e}")
            SubprocessSafety._set_last_meta(SubprocessMeta("error", 0.0, 0.0, -1))
            return False, "", str(e), -1

    @staticmethod
    def run_with_line_handler(
        cmd: list[str],
        timeout: int | float,
        line_handler: Callable[[str], bool],
        cwd: Path | None = None,
        operation: str = "Subprocess",
        expected_codes: list[int] | None = None,
        process_tracker: ProcessTracker | None = None,
        stall_seconds: float | None = None,
    ) -> tuple[bool, str, int]:
        """
        Run subprocess and stream the full stdout line-by-line through ``line_handler``.
        """
        SubprocessSafety.clear_last_meta()
        isolated = subprocess.Popen is _REAL_POPEN
        popen_kwargs: dict[str, Any] = _popen_group_kwargs() if isolated else {}
        cap_seconds = float(timeout)
        if stall_seconds is not None and cap_seconds >= 10:
            cap_seconds = max(cap_seconds, 86400.0)

        try:
            logging.debug(f"[SAFETY] Starting streaming {operation} with cap={cap_seconds}s")

            with (
                tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8") as stdout_file,
                tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8") as stderr_file,
            ):
                stdout_path = Path(stdout_file.name)
                stderr_path = Path(stderr_file.name)
                managed: _ManagedProcess | None = None
                try:
                    process = subprocess.Popen(
                        cmd,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        cwd=cwd,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        **popen_kwargs,
                    )
                    managed = _ManagedProcess(process, isolated=isolated)
                    with _ACTIVE_MANAGED_LOCK:
                        _ACTIVE_MANAGED[id(process)] = managed
                    if process_tracker:
                        process_tracker.active_process = process

                    meta = SubprocessSafety._wait_with_progress(
                        process,
                        managed,
                        cap_seconds=cap_seconds,
                        stall_seconds=stall_seconds,
                        operation=operation,
                        process_tracker=process_tracker,
                        stdout_path=stdout_path,
                        stderr_path=stderr_path,
                    )
                    SubprocessSafety._set_last_meta(meta)

                    if meta.end_reason != "exit":
                        try:
                            stderr_sample = SubprocessSafety._read_bounded_text(stderr_path)
                        except OSError:
                            stderr_sample = ""
                        if meta.end_reason in ("stall", "cap") and "timeout" not in stderr_sample.lower():
                            stderr_sample = f"{stderr_sample}\nProcess killed after timeout".strip()
                        return False, stderr_sample, -1

                    returncode = meta.returncode
                    success = returncode == 0
                    if not success and (expected_codes is None or returncode not in expected_codes):
                        logging.warning(f"[SAFETY] {operation} failed with code {returncode}")

                    # Stream the full stdout file (no truncation) through the handler.
                    try:
                        with stdout_path.open("r", encoding="utf-8", errors="replace") as stdout_stream:
                            for raw_line in stdout_stream:
                                if line_handler(raw_line.rstrip("\n")) is False:
                                    break
                    except OSError as read_err:
                        logging.warning(f"[SAFETY] {operation} could not read stdout: {read_err}")
                        return False, "", -1

                    try:
                        stderr_sample = SubprocessSafety._read_bounded_text(stderr_path)
                    except OSError:
                        stderr_sample = ""
                    return success, stderr_sample, returncode

                finally:
                    if managed is not None:
                        with _ACTIVE_MANAGED_LOCK:
                            _ACTIVE_MANAGED.pop(id(managed.process), None)
                        managed.close()
                    if process_tracker:
                        process_tracker.active_process = None
                    try:
                        stdout_path.unlink(missing_ok=True)
                        stderr_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        except Exception as e:
            logging.error(f"[SAFETY] {operation} exception: {e}")
            SubprocessSafety._set_last_meta(SubprocessMeta("error", 0.0, 0.0, -1))
            return False, str(e), -1


class LoopSafety:
    """Prevent infinite loops with iteration tracking."""

    def __init__(self, max_iterations: int, loop_name: str = "Loop") -> None:
        """
        Initialize loop safety tracker.

        Args:
            max_iterations: Maximum allowed iterations
            loop_name: Name for logging
        """
        self.max_iterations = max_iterations
        self.loop_name = loop_name
        self.iteration_count = 0
        self.start_time = time.time()

    def tick(self) -> bool:
        """
        Increment iteration counter and check limit.

        Returns:
            True if should continue, False if limit exceeded
        """
        self.iteration_count += 1

        if self.iteration_count > self.max_iterations:
            elapsed = time.time() - self.start_time
            logging.error(
                f"[SAFETY] {self.loop_name} exceeded {self.max_iterations} iterations in {elapsed:.1f}s - BREAKING"
            )
            return False

        if self.iteration_count % 10 == 0:
            elapsed = time.time() - self.start_time
            logging.debug(f"[SAFETY] {self.loop_name} iteration {self.iteration_count} ({elapsed:.1f}s elapsed)")

        return True

    def reset(self) -> None:
        """Reset iteration counter."""
        self.iteration_count = 0
        self.start_time = time.time()


class RecursionSafety:
    """Prevent stack overflow from deep recursion."""

    def __init__(self, max_depth: int, operation: str = "Recursion") -> None:
        """
        Initialize recursion depth tracker.

        Args:
            max_depth: Maximum recursion depth
            operation: Operation name for logging
        """
        self.max_depth = max_depth
        self.operation = operation
        self.current_depth = 0

    def enter(self) -> bool:
        """
        Enter recursion level.

        Returns:
            True if safe to continue, False if depth exceeded
        """
        self.current_depth += 1

        if self.current_depth > self.max_depth:
            logging.error(f"[SAFETY] {self.operation} exceeded max depth {self.max_depth}")
            return False

        return True

    def exit(self) -> None:
        """Exit recursion level."""
        self.current_depth = max(0, self.current_depth - 1)


class OperationTimer:
    """Track total operation time with hard limit."""

    def __init__(self, max_time: int, operation: str = "Operation") -> None:
        """
        Initialize operation timer.

        Args:
            max_time: Maximum time in seconds
            operation: Operation name
        """
        self.max_time = max_time
        self.operation = operation
        self.start_time = time.time()

    def check(self) -> bool:
        """
        Check if operation has exceeded time limit.

        Returns:
            True if time remaining, False if exceeded
        """
        elapsed = time.time() - self.start_time

        if elapsed > self.max_time:
            logging.error(
                f"[SAFETY] {self.operation} exceeded total time limit ({elapsed:.1f}s / {self.max_time}s) - STOPPING"
            )
            return False

        return True

    def elapsed(self) -> float:
        """Get elapsed time in seconds."""
        return time.time() - self.start_time


class StuckDetector:
    """Detect when process appears stuck with no progress."""

    def __init__(self, timeout: int, check_interval: int = 10) -> None:
        """
        Initialize stuck detector.

        Args:
            timeout: Seconds without progress before declaring stuck
            check_interval: How often to check (seconds)
        """
        self.timeout = timeout
        self.check_interval = check_interval
        self.last_progress = time.time()
        self.last_check = time.time()

    def mark_progress(self) -> None:
        """Mark that progress has been made."""
        self.last_progress = time.time()

    def check(self) -> bool:
        """
        Check if process appears stuck.

        Returns:
            True if healthy, False if stuck
        """
        now = time.time()

        # Only check periodically
        if now - self.last_check < self.check_interval:
            return True

        self.last_check = now

        time_since_progress = now - self.last_progress

        if time_since_progress > self.timeout:
            logging.error(
                f"[SAFETY] Process appears STUCK - no progress for "
                f"{time_since_progress:.1f}s (timeout: {self.timeout}s)"
            )
            return False

        return True


# Global instance for total runtime tracking
GLOBAL_RUNTIME_LIMIT = OperationTimer(SafetyLimits.MAX_TOTAL_PROCESSING_TIME, "Total Unpackr Runtime")
