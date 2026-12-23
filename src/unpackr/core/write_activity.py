"""Point-in-time checks for a file that is still being written.

A media probe or archive listing only describes the bytes it could read. It
does not prove the writer has finished. These helpers compare size and
modification time across the check and probe the operating system for an open
handle or writer process — even when the file's modification time is old (for
example, a paused or stalled writer that still keeps the file open).

This is not a universal writer detector. When the operating system cannot
inspect every process (for example, permission-limited POSIX scans or a scan
that exceeds ``WRITER_SCAN_SECONDS``), the probe reports ``unknown`` rather
than claiming no writer exists. Callers recheck at the mutation boundary,
immediately before moving or removing a file.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from unpackr.utils.platform_support import is_linux, is_windows

# Files untouched for longer than this skip the extra observation window sleep.
# The writer probe still runs regardless of mtime age so paused writers are caught.
RECENT_SECONDS = 2.0
# Extra watch used for recently modified files when the probe itself returns faster than this.
WINDOW_SECONDS = 0.15
# Upper time budget for a POSIX open-file process scan.
WRITER_SCAN_SECONDS = 0.35

type WriterStatus = Literal["active", "no_writer", "unknown"]


@dataclass(frozen=True)
class WriterProbe:
    """Three-state result of probing whether another process holds a file open."""

    status: WriterStatus
    reason: str
    elapsed_seconds: float = 0.0
    inspected_processes: int = 0
    denied_processes: int = 0


@dataclass(frozen=True)
class FileStamp:
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class Activity:
    """``settled`` may be moved or removed. ``active`` and ``inconclusive`` stay put."""

    state: str
    reason: str
    stamp: FileStamp | None
    writer_status: WriterStatus = "unknown"

    @property
    def held(self) -> bool:
        return self.state != "settled"


def file_stamp(path: Path) -> FileStamp | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))
    return FileStamp(stat.st_size, int(mtime_ns))


def _writer_status_from_result(result: WriterProbe | bool | None) -> WriterStatus:
    if isinstance(result, WriterProbe):
        return result.status
    if result is True:
        return "active"
    if result is False:
        return "no_writer"
    return "unknown"


def _win_long_path(path: Path) -> str:
    raw = str(path)
    if len(raw) < 240 or raw.startswith("\\\\?\\"):
        return raw
    abs_raw = str(path.absolute())
    if abs_raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_raw[2:]
    return "\\\\?\\" + abs_raw


def _probe_windows(path: Path, *, monotonic: Callable[[], float] = time.monotonic) -> WriterProbe:
    """Probe a single path on Windows via CreateFileW with dwShareMode=FILE_SHARE_READ.

    Using ``dwShareMode=0x1`` (FILE_SHARE_READ) avoids false holds when read-only
    scanners/indexers (Defender, Explorer) read the file while still conflicting
    with active writers or exclusive handles.

    ``WinDLL`` and ``get_last_error`` exist only in the Windows stubs. Looking
    them up by name keeps Linux/macOS type-checking from failing on this function.
    """
    import ctypes

    started = monotonic()
    windll_ctor = cast(Callable[..., Any] | None, getattr(ctypes, "WinDLL", None))
    last_error = cast(Callable[[], int] | None, getattr(ctypes, "get_last_error", None))
    types = cast(Any, getattr(ctypes, "wintypes", None))
    if windll_ctor is None or last_error is None or types is None:
        return WriterProbe("unknown", "probe_unavailable", max(0.0, monotonic() - started))

    try:
        kernel = windll_ctor("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [
            types.LPCWSTR,
            types.DWORD,
            types.DWORD,
            types.LPVOID,
            types.DWORD,
            types.DWORD,
            types.HANDLE,
        ]
        create.restype = types.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [types.HANDLE]
        close.restype = types.BOOL
        # GENERIC_READ (0x80000000), dwShareMode=1 (FILE_SHARE_READ), OPEN_EXISTING (3), FILE_ATTRIBUTE_NORMAL (0x80)
        handle = create(_win_long_path(path), 0x80000000, 0x1, None, 3, 0x80, None)
    except OSError:
        return WriterProbe("unknown", "os_error", max(0.0, monotonic() - started))

    elapsed = max(0.0, monotonic() - started)
    invalid = types.HANDLE(-1).value
    if handle is None or (invalid is not None and int(handle) == int(invalid)):
        error_code = int(last_error())
        # 32 is ERROR_SHARING_VIOLATION: another handle already holds the file.
        if error_code == 32:
            return WriterProbe("active", "sharing_violation", elapsed)
        # 5 is ERROR_ACCESS_DENIED: permissions prevented an exclusive open check.
        if error_code == 5:
            return WriterProbe("unknown", "permission_limited", elapsed)
        return WriterProbe("unknown", "os_error", elapsed)

    close(handle)
    return WriterProbe("no_writer", "no_open_handle", elapsed)


def _proc_fd_is_writable(proc_path: str, fd_name: str) -> bool:
    """Return True when /proc/<pid>/fdinfo/<fd> indicates write access, or when unreadable (fail closed)."""
    fdinfo_path = os.path.join(proc_path, "fdinfo", fd_name)
    try:
        with open(fdinfo_path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("flags:"):
                    raw_flags = line.partition(":")[2].strip()
                    try:
                        flags = int(raw_flags, 8)
                    except ValueError:
                        return True
                    # POSIX access mode bits: O_RDONLY=0, O_WRONLY=1, O_RDWR=2.
                    return (flags & 3) != 0
    except OSError:
        return True
    return True


def _probe_linux_proc(
    paths: Sequence[Path],
    *,
    budget: float = WRITER_SCAN_SECONDS,
    proc_root: Path = Path("/proc"),
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[Path, WriterProbe]:
    """Single-pass native /proc open-fd scan across all target paths up to ``budget``."""
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}

    started = monotonic()
    deadline = started + budget

    exact_map: dict[str, list[Path]] = {}
    basename_inodes: dict[str, dict[tuple[int, int], list[Path]]] = {}
    for target in unique_paths:
        raw = str(target)
        exact_map.setdefault(raw, []).append(target)
        try:
            resolved = str(target.resolve())
        except OSError:
            resolved = raw
        if resolved != raw:
            exact_map.setdefault(resolved, []).append(target)
        try:
            st = os.stat(target)
        except OSError:
            st = None
        if st is not None and st.st_ino:
            basename_inodes.setdefault(target.name, {}).setdefault((st.st_dev, st.st_ino), []).append(target)

    found: dict[Path, WriterProbe] = {}
    remaining: set[Path] = set(unique_paths)
    inspected_processes = 0
    denied_processes = 0
    budget_exceeded = False

    try:
        with os.scandir(proc_root) as proc_entries:
            for proc_entry in proc_entries:
                if not proc_entry.name.isdigit():
                    continue
                if monotonic() >= deadline:
                    budget_exceeded = True
                    break
                fd_dir = os.path.join(proc_entry.path, "fd")
                try:
                    with os.scandir(fd_dir) as fd_entries:
                        inspected_processes += 1
                        for fd_entry in fd_entries:
                            if monotonic() >= deadline:
                                budget_exceeded = True
                                break
                            try:
                                link_target = os.readlink(fd_entry.path)
                            except OSError:
                                continue
                            clean_target = link_target[:-10] if link_target.endswith(" (deleted)") else link_target
                            matched = exact_map.get(clean_target)
                            if matched is None:
                                inode_map = basename_inodes.get(os.path.basename(clean_target))
                                if inode_map:
                                    try:
                                        fd_stat = os.stat(fd_entry.path)
                                    except OSError:
                                        fd_stat = None
                                    if fd_stat is not None:
                                        matched = inode_map.get((fd_stat.st_dev, fd_stat.st_ino))
                            if not matched:
                                continue
                            active_candidates = [p for p in matched if p in remaining]
                            if not active_candidates:
                                continue
                            if _proc_fd_is_writable(proc_entry.path, fd_entry.name):
                                elapsed = max(0.0, monotonic() - started)
                                for target in active_candidates:
                                    found[target] = WriterProbe(
                                        "active",
                                        "open_file_handle",
                                        elapsed,
                                        inspected_processes,
                                        denied_processes,
                                    )
                                    remaining.discard(target)
                                if not remaining:
                                    break
                except PermissionError:
                    denied_processes += 1
                    continue
                except OSError:
                    continue
                if budget_exceeded or not remaining:
                    break
    except PermissionError:
        elapsed = max(0.0, monotonic() - started)
        return {p: WriterProbe("unknown", "permission_limited", elapsed, 0, 1) for p in unique_paths}
    except OSError:
        elapsed = max(0.0, monotonic() - started)
        return {p: WriterProbe("unknown", "probe_unavailable", elapsed, 0, 0) for p in unique_paths}

    if remaining:
        elapsed = max(0.0, monotonic() - started)
        if budget_exceeded:
            status: WriterStatus = "unknown"
            reason = "budget_exceeded"
        elif inspected_processes == 0 or denied_processes > 0:
            status = "unknown"
            reason = "permission_limited"
        else:
            status = "no_writer"
            reason = "no_open_handle"
        for target in remaining:
            found[target] = WriterProbe(status, reason, elapsed, inspected_processes, denied_processes)

    return {p: found[p] for p in unique_paths}


def _probe_psutil(
    paths: Sequence[Path],
    *,
    budget: float = WRITER_SCAN_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[Path, WriterProbe]:
    """Single-pass batched psutil open-files scan across all target paths up to ``budget``."""
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}

    started = monotonic()
    deadline = started + budget

    try:
        import psutil
    except ImportError:
        elapsed = max(0.0, monotonic() - started)
        return {p: WriterProbe("unknown", "probe_unavailable", elapsed) for p in unique_paths}

    target_map: dict[str, list[Path]] = {}
    target_basenames: set[str] = set()
    for target in unique_paths:
        raw = str(target)
        target_basenames.add(target.name)
        target_map.setdefault(raw, []).append(target)
        try:
            resolved = str(target.resolve())
        except OSError:
            resolved = raw
        if resolved != raw:
            target_map.setdefault(resolved, []).append(target)
            target_basenames.add(os.path.basename(resolved))
        try:
            real = os.path.realpath(raw)
        except OSError:
            real = resolved
        if real not in (raw, resolved):
            target_map.setdefault(real, []).append(target)
            target_basenames.add(os.path.basename(real))

    try:
        processes = psutil.process_iter(["pid"])
    except psutil.Error, OSError:
        elapsed = max(0.0, monotonic() - started)
        return {p: WriterProbe("unknown", "probe_unavailable", elapsed) for p in unique_paths}

    found: dict[Path, WriterProbe] = {}
    remaining: set[Path] = set(unique_paths)
    inspected_processes = 0
    denied_processes = 0
    budget_exceeded = False

    for proc in processes:
        if monotonic() >= deadline:
            budget_exceeded = True
            break
        try:
            opened = proc.open_files()
        except psutil.AccessDenied:
            denied_processes += 1
            continue
        except psutil.NoSuchProcess, psutil.ZombieProcess, OSError:
            continue
        inspected_processes += 1
        for item in opened:
            name = str(getattr(item, "path", "") or "")
            if not name:
                continue
            matched = target_map.get(name)
            if matched is None and os.path.basename(name) in target_basenames:
                try:
                    matched = target_map.get(os.path.realpath(name))
                except OSError:
                    matched = None
            if not matched:
                continue
            active_candidates = [p for p in matched if p in remaining]
            if not active_candidates:
                continue
            mode = getattr(item, "mode", None)
            if isinstance(mode, str) and mode and mode.lower() == "r":
                continue
            elapsed = max(0.0, monotonic() - started)
            for target in active_candidates:
                found[target] = WriterProbe(
                    "active",
                    "open_file_handle",
                    elapsed,
                    inspected_processes,
                    denied_processes,
                )
                remaining.discard(target)
            if not remaining:
                break
        if not remaining:
            break

    if remaining:
        elapsed = max(0.0, monotonic() - started)
        if budget_exceeded:
            status: WriterStatus = "unknown"
            reason = "budget_exceeded"
        elif inspected_processes == 0 or denied_processes > 0:
            status = "unknown"
            reason = "permission_limited"
        else:
            status = "no_writer"
            reason = "no_open_handle"
        for target in remaining:
            found[target] = WriterProbe(status, reason, elapsed, inspected_processes, denied_processes)

    return {p: found[p] for p in unique_paths}


def probe_writers(paths: Sequence[Path], *, budget: float = WRITER_SCAN_SECONDS) -> dict[Path, WriterProbe]:
    """Probe multiple paths for open handles/writers using one batched OS scan where applicable."""
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}
    if is_windows():
        started = time.monotonic()
        deadline = started + budget
        results: dict[Path, WriterProbe] = {}
        for idx, path in enumerate(unique_paths):
            if (idx > 0 or budget <= 0.0) and time.monotonic() >= deadline:
                results[path] = WriterProbe("unknown", "budget_exceeded", max(0.0, time.monotonic() - started))
                continue
            results[path] = _probe_windows(path)
        return results
    if is_linux():
        return _probe_linux_proc(unique_paths, budget=budget)
    return _probe_psutil(unique_paths, budget=budget)


def probe_writer(path: Path, *, budget: float = WRITER_SCAN_SECONDS) -> WriterProbe:
    """Probe a single path for an active writer/open handle."""
    if is_windows():
        if budget <= 0.0:
            return WriterProbe("unknown", "budget_exceeded", 0.0)
        return _probe_windows(path)
    return probe_writers((path,), budget=budget)[path]


def writer_visible(path: Path) -> bool | None:
    """True when a process has the file open, False when none do, None when inconclusive.

    Thin compatibility wrapper around :func:`probe_writer`.
    """
    probe = probe_writer(path)
    if probe.status == "active":
        return True
    if probe.status == "no_writer":
        return False
    return None


def _check_single_writer(
    path: Path,
    *,
    writers: Callable[[Path], WriterProbe | bool | None] | None,
    writer_probe: Callable[[Path], WriterProbe] | None,
    budget: float,
) -> WriterStatus:
    if writer_probe is not None:
        return writer_probe(path).status
    if writers is not None:
        return _writer_status_from_result(writers(path))
    return probe_writer(path, budget=budget).status


def observe[T](
    path: Path,
    *,
    probe: Callable[[], T] | None = None,
    writers: Callable[[Path], WriterProbe | bool | None] | None = None,
    writer_probe: Callable[[Path], WriterProbe] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    window: float = WINDOW_SECONDS,
    recent: float = RECENT_SECONDS,
    budget: float = WRITER_SCAN_SECONDS,
) -> tuple[Activity, T | None]:
    """Watch ``path`` across ``probe`` and report whether it is still changing or held open.

    The writer check runs unconditionally regardless of mtime age so a paused
    writer holding an open handle is never treated as settled. Stale mtime
    (``age > recent``) skips only the extra ``window`` sleep.
    """
    first = file_stamp(path)
    if first is None:
        return Activity("inconclusive", "unreadable", None, "unknown"), None

    writer_status = _check_single_writer(path, writers=writers, writer_probe=writer_probe, budget=budget)
    if writer_status == "active":
        return Activity("active", "writer", file_stamp(path) or first, "active"), None

    age = clock() - (first.mtime_ns / 1_000_000_000)
    recently_modified = age <= recent

    started = monotonic()
    result = probe() if probe is not None else None
    elapsed = monotonic() - started
    if recently_modified and elapsed < window:
        sleep(window - elapsed)

    later = file_stamp(path)
    if later is None:
        return Activity("inconclusive", "unreadable", None, writer_status), result
    if later != first:
        return Activity("active", "growing", later, writer_status), result
    reason = "unknown" if writer_status == "unknown" else ("window" if recently_modified else "mtime")
    return Activity("settled", reason, first, writer_status), result


def observe_many(
    paths: Sequence[Path],
    *,
    writers: Callable[[Sequence[Path]], dict[Path, WriterProbe]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    window: float = WINDOW_SECONDS,
    recent: float = RECENT_SECONDS,
    budget: float = WRITER_SCAN_SECONDS,
) -> dict[Path, Activity]:
    """Observe multiple paths with one batched writer scan and at most one window sleep."""
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}

    results: dict[Path, Activity] = {}
    readable_stamps: dict[Path, FileStamp] = {}
    for path in unique_paths:
        stamp = file_stamp(path)
        if stamp is None:
            results[path] = Activity("inconclusive", "unreadable", None, "unknown")
        else:
            readable_stamps[path] = stamp

    if not readable_stamps:
        return results

    readable_paths = list(readable_stamps)
    started = monotonic()
    probes = writers(readable_paths) if writers is not None else probe_writers(readable_paths, budget=budget)

    pending: list[Path] = []
    writer_statuses: dict[Path, WriterStatus] = {}
    for path in readable_paths:
        probe_result = probes.get(path)
        status: WriterStatus = probe_result.status if probe_result is not None else "unknown"
        writer_statuses[path] = status
        if status == "active":
            results[path] = Activity("active", "writer", file_stamp(path) or readable_stamps[path], "active")
        else:
            pending.append(path)

    if not pending:
        return results

    now = clock()
    recent_map: dict[Path, bool] = {
        path: (now - (readable_stamps[path].mtime_ns / 1_000_000_000)) <= recent for path in pending
    }
    if any(recent_map.values()):
        elapsed = monotonic() - started
        if elapsed < window:
            sleep(window - elapsed)

    for path in pending:
        first = readable_stamps[path]
        status = writer_statuses[path]
        later = file_stamp(path)
        if later is None:
            results[path] = Activity("inconclusive", "unreadable", None, status)
        elif later != first:
            results[path] = Activity("active", "growing", later, status)
        else:
            reason = "unknown" if status == "unknown" else ("window" if recent_map[path] else "mtime")
            results[path] = Activity("settled", reason, first, status)

    return results


def recheck(
    path: Path,
    earlier: FileStamp | None,
    *,
    writers: Callable[[Path], WriterProbe | bool | None] | None = None,
    writer_probe: Callable[[Path], WriterProbe] | None = None,
    clock: Callable[[], float] = time.time,
    recent: float = RECENT_SECONDS,
    budget: float = WRITER_SCAN_SECONDS,
) -> Activity:
    """Recheck ``path`` at the mutation boundary immediately before a move or removal.

    Always runs the writer probe regardless of mtime age so a paused writer
    holding an open handle is never treated as settled.
    """
    del clock, recent
    if earlier is None:
        return Activity("inconclusive", "unreadable", None, "unknown")
    current = file_stamp(path)
    if current is None:
        return Activity("inconclusive", "unreadable", None, "unknown")
    if current != earlier:
        return Activity("active", "growing", current, "unknown")
    writer_status = _check_single_writer(path, writers=writers, writer_probe=writer_probe, budget=budget)
    if writer_status == "active":
        return Activity("active", "writer", current, "active")
    if writer_status == "no_writer":
        return Activity("settled", "no_writer", current, "no_writer")
    return Activity("settled", "unknown", current, "unknown")


def recheck_many(
    stamps: Mapping[Path, FileStamp | None],
    *,
    writers: Callable[[Sequence[Path]], dict[Path, WriterProbe]] | None = None,
    budget: float = WRITER_SCAN_SECONDS,
) -> dict[Path, Activity]:
    """Batched mutation-boundary recheck across multiple paths with one writer scan."""
    if not stamps:
        return {}

    results: dict[Path, Activity] = {}
    unchanged: dict[Path, FileStamp] = {}
    for path, earlier in stamps.items():
        if earlier is None:
            results[path] = Activity("inconclusive", "unreadable", None, "unknown")
            continue
        current = file_stamp(path)
        if current is None:
            results[path] = Activity("inconclusive", "unreadable", None, "unknown")
            continue
        if current != earlier:
            results[path] = Activity("active", "growing", current, "unknown")
            continue
        unchanged[path] = current

    if not unchanged:
        return results

    to_probe = list(unchanged)
    probes = writers(to_probe) if writers is not None else probe_writers(to_probe, budget=budget)
    for path, current in unchanged.items():
        probe_result = probes.get(path)
        status: WriterStatus = probe_result.status if probe_result is not None else "unknown"
        if status == "active":
            results[path] = Activity("active", "writer", current, "active")
        elif status == "no_writer":
            results[path] = Activity("settled", "no_writer", current, "no_writer")
        else:
            results[path] = Activity("settled", "unknown", current, "unknown")

    return results


def drifted(
    path: Path,
    earlier: FileStamp | None,
    *,
    writers: Callable[[Path], WriterProbe | bool | None] | None = None,
    writer_probe: Callable[[Path], WriterProbe] | None = None,
    clock: Callable[[], float] = time.time,
    recent: float = RECENT_SECONDS,
    budget: float = WRITER_SCAN_SECONDS,
) -> bool:
    """Recheck at the mutation boundary. True means the file must not be moved or removed."""
    return recheck(
        path,
        earlier,
        writers=writers,
        writer_probe=writer_probe,
        clock=clock,
        recent=recent,
        budget=budget,
    ).held
