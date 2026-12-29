#!/usr/bin/env python3
"""
Unpackr micro-benchmark harness.

Produces a JSON report with hardware profile + disk/CPU measurements so
performance work can attach before/after evidence per platform.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stdout, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Allow running from a source checkout without install.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from unpackr.core.adaptive_policy import EnvironmentProfiler  # noqa: E402
from unpackr.utils.filesystem_policy import probe_filesystem  # noqa: E402
from unpackr.utils.platform_support import platform_label, safe_which  # noqa: E402

SCHEMA_VERSION = 1
CONCURRENCY_TOOL_WAIT_THRESHOLD_PCT = 70.0
CONCURRENCY_MAX_SPACE_AMP_INCREASE_PCT = 15.0
CONCURRENCY_MIN_THROUGHPUT_IMPROVEMENT_PCT = 5.0

# Metric keys used for before/after deltas (higher is better unless noted).
_COMPARE_METRICS = (
    "sequential_read_mbps",
    "random_read_mbps",
    "cpu_score",
    "default_extraction_speed_mbps",
    "default_video_decode_fps",
)

_E2E_COMPARE_METRICS = (
    "cleanup_elapsed_seconds",
    "verified_files_per_second",
    "effective_output_mib_per_sec",
    "tool_wait_seconds",
    "storage_and_orchestration_seconds",
    "peak_total_allocated_bytes",
    "tool_wait_share_pct",
    "journal_and_fsync_seconds",
    "write_activity_probe_seconds",
    "peak_space_amplification_ratio",
    "user_time_to_settled_receipt_seconds",
)

_ATTRIBUTION_BUCKETS = (
    "tool_7z_extract",
    "tool_7z_inspect",
    "tool_ffmpeg_validate",
    "tool_ffmpeg_probe",
    "tool_par2_repair",
    "tool_other",
    "journal_and_fsync",
    "write_activity_probe",
    "destination_publish_io",
    "quarantine_cleanup_io",
    "python_orchestration_and_fs_meta",
)

_TOOL_ATTRIBUTION_BUCKETS = (
    "tool_7z_extract",
    "tool_7z_inspect",
    "tool_ffmpeg_validate",
    "tool_ffmpeg_probe",
    "tool_par2_repair",
    "tool_other",
)

_STORAGE_CLASS_CHOICES = ("auto", "local-ssd", "local-hdd", "network-nas", "ramdisk")
_CACHE_STATE_CHOICES = ("unspecified", "cold", "warm")


def _hardware_profile() -> dict[str, Any]:
    return {
        "platform": platform_label(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "cpu_count": __import__("os").cpu_count(),
    }


def run_benchmark(work_dir: Path | None = None) -> dict[str, Any]:
    """Run micro-benchmarks and return a serializable report."""
    started = time.perf_counter()
    base = work_dir or Path.cwd()
    cache = base / ".unpackr-benchmark-cache.json"
    profiler = EnvironmentProfiler(cache_file=cache)
    try:
        # Force a fresh profile rather than reusing a potentially stale cache.
        if cache.exists():
            cache.unlink()
        profile = profiler.get_profile(force_refresh=True, work_dir=work_dir)
    finally:
        if cache.exists():
            cache.unlink(missing_ok=True)
    fs_probe = probe_filesystem(work_dir)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "duration_seconds": round(time.perf_counter() - started, 3),
        "hardware": _hardware_profile(),
        "filesystem": fs_probe.to_dict(),
        "metrics": {
            "disk_type": profile.disk_type.name if profile.disk_type else "UNKNOWN",
            "sequential_read_mbps": round(profile.sequential_read_mbps, 3),
            "random_read_mbps": round(profile.random_read_mbps, 3),
            "cpu_score": round(profile.cpu_score, 3),
            "default_extraction_speed_mbps": round(profile.extraction_speed_mbps, 3),
            "default_video_decode_fps": round(profile.video_decode_fps, 3),
        },
        "notes": [
            "These are micro-benchmarks for relative comparison, not guaranteed throughput.",
            "Attach this JSON as before/after evidence when proposing performance changes.",
            "Do not enable concurrency work without regression evidence against this baseline.",
            "Use --compare before.json after.json to emit a delta report.",
        ],
    }
    return report


def run_multi_archive_benchmark(work_dir: Path | None = None, *, archive_count: int = 8) -> dict[str, Any]:
    """Measure sequential multi-archive extraction throughput on a synthetic fixture."""
    started = time.perf_counter()
    root = Path(tempfile.mkdtemp(prefix="unpackr-bench-multi-", dir=work_dir))
    payload = b"unpackr-benchmark-block-" * 4096  # ~96 KiB per file
    archives_dir = root / "src"
    extract_root = root / "out"
    archives_dir.mkdir(parents=True, exist_ok=True)
    extract_root.mkdir(parents=True, exist_ok=True)
    sevenz = safe_which("7z") or safe_which("7zz") or safe_which("7za")
    archives: list[Path] = []
    total_uncompressed_bytes = 0
    try:
        for idx in range(archive_count):
            arc = archives_dir / f"set_{idx:02d}.zip"
            with zipfile.ZipFile(arc, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr(f"clip_{idx:02d}.bin", payload)
                total_uncompressed_bytes += len(payload)
            archives.append(arc)

        extract_start = time.perf_counter()
        backend = "7z" if sevenz else "zipfile"
        for idx, arc in enumerate(archives):
            out_dir = extract_root / f"item_{idx:02d}"
            out_dir.mkdir(parents=True, exist_ok=True)
            if sevenz:
                proc = subprocess.run(
                    [sevenz, "x", f"-o{out_dir}", "-aoa", "-p-", "-y", "--", str(arc)],
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
                if proc.returncode != 0:
                    backend = "zipfile"
                    with zipfile.ZipFile(arc) as zf:
                        zf.extractall(out_dir)
            else:
                with zipfile.ZipFile(arc) as zf:
                    zf.extractall(out_dir)
        extract_elapsed = max(1e-6, time.perf_counter() - extract_start)
        fs_probe = probe_filesystem(work_dir)
        total_mib = total_uncompressed_bytes / (1024 * 1024)
        return {
            "schema_version": SCHEMA_VERSION,
            "workload": "multi-archive",
            "generated_at": datetime.now(UTC).isoformat(),
            "duration_seconds": round(time.perf_counter() - started, 3),
            "hardware": _hardware_profile(),
            "filesystem": fs_probe.to_dict(),
            "metrics": {
                "backend": backend,
                "archive_count": archive_count,
                "extract_elapsed_seconds": round(extract_elapsed, 4),
                "archives_per_second": round(archive_count / extract_elapsed, 3),
                "throughput_mib_per_sec": round(total_mib / extract_elapsed, 3),
                "total_mib": round(total_mib, 3),
            },
            "notes": [
                "Synthetic sequential multi-archive fixture for concurrency evaluation baselines.",
            ],
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _dir_bytes(path: Path) -> int:
    """Return total regular-file bytes under ``path`` without following symlinks."""
    if not path.exists():
        return 0
    total = 0
    stack: list[str] = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _scan_src_tree_bytes(source_root: Path, quarantine_dir_name: str) -> tuple[int, int, int]:
    """Single-pass regular-file byte totals for ``(source_total, staging, quarantine)``."""
    if not source_root.exists():
        return 0, 0, 0
    total = 0
    staging = 0
    quarantine = 0
    # Stack items: (path_str, in_staging, in_quarantine)
    stack: list[tuple[str, bool, bool]] = [(os.fspath(source_root), False, False)]
    while stack:
        current, in_staging, in_quarantine = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            name = entry.name
                            child_staging = in_staging or name.startswith((".unpackr-x-", ".unpackr-stage-"))
                            child_quarantine = in_quarantine or name == quarantine_dir_name
                            stack.append((entry.path, child_staging, child_quarantine))
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            total += size
                            if in_staging:
                                staging += size
                            if in_quarantine:
                                quarantine += size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, staging, quarantine


def _staging_bytes(source_root: Path) -> int:
    """Return total bytes currently inside any ``.unpackr-x-*`` staging directories under ``source_root``."""
    _total, staging, _quarantine = _scan_src_tree_bytes(source_root, ".unpackr-quarantine")
    return staging


def _tree_hashes(root: Path, *, ignore_internal: bool = True) -> dict[str, tuple[int, str]]:
    """Return ``{rel_posix: (size, sha256)}`` for every regular file under ``root``."""
    out: dict[str, tuple[int, str]] = {}
    if not root.exists():
        return out
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(root)
        if ignore_internal and any(part.startswith(".unpackr-") for part in rel.parts):
            continue
        digest = hashlib.sha256()
        with open(file_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        out[rel.as_posix()] = (file_path.stat().st_size, digest.hexdigest())
    return out


def _age_tree(root: Path, seconds: int = 3600) -> None:
    """Backdate mtimes under ``root`` so settled files do not trigger recent-mtime observation sleeps."""
    old = time.time() - seconds
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            with suppress(OSError):
                os.utime(Path(current) / name, (old, old))
    with suppress(OSError):
        os.utime(root, (old, old))


def _tool_kind(cmd: list[str]) -> str:
    if not cmd:
        return "other"
    exe = Path(cmd[0]).name.lower()
    if exe.startswith(("7z", "7zz", "7za")):
        return "7z"
    if exe.startswith("ffmpeg"):
        return "ffmpeg"
    if exe.startswith("ffprobe"):
        return "ffprobe"
    if exe.startswith("par2"):
        return "par2"
    return exe


def _tool_operation_bucket(cmd: list[str], operation: str = "") -> str:
    """Map a subprocess invocation to an exclusive attribution bucket."""
    kind = _tool_kind(cmd)
    op_lower = (operation or "").lower()
    sub = cmd[1].lower() if len(cmd) > 1 else ""
    if kind == "7z":
        if sub == "l" or "list" in op_lower or "inspect" in op_lower:
            return "tool_7z_inspect"
        return "tool_7z_extract"
    if kind == "ffmpeg":
        if "metadata" in op_lower or "duration" in op_lower or ("-i" in cmd and "-f" not in cmd):
            return "tool_ffmpeg_probe"
        return "tool_ffmpeg_validate"
    if kind == "par2":
        return "tool_par2_repair"
    return "tool_other"


class _ExclusiveAttributionTracker:
    """Thread-safe stack-based exclusive wall-time attribution across cleanup buckets.

    Guarantees non-overlapping self-time attribution where the sum of all exclusive
    buckets equals the measured cleanup wall clock window (100.0%).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._active = False
        self._wall_t0 = 0.0
        self._wall_elapsed = 0.0
        self._cpu_t0 = 0.0
        self._cpu_elapsed = 0.0
        self.seconds: dict[str, float] = dict.fromkeys(_ATTRIBUTION_BUCKETS, 0.0)
        self.calls: dict[str, int] = dict.fromkeys(_ATTRIBUTION_BUCKETS, 0)

    def start(self) -> None:
        now = time.perf_counter()
        self._wall_t0 = now
        self._cpu_t0 = time.process_time()
        self._active = True
        self._local.stack = ["python_orchestration_and_fs_meta"]
        self._local.last_ts = now
        with self._lock:
            self.calls["python_orchestration_and_fs_meta"] += 1

    def stop(self) -> None:
        now = time.perf_counter()
        stack: list[str] = getattr(self._local, "stack", [])
        last_ts: float = getattr(self._local, "last_ts", now)
        if stack:
            dt = max(0.0, now - last_ts)
            with self._lock:
                self.seconds[stack[-1]] = self.seconds.get(stack[-1], 0.0) + dt
            stack.clear()
        self._active = False
        self._wall_elapsed = max(1e-6, now - self._wall_t0)
        self._cpu_elapsed = max(0.0, time.process_time() - self._cpu_t0)

    @contextmanager
    def scope(self, bucket: str) -> Iterator[None]:
        if not self._active:
            yield
            return
        stack: list[str] | None = getattr(self._local, "stack", None)
        if not stack:
            yield
            return
        now = time.perf_counter()
        last_ts: float = getattr(self._local, "last_ts", now)
        dt = max(0.0, now - last_ts)
        with self._lock:
            self.seconds[stack[-1]] = self.seconds.get(stack[-1], 0.0) + dt
            self.calls[bucket] = self.calls.get(bucket, 0) + 1
        stack.append(bucket)
        self._local.last_ts = now
        try:
            yield
        finally:
            end = time.perf_counter()
            inner_last: float = getattr(self._local, "last_ts", end)
            inner_dt = max(0.0, end - inner_last)
            popped = stack.pop() if stack else bucket
            with self._lock:
                self.seconds[popped] = self.seconds.get(popped, 0.0) + inner_dt
            self._local.last_ts = end

    def build_summary(self, *, total_elapsed: float | None = None) -> dict[str, Any]:
        denom = max(1e-6, total_elapsed if total_elapsed is not None else self._wall_elapsed)
        exclusive_seconds = {k: round(self.seconds.get(k, 0.0), 4) for k in _ATTRIBUTION_BUCKETS}
        exclusive_share_pct = {k: round((self.seconds.get(k, 0.0) / denom) * 100.0, 2) for k in _ATTRIBUTION_BUCKETS}
        tool_sec = sum(self.seconds.get(k, 0.0) for k in _TOOL_ATTRIBUTION_BUCKETS)
        journal_sec = self.seconds.get("journal_and_fsync", 0.0)
        probe_sec = self.seconds.get("write_activity_probe", 0.0)
        reloc_sec = self.seconds.get("destination_publish_io", 0.0) + self.seconds.get("quarantine_cleanup_io", 0.0)
        orch_sec = self.seconds.get("python_orchestration_and_fs_meta", 0.0)

        tool_pct = round((tool_sec / denom) * 100.0, 2)
        grouped_share_pct = {
            "subprocess_tools_pct": tool_pct,
            "journal_and_fsync_pct": round((journal_sec / denom) * 100.0, 2),
            "write_activity_probe_pct": round((probe_sec / denom) * 100.0, 2),
            "file_relocation_io_pct": round((reloc_sec / denom) * 100.0, 2),
            "python_orchestration_and_fs_meta_pct": round((orch_sec / denom) * 100.0, 2),
        }
        if tool_pct >= CONCURRENCY_TOOL_WAIT_THRESHOLD_PCT:
            dominant = "subprocess_tool_bound"
        elif (100.0 - tool_pct) >= 50.0:
            dominant = "storage_and_durability_bound"
        else:
            dominant = "mixed_tool_and_storage"

        ranked = sorted(_ATTRIBUTION_BUCKETS, key=lambda b: self.seconds.get(b, 0.0), reverse=True)
        top_contributors = [
            {
                "bucket": bucket,
                "seconds": exclusive_seconds[bucket],
                "share_pct": exclusive_share_pct[bucket],
            }
            for bucket in ranked[:3]
            if self.seconds.get(bucket, 0.0) > 0.0
        ]

        return {
            "exclusive_seconds": exclusive_seconds,
            "exclusive_share_pct": exclusive_share_pct,
            "call_counts": {k: int(self.calls.get(k, 0)) for k in _ATTRIBUTION_BUCKETS},
            "grouped_share_pct": grouped_share_pct,
            "python_process_cpu_seconds": round(self._cpu_elapsed, 4),
            "python_cpu_utilization_pct": round((self._cpu_elapsed / denom) * 100.0, 2),
            "dominant_bottleneck": dominant,
            "top_contributors": top_contributors,
        }


def _infer_storage_class(work_dir: Path | None, requested: str = "auto") -> str:
    if requested != "auto":
        return requested
    base = work_dir or Path(tempfile.gettempdir())
    cache = base / f".unpackr-bench-storage-{os.getpid()}.json"
    profiler = EnvironmentProfiler(cache_file=cache)
    try:
        if cache.exists():
            cache.unlink()
        profile = profiler.get_profile(force_refresh=True, work_dir=work_dir)
    except Exception:
        return "unknown"
    finally:
        with suppress(OSError):
            cache.unlink(missing_ok=True)
    disk_name = profile.disk_type.name.upper() if profile.disk_type else "UNKNOWN"
    mapping = {
        "SSD": "local-ssd",
        "NVME": "local-ssd",
        "HDD": "local-hdd",
        "NETWORK": "network-nas",
        "NAS": "network-nas",
        "RAMDISK": "ramdisk",
    }
    return mapping.get(disk_name, "unknown")


def _folder_category(name: str) -> str:
    if name.startswith("Intact.Set."):
        return "intact_archive"
    if name == "Par2.Set":
        return "par2_repairable"
    if name == "Preserved.Assets":
        return "preserved_non_video"
    if name == "Incomplete.Writer":
        return "incomplete_writer"
    if name == "Controlled.ToolFailure":
        return "controlled_tool_failure"
    return "other"


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac)


def _distribution_summary(values: Sequence[float], *, digits: int = 4) -> dict[str, Any]:
    nums = [float(v) for v in values]
    if not nums:
        return {"count": 0, "min": None, "median": None, "mean": None, "p95": None, "max": None, "values": []}
    ordered = sorted(nums)
    return {
        "count": len(nums),
        "min": round(ordered[0], digits),
        "median": round(float(statistics.median(ordered)), digits),
        "mean": round(float(statistics.fmean(ordered)), digits),
        "p95": round(_percentile(ordered, 95.0), digits),
        "max": round(ordered[-1], digits),
        "values": [round(v, digits) for v in nums],
    }


def _leftover_staging_dirs(source_root: Path) -> list[str]:
    leftovers: list[str] = []
    if not source_root.exists():
        return leftovers
    for current, dirs, _files in os.walk(source_root):
        for name in dirs:
            if name.startswith((".unpackr-x-", ".unpackr-stage-")):
                rel = (Path(current) / name).relative_to(source_root).as_posix()
                leftovers.append(rel)
    return sorted(leftovers)


def inspect_journal_and_undo_integrity(
    src: Path,
    dst: Path,
    *,
    originals_before: dict[str, tuple[int, str]],
    journal_integrity_issues: Sequence[str],
    unresolved_run_ids: Sequence[str],
    moved_sources_rel: Sequence[str],
    generated_rel: Sequence[str],
    second_restored: Sequence[str],
    restored_skipped: Sequence[str],
) -> dict[str, Any]:
    """Verify journal health and exact post-Undo filesystem integrity.

    Every pre-run original must match exact (size, sha256), destination must be
    empty, second Undo must be a no-op, and any extra files in ``src`` must be
    explicitly accounted for as either reversed archive-extracted moves or
    journaled ``generated`` repair outputs.
    """
    restored_hashes = _tree_hashes(src, ignore_internal=True)
    dst_remaining = sorted(p.name for p in dst.iterdir()) if dst.exists() else []
    dst_empty_after_undo = dst_remaining == []

    missing_or_corrupt: list[str] = []
    for rel_key, expected_sig in sorted(originals_before.items()):
        if restored_hashes.get(rel_key) != expected_sig:
            missing_or_corrupt.append(rel_key)

    allowed_extras = set(moved_sources_rel) | set(generated_rel)
    unaccounted_extras = sorted(
        key for key in restored_hashes if key not in originals_before and key not in allowed_extras
    )

    journal_issues_list = list(journal_integrity_issues)
    unresolved_list = list(unresolved_run_ids)
    skipped_list = list(restored_skipped)
    second_list = list(second_restored)

    journal_integrity_ok = len(journal_issues_list) == 0 and len(unresolved_list) == 0
    undo_no_unaccounted_extras = len(unaccounted_extras) == 0
    second_undo_noop = len(second_list) == 0
    undo_hashes_match = (
        len(missing_or_corrupt) == 0
        and undo_no_unaccounted_extras
        and dst_empty_after_undo
        and second_undo_noop
        and len(skipped_list) == 0
    )

    return {
        "journal_integrity_ok": journal_integrity_ok,
        "journal_integrity_issues": journal_issues_list,
        "unresolved_run_ids": unresolved_list,
        "undo_hashes_match": undo_hashes_match,
        "undo_no_unaccounted_extras": undo_no_unaccounted_extras,
        "missing_or_corrupt_originals": missing_or_corrupt,
        "unaccounted_extra_files": unaccounted_extras,
        "dst_empty_after_undo": dst_empty_after_undo,
        "dst_remaining_after_undo": dst_remaining,
        "second_undo_noop": second_undo_noop,
        "skipped_undo_count": len(skipped_list),
    }


def reconcile_cleanup_accounting(
    *,
    run1_receipt: dict[str, Any],
    run2_receipt: dict[str, Any],
    expected_final_videos: Sequence[str],
    published_files: Sequence[str],
    preserved_intact: bool,
    writer_held_in_run1: bool,
    interrupted_in_run1: bool,
    controlled_failure_observed: bool,
    intact_sets: int,
    run1_completed_checkpoint_count: int,
    run2_reprocessed_completed: Sequence[str],
    leftover_staging_dirs: Sequence[str],
    moved_journal_count: int,
    quarantined_journal_count: int,
) -> dict[str, Any]:
    """Reconcile receipts, resume checkpoints, journals, and destination outputs."""
    errors: list[str] = []
    expected_sorted = sorted(expected_final_videos)
    published_sorted = sorted(published_files)

    counts1 = run1_receipt.get("counts", {}) if isinstance(run1_receipt.get("counts"), dict) else {}
    counts2 = run2_receipt.get("counts", {}) if isinstance(run2_receipt.get("counts"), dict) else {}
    total_videos_moved = int(counts1.get("videos_moved", 0)) + int(counts2.get("videos_moved", 0))
    total_rars_extracted = int(counts1.get("rars_extracted", 0)) + int(counts2.get("rars_extracted", 0))

    if published_sorted != expected_sorted:
        errors.append(f"published_files mismatch: expected {expected_sorted}, got {published_sorted}")
    if total_videos_moved != len(expected_sorted):
        errors.append(f"videos_moved mismatch: expected {len(expected_sorted)}, got {total_videos_moved}")
    if moved_journal_count != len(expected_sorted):
        errors.append(f"journal moved-entry mismatch: expected {len(expected_sorted)}, got {moved_journal_count}")
    if total_rars_extracted != intact_sets + 1:
        errors.append(f"rars_extracted mismatch: expected {intact_sets + 1}, got {total_rars_extracted}")
    if quarantined_journal_count <= 0:
        errors.append("no quarantined entries recorded in run journals")
    if not preserved_intact:
        errors.append("preserved non-video assets were modified or missing")
    if not writer_held_in_run1:
        errors.append("active writer folder was not held as video_still_writing in Run 1")
    if not interrupted_in_run1:
        errors.append("controlled Run 1 interruption was not recorded as cancelled")
    if not controlled_failure_observed:
        errors.append("controlled encrypted 7z failure was not observed in damaged list and tool failures")

    all_damaged = list(run1_receipt.get("damaged", [])) + list(run2_receipt.get("damaged", []))
    if not any("locked.7z" in str(item) for item in all_damaged):
        errors.append("locked.7z missing from combined damaged receipt list")

    resume_skipped_completed = run1_completed_checkpoint_count > 0 and len(run2_reprocessed_completed) == 0
    if not resume_skipped_completed:
        errors.append(
            f"resume checkpoint check failed (run1_completed={run1_completed_checkpoint_count}, "
            f"reprocessed={list(run2_reprocessed_completed)})"
        )

    no_leftover_staging = len(leftover_staging_dirs) == 0
    if not no_leftover_staging:
        errors.append(f"leftover staging directories found: {list(leftover_staging_dirs)}")

    disposition_counts_match = (
        published_sorted == expected_sorted
        and total_videos_moved == len(expected_sorted)
        and total_rars_extracted == intact_sets + 1
        and preserved_intact
        and writer_held_in_run1
        and interrupted_in_run1
        and controlled_failure_observed
    )

    return {
        "disposition_counts_match": disposition_counts_match,
        "accounting_reconciled": len(errors) == 0,
        "accounting_errors": errors,
        "resume_skipped_completed_folders": resume_skipped_completed,
        "run1_completed_checkpoint_count": int(run1_completed_checkpoint_count),
        "run2_reprocessed_completed": list(run2_reprocessed_completed),
        "no_leftover_staging_dirs": no_leftover_staging,
        "leftover_staging_dirs": list(leftover_staging_dirs),
        "moved_journal_count": int(moved_journal_count),
        "quarantined_journal_count": int(quarantined_journal_count),
    }


def evaluate_concurrency_decision(
    report: dict[str, Any],
    *,
    comparison: dict[str, Any] | None = None,
    tool_wait_threshold_pct: float = CONCURRENCY_TOOL_WAIT_THRESHOLD_PCT,
    max_space_amp_increase_pct: float = CONCURRENCY_MAX_SPACE_AMP_INCREASE_PCT,
    min_throughput_improvement_pct: float = CONCURRENCY_MIN_THROUGHPUT_IMPROVEMENT_PCT,
) -> dict[str, Any]:
    """Evaluate whether measured end-to-end evidence justifies prototyping concurrency.

    Always keeps ``default_concurrency`` sequential. Refuses to count skipped
    checks or hidden tool fallbacks as speed, and rejects any candidate that
    regresses safety/Undo/accounting invariants or fails to improve useful
    throughput.
    """
    verification = report.get("verification") if isinstance(report.get("verification"), dict) else {}
    backends = report.get("backends") if isinstance(report.get("backends"), dict) else {}
    wait = report.get("wait_breakdown") if isinstance(report.get("wait_breakdown"), dict) else {}

    blockers: list[str] = []
    reasons: list[str] = []

    required_bool_checks = (
        "undo_hashes_match",
        "disposition_counts_match",
        "preserved_intact",
        "writer_held_in_run1",
        "interrupted_in_run1",
        "controlled_failure_observed",
        "dst_empty_after_undo",
        "second_undo_noop",
    )
    optional_strict_checks = (
        "journal_integrity_ok",
        "accounting_reconciled",
        "resume_skipped_completed_folders",
        "no_leftover_staging_dirs",
        "all_checks_passed",
    )
    failed_checks = [k for k in required_bool_checks if verification.get(k) is False]
    failed_checks.extend(k for k in optional_strict_checks if k in verification and verification.get(k) is False)
    if verification and failed_checks:
        blockers.append(f"verification_failed:{','.join(failed_checks)}")
        reasons.append(f"Safety or accounting regression detected: {', '.join(failed_checks)}.")

    fallbacks = backends.get("tool_fallbacks")
    if isinstance(fallbacks, list) and fallbacks:
        blockers.append("tool_fallback_present")
        reasons.append(f"Tool fallbacks occurred ({fallbacks}); refusing to present fallback results as pure 7z.")

    if comparison is not None:
        pairing = comparison.get("pairing_checks") if isinstance(comparison.get("pairing_checks"), dict) else {}
        deltas = comparison.get("deltas") if isinstance(comparison.get("deltas"), dict) else {}
        if pairing and pairing.get("comparable") is False:
            bad_pairs = [k for k, v in pairing.items() if k != "comparable" and v is False]
            blockers.append(f"unpaired_comparison:{','.join(bad_pairs)}")
            reasons.append(f"Paired comparison gate failed ({', '.join(bad_pairs)}); cannot claim speedup.")

        vfs_delta = deltas.get("verified_files_per_second", {}).get("delta")
        vfs_pct = deltas.get("verified_files_per_second", {}).get("pct_change")
        mib_delta = deltas.get("effective_output_mib_per_sec", {}).get("delta")
        elapsed_delta = deltas.get("cleanup_elapsed_seconds", {}).get("delta")
        if (
            isinstance(vfs_delta, (int, float))
            and isinstance(elapsed_delta, (int, float))
            and (
                vfs_delta <= 0.0
                or elapsed_delta >= 0.0
                or (isinstance(vfs_pct, (int, float)) and vfs_pct < min_throughput_improvement_pct)
            )
        ):
            blockers.append("net_useful_throughput_did_not_improve")
            reasons.append(
                f"Net useful throughput did not exceed the {min_throughput_improvement_pct:.1f}% improvement floor "
                f"(verified_files_per_second delta={vfs_delta}, pct={vfs_pct}%, "
                f"cleanup_elapsed_seconds delta={elapsed_delta}, effective_output_mib_per_sec delta={mib_delta})."
            )

        amp_pct = deltas.get("peak_space_amplification_ratio", {}).get("pct_change")
        if amp_pct is None:
            amp_pct = deltas.get("peak_total_allocated_bytes", {}).get("pct_change")
        if isinstance(amp_pct, (int, float)) and amp_pct > max_space_amp_increase_pct:
            blockers.append("peak_disk_pressure_regressed")
            reasons.append(f"Peak disk pressure increased by {amp_pct:.2f}% (limit {max_space_amp_increase_pct:.1f}%).")

        if any(b.startswith(("verification_failed", "tool_fallback", "peak_disk_pressure")) for b in blockers):
            verdict = "reject_candidate_regression"
        elif any(b.startswith("unpaired_comparison") for b in blockers):
            verdict = "inconclusive_incomplete_evidence"
        elif "net_useful_throughput_did_not_improve" in blockers:
            verdict = "keep_sequential"
        else:
            verdict = "candidate_improved_within_gates"
            reasons.append("Paired comparison passed all integrity, pairing, throughput, and disk-pressure gates.")
        return {
            "verdict": verdict,
            "default_concurrency": "sequential",
            "threshold_tool_wait_share_pct": tool_wait_threshold_pct,
            "max_space_amplification_increase_pct": max_space_amp_increase_pct,
            "min_throughput_improvement_pct": min_throughput_improvement_pct,
            "blockers": blockers,
            "reasons": reasons,
        }

    tool_share_raw = wait.get("tool_wait_share_pct")
    tool_share = float(tool_share_raw) if isinstance(tool_share_raw, (int, float)) else 0.0
    par2_mode = backends.get("par2_mode")
    skipped_checks = backends.get("skipped_checks") if isinstance(backends.get("skipped_checks"), list) else []

    if blockers:
        verdict = "reject_candidate_regression"
    elif tool_share < tool_wait_threshold_pct:
        verdict = "keep_sequential"
        reasons.append(
            f"External tool wait is {tool_share:.2f}% (< {tool_wait_threshold_pct:.1f}% threshold); "
            f"storage, durable journaling, write-activity checks, and orchestration account for "
            f"{100.0 - tool_share:.2f}%."
        )
        if par2_mode != "real_repair" or skipped_checks:
            reasons.append(
                "PAR2 repair was unavailable on this host (recorded explicitly under skipped_checks); "
                "real-PAR2 host measurements are still needed before authorizing any concurrency prototype."
            )
    elif par2_mode != "real_repair" or skipped_checks:
        blockers.append("skipped_checks_present")
        verdict = "inconclusive_incomplete_evidence"
        reasons.append(
            f"Tool wait reached {tool_share:.2f}%, but skipped checks remain ({skipped_checks}); "
            "refusing to authorize concurrency while PAR2 repair was not exercised."
        )
    else:
        verdict = "eligible_for_bounded_2set_prototype"
        reasons.append(
            f"Tool wait reached {tool_share:.2f}% (>= {tool_wait_threshold_pct:.1f}%) with real PAR2 repair "
            "and all safety/Undo checks passing; eligible for a bounded 2-set independent prep prototype only."
        )

    return {
        "verdict": verdict,
        "default_concurrency": "sequential",
        "threshold_tool_wait_share_pct": tool_wait_threshold_pct,
        "max_space_amplification_increase_pct": max_space_amp_increase_pct,
        "blockers": blockers,
        "reasons": reasons,
    }


def _build_synthetic_video(ffmpeg_cmd: list[str], target: Path, *, duration_seconds: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            *ffmpeg_cmd,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=duration={duration_seconds}:size=640x360:rate=25",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-b:v",
            "1500k",
            "-y",
            str(target),
        ],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


def _derive_unique_video(ffmpeg_cmd: list[str], base_video: Path, target: Path, *, tag: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            *ffmpeg_cmd,
            "-v",
            "error",
            "-i",
            str(base_video),
            "-c",
            "copy",
            "-metadata",
            f"title={tag}",
            "-y",
            str(target),
        ],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )


def run_e2e_cleanup_benchmark(
    work_dir: Path | None = None,
    *,
    intact_sets: int = 4,
    video_duration_seconds: int = 12,
    storage_class: str = "auto",
    cache_state: str = "unspecified",
) -> dict[str, Any]:
    """Measure the complete Unpackr multi-archive cleanup pipeline on a disposable synthetic fixture.

    Exercises real PAR2 (when installed, otherwise explicitly recorded as unavailable),
    7-Zip extraction, ffmpeg validation, destination publication, quarantine, receipt
    generation, active-writer hold + interrupted resume, controlled 7-Zip failure,
    exclusive bottleneck attribution, and full journal/accounting/Undo verification.
    """
    import unpackr.cli as cli_mod
    import unpackr.core.archive_processor as archive_mod
    import unpackr.core.remover as remover_mod
    import unpackr.core.write_activity as wa_mod
    import unpackr.utils.defensive as defensive_mod
    import unpackr.utils.filesystem_policy as fs_policy_mod
    import unpackr.utils.run_state as run_state_mod
    from unpackr.cli import UnpackrApp
    from unpackr.core.config import Config
    from unpackr.core.remover import (
        QUARANTINE_DIR,
        RunJournal,
        _journal_integrity_issues,
        list_runs,
        load_run_entries,
        restore_run,
        run_recovery_unresolved,
    )
    from unpackr.utils.run_state import RunState, default_state_path
    from unpackr.utils.run_summary import build_unpackr_run_summary, dumps_run_summary
    from unpackr.utils.safety import SubprocessSafety
    from unpackr.utils.system_check import SystemCheck
    from unpackr.version import __version__

    started_total = time.perf_counter()
    intact_sets = max(1, int(intact_sets))
    video_duration_seconds = max(11, int(video_duration_seconds))
    resolved_storage_class = _infer_storage_class(work_dir, storage_class)

    sys_check = SystemCheck(Config())
    sevenz_cmd = sys_check.get_tool_command("7z")
    ffmpeg_cmd = sys_check.get_tool_command("ffmpeg")
    ffprobe_cmd = sys_check.get_tool_command("ffprobe")
    par2_cmd = sys_check.get_tool_command("par2")

    if not sevenz_cmd or not ffmpeg_cmd:
        missing = [name for name, cmd in (("7z", sevenz_cmd), ("ffmpeg", ffmpeg_cmd)) if not cmd]
        raise RuntimeError(
            f"e2e-cleanup requires real external tools ({', '.join(missing)} missing); refusing to substitute fakes"
        )

    root = Path(tempfile.mkdtemp(prefix="unpackr-bench-e2e-", dir=work_dir))
    src = root / "src"
    dst = root / "dst"
    logs = root / "logs"
    work = root / "work"
    for d in (src, dst, logs, work):
        d.mkdir(parents=True, exist_ok=True)

    disk_before = shutil.disk_usage(root).free
    storage_peaks: dict[str, Any] = {
        "peak_staging_bytes": 0,
        "peak_output_bytes": 0,
        "peak_quarantine_bytes": 0,
        "peak_source_bytes": 0,
        "peak_total_allocated_bytes": 0,
        "disk_free_bytes_before": disk_before,
        "disk_free_bytes_min": disk_before,
    }
    peak_lock = threading.Lock()

    sampling_overhead = [0.0]

    def sample_storage() -> None:
        t0 = time.perf_counter()
        src_b, st_b, q_b = _scan_src_tree_bytes(src, QUARANTINE_DIR)
        out_b = _dir_bytes(dst)
        total_b = src_b + out_b
        free_b = shutil.disk_usage(root).free
        dt = time.perf_counter() - t0
        with peak_lock:
            sampling_overhead[0] += dt
            storage_peaks["peak_staging_bytes"] = max(int(storage_peaks["peak_staging_bytes"]), st_b)
            storage_peaks["peak_output_bytes"] = max(int(storage_peaks["peak_output_bytes"]), out_b)
            storage_peaks["peak_quarantine_bytes"] = max(int(storage_peaks["peak_quarantine_bytes"]), q_b)
            storage_peaks["peak_source_bytes"] = max(int(storage_peaks["peak_source_bytes"]), src_b)
            storage_peaks["peak_total_allocated_bytes"] = max(int(storage_peaks["peak_total_allocated_bytes"]), total_b)
            storage_peaks["disk_free_bytes_min"] = min(int(storage_peaks["disk_free_bytes_min"]), free_b)

    try:
        # 1. Author disposable synthetic fixtures (timed separately from cleanup).
        setup_t0 = time.perf_counter()
        base_video = work / "base.mkv"
        _build_synthetic_video(ffmpeg_cmd, base_video, duration_seconds=video_duration_seconds)

        expected_final_videos: list[str] = []
        archive_payload_bytes = 0
        video_payload_bytes = 0

        # Intact multi-archive sets.
        for idx in range(1, intact_sets + 1):
            rel_name = f"Intact.Set.{idx:02d}"
            folder = src / rel_name
            folder.mkdir(parents=True)
            vid = work / f"{rel_name}.mkv"
            _derive_unique_video(ffmpeg_cmd, base_video, vid, tag=rel_name)
            video_payload_bytes += vid.stat().st_size
            arc = folder / f"{rel_name}.7z"
            subprocess.run(
                [*sevenz_cmd, "a", "-mx1", str(arc), str(vid)],
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
            archive_payload_bytes += arc.stat().st_size
            (folder / f"{rel_name}.nfo").write_text(f"Synthetic release {rel_name}\n", encoding="utf-8")
            expected_final_videos.append(f"{rel_name}.mkv")

        # Repairable PAR2 set (real par2 when installed; honest unavailable status otherwise).
        par2_folder = src / "Par2.Set"
        par2_folder.mkdir(parents=True)
        par2_vid = work / "Par2.Set.mkv"
        _derive_unique_video(ffmpeg_cmd, base_video, par2_vid, tag="Par2.Set")
        video_payload_bytes += par2_vid.stat().st_size
        subprocess.run(
            [*sevenz_cmd, "a", "-v500k", "-mx0", str(par2_folder / "Par2.Set.7z"), str(par2_vid)],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        par2_vols = sorted(par2_folder.glob("Par2.Set.7z.*"))
        if par2_cmd:
            subprocess.run(
                [*par2_cmd, "c", "-q", "-r60", "Par2.Set.par2", *[v.name for v in par2_vols]],
                cwd=par2_folder,
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
            # Delete final volume so real par2 genuinely repairs it.
            par2_vols[-1].unlink()
            par2_mode = "real_repair"
        else:
            # No par2 binary on host: leave split volumes intact alongside a .par2 file
            # so Unpackr executes process_par2_files and records par2_unavailable honestly.
            (par2_folder / "Par2.Set.par2").write_bytes(b"PAR2\x00PKT" + b"\x00" * 57)
            par2_mode = "unavailable_on_host"
        archive_payload_bytes += sum(p.stat().st_size for p in par2_folder.glob("Par2.Set.7z.*"))
        (par2_folder / "Par2.Set.nfo").write_text("PAR2 release\n", encoding="utf-8")
        expected_final_videos.append("Par2.Set.mkv")

        # Preserved non-video content folder.
        preserved_folder = src / "Preserved.Assets"
        preserved_folder.mkdir(parents=True)
        (preserved_folder / "track_01.mp3").write_bytes(b"ID3" + b"\x00" * 4096)
        (preserved_folder / "manual.pdf").write_bytes(b"%PDF-1.4\n%synthetic\n" + b"0" * 4096)
        preserved_before = _tree_hashes(preserved_folder, ignore_internal=False)

        # Incomplete writer folder (held open with a real write handle during Run 1).
        writer_folder = src / "Incomplete.Writer"
        writer_folder.mkdir(parents=True)
        writer_video = writer_folder / "Incomplete.Writer.mkv"
        _derive_unique_video(ffmpeg_cmd, base_video, writer_video, tag="Incomplete.Writer")
        video_payload_bytes += writer_video.stat().st_size
        (writer_folder / "Incomplete.Writer.nfo").write_text("writer release\n", encoding="utf-8")
        expected_final_videos.append("Incomplete.Writer.mkv")

        # Controlled tool failure folder (header-encrypted 7z fails 7z l -slt -p- cleanly).
        fail_folder = src / "Controlled.ToolFailure"
        fail_folder.mkdir(parents=True)
        secret_payload = work / "secret.txt"
        secret_payload.write_text("controlled encrypted archive failure\n", encoding="utf-8")
        subprocess.run(
            [*sevenz_cmd, "a", "-pBenchSecret", "-mhe=on", str(fail_folder / "locked.7z"), str(secret_payload)],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        (fail_folder / "locked.nfo").write_text("controlled failure\n", encoding="utf-8")

        # Backdate all fixtures so mtimes are settled (only open writer handle holds Incomplete.Writer),
        # and order mtimes deterministically so Run 1 processes earlier folders before the controlled cancel.
        _age_tree(src, seconds=3600)
        ordered_folders = [
            src / "Par2.Set",
            src / "Controlled.ToolFailure",
            src / "Incomplete.Writer",
            *(src / f"Intact.Set.{idx:02d}" for idx in range(1, intact_sets + 1)),
            preserved_folder,
        ]
        base_mtime = time.time() - 3600
        for offset, folder_path in enumerate(ordered_folders):
            ts = base_mtime + offset * 10
            with suppress(OSError):
                os.utime(folder_path, (ts, ts))

        originals_before = _tree_hashes(src, ignore_internal=True)
        initial_input_bytes = sum(size for size, _digest in originals_before.values())
        manifest_id = (
            f"e2e-cleanup:v2:intact={intact_sets}:par2=1:preserved=1:writer=1:failure=1:dur={video_duration_seconds}s"
        )
        manifest_spec_payload = json.dumps(
            {
                "manifest_id": manifest_id,
                "folders": [{"name": fp.name, "category": _folder_category(fp.name)} for fp in ordered_folders],
                "expected_final_videos": sorted(expected_final_videos),
                "preserved_files": sorted(preserved_before.keys()),
            },
            sort_keys=True,
        ).encode("utf-8")
        manifest_spec_sha256 = hashlib.sha256(manifest_spec_payload).hexdigest()
        input_tree_payload = json.dumps(
            [[k, v[0], v[1]] for k, v in sorted(originals_before.items())],
            separators=(",", ":"),
        ).encode("utf-8")
        input_tree_sha256 = hashlib.sha256(input_tree_payload).hexdigest()

        fixture_setup_seconds = time.perf_counter() - setup_t0
        sample_storage()

        # 2. Instrument real SubprocessSafety, RunJournal, RunState, fsync_dir, and write_activity
        #    for exclusive bottleneck attribution and per-case timing distribution.
        attribution = _ExclusiveAttributionTracker()
        tool_wait_by_bin: dict[str, float] = {"7z": 0.0, "ffmpeg": 0.0, "ffprobe": 0.0, "par2": 0.0}
        tool_calls_by_bin: dict[str, int] = {"7z": 0, "ffmpeg": 0, "ffprobe": 0, "par2": 0}
        tool_failures: list[dict[str, Any]] = []
        par2_outcomes: list[dict[str, str]] = []
        stage_times: dict[str, float] = {
            "scan_and_plan": 0.0,
            "par2_repair": 0.0,
            "archive_extract": 0.0,
            "media_validation": 0.0,
            "destination_publish": 0.0,
            "quarantine_cleanup": 0.0,
            "receipt_and_summary": 0.0,
            "interrupted_resume_run": 0.0,
            "undo_and_verify": 0.0,
        }
        stage_lock = threading.Lock()

        folder_timings: dict[str, dict[str, Any]] = {
            fp.name: {
                "folder": fp.name,
                "category": _folder_category(fp.name),
                "run1_elapsed_seconds": 0.0,
                "run2_elapsed_seconds": 0.0,
                "run1_processed": False,
                "run2_processed": False,
            }
            for fp in ordered_folders
        }
        run2_processed_folder_keys: set[str] = set()

        orig_run_timeout = SubprocessSafety.run_with_timeout
        orig_run_lines = SubprocessSafety.run_with_line_handler
        orig_rj_prepare = RunJournal.prepare
        orig_rj_complete = RunJournal.complete
        orig_rj_abort = RunJournal.abort
        orig_rj_append = RunJournal._append
        orig_rs_mark = RunState.mark_completed
        orig_rs_save = RunState.save
        orig_fsync_dir = fs_policy_mod.fsync_dir
        orig_remover_fsync = remover_mod.fsync_dir
        orig_defensive_fsync = defensive_mod.fsync_dir
        orig_run_state_fsync = run_state_mod.fsync_dir

        orig_wa_observe = wa_mod.observe
        orig_wa_observe_many = wa_mod.observe_many
        orig_wa_recheck = wa_mod.recheck
        orig_wa_recheck_many = wa_mod.recheck_many
        orig_wa_probe_writer = wa_mod.probe_writer
        orig_wa_probe_writers = wa_mod.probe_writers
        orig_cli_observe = cli_mod.observe
        orig_cli_recheck = cli_mod.recheck
        orig_cli_recheck_many = cli_mod.recheck_many
        orig_cli_probe_writers = cli_mod.probe_writers
        orig_arc_observe_many = archive_mod.observe_many
        orig_arc_recheck_many = archive_mod.recheck_many
        orig_arc_probe_writer = archive_mod.probe_writer

        def _timed_run_timeout(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[bool, str, str, int]:
            kind = _tool_kind(cmd)
            op_name = str(kwargs.get("operation", ""))
            bucket = _tool_operation_bucket(cmd, op_name)
            t0 = time.perf_counter()
            with attribution.scope(bucket):
                res = orig_run_timeout(cmd, *args, **kwargs)
            dt = time.perf_counter() - t0
            if bucket in ("tool_7z_extract", "tool_par2_repair"):
                sample_storage()
            with stage_lock:
                tool_wait_by_bin[kind] = tool_wait_by_bin.get(kind, 0.0) + dt
                tool_calls_by_bin[kind] = tool_calls_by_bin.get(kind, 0) + 1
                is_expected_ffmpeg_probe = (
                    kind == "ffmpeg"
                    and op_name.startswith("Video metadata check:")
                    and int(res[3]) == 1
                    and "at least one output file" in (res[2] or "").lower()
                )
                if (not res[0] or res[3] != 0) and not is_expected_ffmpeg_probe:
                    tool_failures.append(
                        {
                            "tool": kind,
                            "exit_code": int(res[3]),
                            "operation": op_name,
                        }
                    )
            return res

        def _timed_run_lines(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[bool, str, int]:
            kind = _tool_kind(cmd)
            op_name = str(kwargs.get("operation", ""))
            bucket = _tool_operation_bucket(cmd, op_name)
            t0 = time.perf_counter()
            with attribution.scope(bucket):
                res = orig_run_lines(cmd, *args, **kwargs)
            dt = time.perf_counter() - t0
            if bucket in ("tool_7z_extract", "tool_par2_repair"):
                sample_storage()
            with stage_lock:
                tool_wait_by_bin[kind] = tool_wait_by_bin.get(kind, 0.0) + dt
                tool_calls_by_bin[kind] = tool_calls_by_bin.get(kind, 0) + 1
                if not res[0] or res[2] != 0:
                    tool_failures.append(
                        {
                            "tool": kind,
                            "exit_code": int(res[2]),
                            "operation": op_name,
                        }
                    )
            return res

        def _wrap_journal_method(orig_fn: Any) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                with attribution.scope("journal_and_fsync"):
                    return orig_fn(*args, **kwargs)

            return _wrapped

        def _wrap_probe_fn(orig_fn: Any) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                with attribution.scope("write_activity_probe"):
                    return orig_fn(*args, **kwargs)

            return _wrapped

        cfg_path = root / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "delete_mode": "quarantine",
                    "min_sample_size_mb": 1,
                    "min_video_duration_seconds": 5,
                    "log_folder": str(logs),
                    "quarantine_retention_days": 14,
                }
            ),
            encoding="utf-8",
        )

        def _instrument_app(app: UnpackrApp, *, interrupt_before_last: bool, run_index: int) -> None:
            orig_par2 = app.archive_processor.process_par2_files
            orig_extract = app.archive_processor.process_rar_files
            orig_check_vid = app.video_processor.check_video_health
            orig_probe_dur = app.video_processor.probe_duration
            orig_move = app.file_handler.move_file
            orig_prep_rem = app._prepare_removal
            orig_process_folder = app.process_folder

            def _wrap_par2(folder: Path) -> bool:
                t0 = time.perf_counter()
                ok = orig_par2(folder)
                dt = time.perf_counter() - t0
                with stage_lock:
                    stage_times["par2_repair"] += dt
                    outcome = app.archive_processor.last_par2
                    if outcome.status != "none":
                        par2_outcomes.append(
                            {
                                "folder": folder.name,
                                "status": outcome.status,
                                "reason_code": outcome.reason_code,
                            }
                        )
                return ok

            def _wrap_extract(*args: Any, **kwargs: Any) -> Any:
                t0 = time.perf_counter()
                res = orig_extract(*args, **kwargs)
                dt = time.perf_counter() - t0
                with stage_lock:
                    stage_times["archive_extract"] += dt
                return res

            def _wrap_check_vid(*args: Any, **kwargs: Any) -> Any:
                t0 = time.perf_counter()
                res = orig_check_vid(*args, **kwargs)
                dt = time.perf_counter() - t0
                with stage_lock:
                    stage_times["media_validation"] += dt
                return res

            def _wrap_probe_dur(*args: Any, **kwargs: Any) -> Any:
                t0 = time.perf_counter()
                res = orig_probe_dur(*args, **kwargs)
                dt = time.perf_counter() - t0
                with stage_lock:
                    stage_times["media_validation"] += dt
                return res

            def _wrap_move(*args: Any, **kwargs: Any) -> bool:
                t0 = time.perf_counter()
                with attribution.scope("destination_publish_io"):
                    res = orig_move(*args, **kwargs)
                dt = time.perf_counter() - t0
                sample_storage()
                with stage_lock:
                    stage_times["destination_publish"] += dt
                return res

            def _wrap_prep_rem(source_dir: Path) -> None:
                orig_prep_rem(source_dir)
                remover = getattr(app, "remover", None)
                if remover is not None:
                    orig_remove = remover.remove

                    def _wrap_remove(*r_args: Any, **r_kwargs: Any) -> str:
                        t0 = time.perf_counter()
                        with attribution.scope("quarantine_cleanup_io"):
                            res = orig_remove(*r_args, **r_kwargs)
                        dt = time.perf_counter() - t0
                        with stage_lock:
                            stage_times["quarantine_cleanup"] += dt
                        return res

                    remover.remove = _wrap_remove  # type: ignore[method-assign]

            def _wrap_process_folder(folder: Path, destination_dir: Path, current: int, total: int) -> int:
                t0 = time.perf_counter()
                moved = orig_process_folder(folder, destination_dir, current, total)
                dt = time.perf_counter() - t0
                sample_storage()
                with stage_lock:
                    entry = folder_timings.get(folder.name)
                    if entry is not None:
                        if run_index == 1:
                            entry["run1_elapsed_seconds"] += dt
                            entry["run1_processed"] = True
                        else:
                            entry["run2_elapsed_seconds"] += dt
                            entry["run2_processed"] = True
                    if run_index == 2:
                        run2_processed_folder_keys.add(str(folder.resolve(strict=False)))
                # Trigger a realistic mid-run cancellation right before the final folder so
                # Run 2 exercises genuine --resume checkpoint recovery alongside the held writer.
                if interrupt_before_last and total >= 2 and current == total - 1:
                    app.cancellation_requested = True
                return moved

            app.archive_processor.process_par2_files = _wrap_par2  # type: ignore[method-assign]
            app.archive_processor.process_rar_files = _wrap_extract  # type: ignore[method-assign]
            app.video_processor.check_video_health = _wrap_check_vid  # type: ignore[method-assign]
            app.video_processor.probe_duration = _wrap_probe_dur  # type: ignore[method-assign]
            app.file_handler.move_file = _wrap_move  # type: ignore[method-assign]
            app._prepare_removal = _wrap_prep_rem  # type: ignore[method-assign]
            app.process_folder = _wrap_process_folder  # type: ignore[method-assign]

        wrapped_fsync = _wrap_journal_method(orig_fsync_dir)
        SubprocessSafety.run_with_timeout = staticmethod(_timed_run_timeout)  # type: ignore[assignment]
        SubprocessSafety.run_with_line_handler = staticmethod(_timed_run_lines)  # type: ignore[assignment]
        RunJournal.prepare = _wrap_journal_method(orig_rj_prepare)  # type: ignore[method-assign]
        RunJournal.complete = _wrap_journal_method(orig_rj_complete)  # type: ignore[method-assign]
        RunJournal.abort = _wrap_journal_method(orig_rj_abort)  # type: ignore[method-assign]
        RunJournal._append = _wrap_journal_method(orig_rj_append)  # type: ignore[method-assign]
        RunState.mark_completed = _wrap_journal_method(orig_rs_mark)  # type: ignore[method-assign]
        RunState.save = _wrap_journal_method(orig_rs_save)  # type: ignore[method-assign]
        fs_policy_mod.fsync_dir = wrapped_fsync
        remover_mod.fsync_dir = wrapped_fsync
        defensive_mod.fsync_dir = wrapped_fsync
        run_state_mod.fsync_dir = wrapped_fsync
        wa_mod.observe = _wrap_probe_fn(orig_wa_observe)
        wa_mod.observe_many = _wrap_probe_fn(orig_wa_observe_many)
        wa_mod.recheck = _wrap_probe_fn(orig_wa_recheck)
        wa_mod.recheck_many = _wrap_probe_fn(orig_wa_recheck_many)
        wa_mod.probe_writer = _wrap_probe_fn(orig_wa_probe_writer)
        wa_mod.probe_writers = _wrap_probe_fn(orig_wa_probe_writers)
        cli_mod.observe = _wrap_probe_fn(orig_cli_observe)
        cli_mod.recheck = _wrap_probe_fn(orig_cli_recheck)
        cli_mod.recheck_many = _wrap_probe_fn(orig_cli_recheck_many)
        cli_mod.probe_writers = _wrap_probe_fn(orig_cli_probe_writers)
        archive_mod.observe_many = _wrap_probe_fn(orig_arc_observe_many)
        archive_mod.recheck_many = _wrap_probe_fn(orig_arc_recheck_many)
        archive_mod.probe_writer = _wrap_probe_fn(orig_arc_probe_writer)

        run1_completed_folders: set[str] = set()
        run1_to_receipt_seconds = 0.0
        try:
            # 3. Run 1: active writer held open + controlled mid-run interruption before last folder.
            cleanup_t0 = time.perf_counter()
            attribution.start()
            run1_receipt: dict[str, Any]
            run2_receipt: dict[str, Any]

            with redirect_stdout(io.StringIO()):
                with open(writer_video, "r+b") as _active_writer_handle:
                    app1 = UnpackrApp(Config(cfg_path))
                    app1.plain_progress = True
                    app1.destination_dir = dst
                    app1.run_state = RunState.load(default_state_path(src))
                    app1.run_state.configure(src, dst)
                    _instrument_app(app1, interrupt_before_last=True, run_index=1)

                    t_scan1 = time.perf_counter()
                    app1.scan_and_plan(src)
                    stage_times["scan_and_plan"] += time.perf_counter() - t_scan1

                    app1.run(src, dst)

                    t_rcpt1 = time.perf_counter()
                    errs1, warns1 = app1.finish_issues()
                    run1_receipt = build_unpackr_run_summary(
                        status="cancelled" if app1.cancellation_requested else "completed",
                        exit_code=3 if errs1 else 0,
                        source=str(src),
                        destination=str(dst),
                        cancelled=app1.cancellation_requested,
                        stats=app1.stats.get_snapshot(),
                        errors=errs1,
                        warnings=warns1,
                        version=__version__,
                        items=[item.to_dict() for item in app1.report.finalize(app1.config.removable_extensions)],
                        removal=app1.removal_summary(),
                        damaged=list(app1.damaged),
                    )
                    _ = dumps_run_summary(run1_receipt)
                    stage_times["receipt_and_summary"] += time.perf_counter() - t_rcpt1
                    run1_to_receipt_seconds = time.perf_counter() - cleanup_t0
                    sample_storage()

                state_after_run1 = RunState.load(default_state_path(src))
                run1_completed_folders = set(state_after_run1.completed)

                writer_held_in_run1 = any(
                    item.get("reason_code") == "video_still_writing" for item in run1_receipt.get("items", [])
                )
                interrupted_in_run1 = bool(run1_receipt.get("cancelled"))

                # 4. Run 2: writer handle closed -> resume from RunState checkpoints.
                resume_t0 = time.perf_counter()
                app2 = UnpackrApp(Config(cfg_path))
                app2.plain_progress = True
                app2.destination_dir = dst
                app2.run_state = RunState.load(default_state_path(src))
                app2.run_state.configure(src, dst)
                app2.resume_enabled = True
                _instrument_app(app2, interrupt_before_last=False, run_index=2)

                t_scan2 = time.perf_counter()
                app2.scan_and_plan(src)
                stage_times["scan_and_plan"] += time.perf_counter() - t_scan2

                app2.run(src, dst)

                t_rcpt2 = time.perf_counter()
                errs2, warns2 = app2.finish_issues()
                run2_receipt = build_unpackr_run_summary(
                    status="completed_with_errors" if errs2 else "completed",
                    exit_code=3 if errs2 else 0,
                    source=str(src),
                    destination=str(dst),
                    cancelled=app2.cancellation_requested,
                    stats=app2.stats.get_snapshot(),
                    errors=errs2,
                    warnings=warns2,
                    version=__version__,
                    items=[item.to_dict() for item in app2.report.finalize(app2.config.removable_extensions)],
                    removal=app2.removal_summary(),
                    damaged=list(app2.damaged),
                )
                _ = dumps_run_summary(run2_receipt)
                stage_times["receipt_and_summary"] += time.perf_counter() - t_rcpt2
                stage_times["interrupted_resume_run"] = time.perf_counter() - resume_t0
                attribution.stop()
                cleanup_elapsed = max(1e-6, time.perf_counter() - cleanup_t0)
                sample_storage()
        finally:
            if attribution._active:
                attribution.stop()
            SubprocessSafety.run_with_timeout = orig_run_timeout  # type: ignore[assignment]
            SubprocessSafety.run_with_line_handler = orig_run_lines  # type: ignore[assignment]
            RunJournal.prepare = orig_rj_prepare  # type: ignore[method-assign]
            RunJournal.complete = orig_rj_complete  # type: ignore[method-assign]
            RunJournal.abort = orig_rj_abort  # type: ignore[method-assign]
            RunJournal._append = orig_rj_append  # type: ignore[method-assign]
            RunState.mark_completed = orig_rs_mark  # type: ignore[method-assign]
            RunState.save = orig_rs_save  # type: ignore[method-assign]
            fs_policy_mod.fsync_dir = orig_fsync_dir
            remover_mod.fsync_dir = orig_remover_fsync
            defensive_mod.fsync_dir = orig_defensive_fsync
            run_state_mod.fsync_dir = orig_run_state_fsync
            wa_mod.observe = orig_wa_observe
            wa_mod.observe_many = orig_wa_observe_many
            wa_mod.recheck = orig_wa_recheck
            wa_mod.recheck_many = orig_wa_recheck_many
            wa_mod.probe_writer = orig_wa_probe_writer
            wa_mod.probe_writers = orig_wa_probe_writers
            cli_mod.observe = orig_cli_observe
            cli_mod.recheck = orig_cli_recheck
            cli_mod.recheck_many = orig_cli_recheck_many
            cli_mod.probe_writers = orig_cli_probe_writers
            archive_mod.observe_many = orig_arc_observe_many
            archive_mod.recheck_many = orig_arc_recheck_many
            archive_mod.probe_writer = orig_arc_probe_writer

        # 5. Inspect journals, outputs, staging dirs, and accounting BEFORE Undo.
        published_files = sorted(p.name for p in dst.iterdir() if p.is_file())
        verified_output_bytes = sum(p.stat().st_size for p in dst.iterdir() if p.is_file())
        preserved_after_cleanup = _tree_hashes(preserved_folder, ignore_internal=False)
        preserved_intact = preserved_after_cleanup == preserved_before
        leftover_staging = _leftover_staging_dirs(src)

        all_damaged = list(run1_receipt.get("damaged", [])) + list(run2_receipt.get("damaged", []))
        controlled_failure_observed = any("locked.7z" in d for d in all_damaged) and any(
            f["tool"] == "7z" and f["exit_code"] != 0 for f in tool_failures
        )

        runs_before_undo = list_runs(src)
        journal_integrity_issues: list[str] = []
        unresolved_run_ids: list[str] = []
        moved_sources_rel: list[str] = []
        moved_journal_count = 0
        quarantined_journal_count = 0
        src_resolved = src.resolve(strict=False)
        for info in runs_before_undo:
            journal_integrity_issues.extend(_journal_integrity_issues(src, info.run_id))
            if run_recovery_unresolved(src, info.run_id):
                unresolved_run_ids.append(info.run_id)
            for entry in load_run_entries(src, info.run_id):
                op = entry.get("op")
                if op == "moved":
                    moved_journal_count += 1
                    raw_src = entry.get("src")
                    if isinstance(raw_src, str) and raw_src:
                        with suppress(ValueError):
                            rel = Path(raw_src).resolve(strict=False).relative_to(src_resolved).as_posix()
                            moved_sources_rel.append(rel)
                elif op == "quarantined":
                    quarantined_journal_count += 1

        run2_reprocessed_completed = sorted(run1_completed_folders & run2_processed_folder_keys)
        accounting = reconcile_cleanup_accounting(
            run1_receipt=run1_receipt,
            run2_receipt=run2_receipt,
            expected_final_videos=expected_final_videos,
            published_files=published_files,
            preserved_intact=preserved_intact,
            writer_held_in_run1=writer_held_in_run1,
            interrupted_in_run1=interrupted_in_run1,
            controlled_failure_observed=controlled_failure_observed,
            intact_sets=intact_sets,
            run1_completed_checkpoint_count=len(run1_completed_folders),
            run2_reprocessed_completed=run2_reprocessed_completed,
            leftover_staging_dirs=leftover_staging,
            moved_journal_count=moved_journal_count,
            quarantined_journal_count=quarantined_journal_count,
        )

        # 6. Undo newest-first across all runs and verify every original file hash and journal agrees.
        undo_t0 = time.perf_counter()
        restored_paths: list[str] = []
        skipped_paths: list[str] = []
        generated_rel: list[str] = []
        for info in runs_before_undo:
            res = restore_run(src, info.run_id)
            restored_paths.extend(res.restored)
            skipped_paths.extend(res.skipped)
            for gen in res.generated:
                with suppress(ValueError):
                    generated_rel.append(Path(gen).resolve(strict=False).relative_to(src_resolved).as_posix())

        # Second Undo must be a no-op.
        second_restored: list[str] = []
        for info in runs_before_undo:
            second_restored.extend(restore_run(src, info.run_id).restored)

        undo_check = inspect_journal_and_undo_integrity(
            src,
            dst,
            originals_before=originals_before,
            journal_integrity_issues=journal_integrity_issues,
            unresolved_run_ids=unresolved_run_ids,
            moved_sources_rel=moved_sources_rel,
            generated_rel=generated_rel,
            second_restored=second_restored,
            restored_skipped=skipped_paths,
        )
        stage_times["undo_and_verify"] = time.perf_counter() - undo_t0
        sample_storage()

        # 7. Build per-folder and per-category case distribution (including held & failed cases).
        combined_items = list(run1_receipt.get("items", [])) + list(run2_receipt.get("items", []))
        case_by_folder: list[dict[str, Any]] = []
        category_buckets: dict[str, list[dict[str, Any]]] = {}
        for fp in ordered_folders:
            name = fp.name
            rec = folder_timings[name]
            cat = rec["category"]
            r1_s = round(float(rec["run1_elapsed_seconds"]), 4)
            r2_s = round(float(rec["run2_elapsed_seconds"]), 4)
            tot_s = round(r1_s + r2_s, 4)
            matching_reasons = sorted(
                {
                    str(item.get("reason_code"))
                    for item in combined_items
                    if item.get("reason_code") and name in str(item.get("path", ""))
                }
            )
            if cat == "preserved_non_video":
                run1_out = "preserved"
                final_out = "preserved"
            elif cat == "controlled_tool_failure":
                run1_out = "failed_damaged" if rec["run1_processed"] else "skipped_cancelled"
                final_out = "damaged_quarantined" if controlled_failure_observed else "unexpected"
            elif cat == "incomplete_writer":
                run1_out = "held_writer" if writer_held_in_run1 else "unexpected"
                final_out = "published_verified" if f"{name}.mkv" in published_files else "held"
            else:
                run1_out = "completed" if rec["run1_processed"] else "skipped_cancelled"
                final_out = "published_verified" if f"{name}.mkv" in published_files else "incomplete"
            entry_out = {
                "folder": name,
                "category": cat,
                "run1_elapsed_seconds": r1_s,
                "run2_elapsed_seconds": r2_s,
                "total_elapsed_seconds": tot_s,
                "run1_outcome": run1_out,
                "final_outcome": final_out,
                "reason_codes": matching_reasons,
            }
            case_by_folder.append(entry_out)
            category_buckets.setdefault(cat, []).append(entry_out)

        case_by_category: dict[str, Any] = {}
        for cat, entries in sorted(category_buckets.items()):
            totals = [float(e["total_elapsed_seconds"]) for e in entries]
            dist = _distribution_summary(totals, digits=4)
            case_by_category[cat] = {
                "count": len(entries),
                "min_seconds": dist["min"],
                "median_seconds": dist["median"],
                "max_seconds": dist["max"],
                "total_seconds": round(sum(totals), 4),
                "outcomes": sorted({str(e["final_outcome"]) for e in entries}),
            }

        # 8. Compute byte passes, wait breakdown, exclusive attribution, disk pressure, and decision.
        total_tool_wait = sum(tool_wait_by_bin.values())
        storage_and_orchestration = max(0.0, cleanup_elapsed - total_tool_wait)
        tool_share_pct = round((total_tool_wait / cleanup_elapsed) * 100.0, 2)
        storage_share_pct = round((storage_and_orchestration / cleanup_elapsed) * 100.0, 2)
        verified_output_mib = verified_output_bytes / (1024 * 1024)
        total_e2e_elapsed = time.perf_counter() - started_total
        attribution_summary = attribution.build_summary(total_elapsed=cleanup_elapsed)

        par2_read_passes = 2 if par2_mode == "real_repair" else 0
        byte_passes = {
            "par2_read_passes": par2_read_passes,
            "archive_extract_read_passes": 1,
            "archive_extract_staging_write_passes": 1,
            "staging_promote_copy_passes": 0,
            "media_validation_read_passes": 1,
            "destination_publish_copy_passes": 0,
            "quarantine_copy_passes": 0,
            "undo_sha256_verify_read_passes": 2,
            "total_cleanup_full_byte_passes": par2_read_passes + 3,
            "archive_payload_bytes": archive_payload_bytes,
            "video_payload_bytes": video_payload_bytes,
        }

        storage_peaks["disk_free_bytes_after"] = shutil.disk_usage(root).free
        storage_peaks["sampling_overhead_seconds"] = round(sampling_overhead[0], 4)
        storage_peaks["initial_input_bytes"] = initial_input_bytes
        storage_peaks["peak_space_amplification_ratio"] = (
            round(int(storage_peaks["peak_total_allocated_bytes"]) / initial_input_bytes, 3)
            if initial_input_bytes > 0
            else 0.0
        )
        storage_peaks["peak_staging_ratio_to_input"] = (
            round(int(storage_peaks["peak_staging_bytes"]) / initial_input_bytes, 3) if initial_input_bytes > 0 else 0.0
        )
        storage_peaks["peak_free_space_drop_bytes"] = max(
            0, int(storage_peaks["disk_free_bytes_before"]) - int(storage_peaks["disk_free_bytes_min"])
        )

        skipped_checks = [] if par2_cmd else ["par2_verify_and_repair (par2 binary not installed on host)"]
        fs_probe = probe_filesystem(work_dir)

        all_checks_passed = (
            bool(undo_check["undo_hashes_match"])
            and bool(undo_check["journal_integrity_ok"])
            and bool(undo_check["undo_no_unaccounted_extras"])
            and bool(undo_check["dst_empty_after_undo"])
            and bool(undo_check["second_undo_noop"])
            and bool(accounting["disposition_counts_match"])
            and bool(accounting["accounting_reconciled"])
            and bool(accounting["resume_skipped_completed_folders"])
            and bool(accounting["no_leftover_staging_dirs"])
            and preserved_intact
            and writer_held_in_run1
            and interrupted_in_run1
            and controlled_failure_observed
        )

        verification_section: dict[str, Any] = {
            "all_checks_passed": all_checks_passed,
            "undo_hashes_match": undo_check["undo_hashes_match"],
            "undo_no_unaccounted_extras": undo_check["undo_no_unaccounted_extras"],
            "journal_integrity_ok": undo_check["journal_integrity_ok"],
            "journal_integrity_issues": undo_check["journal_integrity_issues"],
            "unresolved_run_ids": undo_check["unresolved_run_ids"],
            "disposition_counts_match": accounting["disposition_counts_match"],
            "accounting_reconciled": accounting["accounting_reconciled"],
            "accounting_errors": accounting["accounting_errors"],
            "resume_skipped_completed_folders": accounting["resume_skipped_completed_folders"],
            "run1_completed_checkpoint_count": accounting["run1_completed_checkpoint_count"],
            "run2_reprocessed_completed": accounting["run2_reprocessed_completed"],
            "no_leftover_staging_dirs": accounting["no_leftover_staging_dirs"],
            "preserved_intact": preserved_intact,
            "writer_held_in_run1": writer_held_in_run1,
            "interrupted_in_run1": interrupted_in_run1,
            "controlled_failure_observed": controlled_failure_observed,
            "dst_empty_after_undo": undo_check["dst_empty_after_undo"],
            "second_undo_noop": undo_check["second_undo_noop"],
            "original_file_count": len(originals_before),
            "restored_action_count": len(restored_paths),
            "generated_artifact_count": len(generated_rel),
            "skipped_undo_count": len(skipped_paths),
            "missing_or_corrupt_originals": undo_check["missing_or_corrupt_originals"],
            "unaccounted_extra_files": undo_check["unaccounted_extra_files"],
        }

        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "workload": "e2e-cleanup",
            "generated_at": datetime.now(UTC).isoformat(),
            "duration_seconds": round(total_e2e_elapsed, 3),
            "hardware": _hardware_profile(),
            "filesystem": fs_probe.to_dict(),
            "execution": {
                "concurrency_mode": "sequential",
                "storage_class": resolved_storage_class,
                "cache_state": cache_state,
                "runs_executed": 1,
                "warmup_runs": 0,
            },
            "manifest": {
                "manifest_id": manifest_id,
                "manifest_spec_sha256": manifest_spec_sha256,
                "input_tree_sha256": input_tree_sha256,
                "initial_file_count": len(originals_before),
                "initial_input_bytes": initial_input_bytes,
            },
            "fixture": {
                "intact_archive_sets": intact_sets,
                "par2_set_mode": par2_mode,
                "preserved_non_video_files": len(preserved_before),
                "incomplete_writer_sets": 1,
                "controlled_tool_failure_sets": 1,
                "video_duration_seconds": video_duration_seconds,
                "fixture_setup_seconds": round(fixture_setup_seconds, 4),
            },
            "backends": {
                "7z": sevenz_cmd[0],
                "ffmpeg": ffmpeg_cmd[0],
                "ffprobe": ffprobe_cmd[0] if ffprobe_cmd else None,
                "par2": par2_cmd[0] if par2_cmd else None,
                "par2_mode": par2_mode,
                "par2_outcomes": par2_outcomes,
                "tool_fallbacks": [],
                "skipped_checks": skipped_checks,
                "tool_failures": tool_failures,
            },
            "stages": {k: round(v, 4) for k, v in stage_times.items()},
            "user_latency": {
                "run1_to_receipt_seconds": round(run1_to_receipt_seconds, 4),
                "run2_resume_to_settled_receipt_seconds": round(stage_times["interrupted_resume_run"], 4),
                "total_user_time_to_settled_receipt_seconds": round(cleanup_elapsed, 4),
                "undo_recovery_seconds": round(stage_times["undo_and_verify"], 4),
            },
            "wait_breakdown": {
                "tool_wait_seconds": round(total_tool_wait, 4),
                "storage_and_orchestration_seconds": round(storage_and_orchestration, 4),
                "tool_wait_share_pct": tool_share_pct,
                "storage_and_orchestration_share_pct": storage_share_pct,
                "by_tool_seconds": {k: round(v, 4) for k, v in tool_wait_by_bin.items()},
                "by_tool_invocations": tool_calls_by_bin,
            },
            "bottleneck_attribution": attribution_summary,
            "case_distribution": {
                "by_folder": case_by_folder,
                "by_category": case_by_category,
            },
            "byte_passes": byte_passes,
            "storage": storage_peaks,
            "metrics": {
                "verified_final_files": len(published_files),
                "cleanup_elapsed_seconds": round(cleanup_elapsed, 4),
                "end_to_end_elapsed_seconds": round(total_e2e_elapsed, 4),
                "verified_files_per_second": round(len(published_files) / cleanup_elapsed, 4),
                "verified_files_per_minute": round((len(published_files) / cleanup_elapsed) * 60.0, 2),
                "verified_output_mib": round(verified_output_mib, 3),
                "effective_output_mib_per_sec": round(verified_output_mib / cleanup_elapsed, 3),
                "tool_wait_seconds": round(total_tool_wait, 4),
                "storage_and_orchestration_seconds": round(storage_and_orchestration, 4),
                "tool_wait_share_pct": tool_share_pct,
                "journal_and_fsync_seconds": attribution_summary["exclusive_seconds"]["journal_and_fsync"],
                "write_activity_probe_seconds": attribution_summary["exclusive_seconds"]["write_activity_probe"],
                "peak_total_allocated_bytes": int(storage_peaks["peak_total_allocated_bytes"]),
                "peak_space_amplification_ratio": storage_peaks["peak_space_amplification_ratio"],
                "user_time_to_settled_receipt_seconds": round(cleanup_elapsed, 4),
            },
            "verification": verification_section,
            "notes": [
                "End-to-end Unpackr cleanup benchmark on disposable synthetic fixtures.",
                "Default concurrency remains sequential (1 folder/set at a time).",
                "Tool fallbacks and skipped checks are reported explicitly and never counted as throughput.",
            ],
        }
        report["decision"] = evaluate_concurrency_decision(report)
        return report
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_e2e_cleanup_suite(
    work_dir: Path | None = None,
    *,
    intact_sets: int = 4,
    video_duration_seconds: int = 12,
    runs: int = 3,
    warmup_runs: int = 0,
    storage_class: str = "auto",
    cache_state: str = "unspecified",
) -> dict[str, Any]:
    """Run multiple independent e2e-cleanup trials and emit a median + full distribution report."""
    runs = max(1, int(runs))
    warmup_runs = max(0, int(warmup_runs))
    if runs == 1 and warmup_runs == 0:
        return run_e2e_cleanup_benchmark(
            work_dir,
            intact_sets=intact_sets,
            video_duration_seconds=video_duration_seconds,
            storage_class=storage_class,
            cache_state=cache_state,
        )

    resolved_storage_class = _infer_storage_class(work_dir, storage_class)
    effective_cache = cache_state
    if effective_cache == "unspecified" and warmup_runs > 0:
        effective_cache = "warm"

    started = time.perf_counter()
    for _ in range(warmup_runs):
        run_e2e_cleanup_benchmark(
            work_dir,
            intact_sets=intact_sets,
            video_duration_seconds=video_duration_seconds,
            storage_class=resolved_storage_class,
            cache_state="cold",
        )

    trials: list[dict[str, Any]] = []
    for idx in range(runs):
        trial_cache = effective_cache
        if trial_cache == "unspecified":
            trial_cache = "cold" if idx == 0 else "warm"
        trials.append(
            run_e2e_cleanup_benchmark(
                work_dir,
                intact_sets=intact_sets,
                video_duration_seconds=video_duration_seconds,
                storage_class=resolved_storage_class,
                cache_state=trial_cache,
            )
        )

    ordered_by_elapsed = sorted(trials, key=lambda r: float(r["metrics"]["cleanup_elapsed_seconds"]))
    median_trial = ordered_by_elapsed[len(ordered_by_elapsed) // 2]
    report = json.loads(json.dumps(median_trial))
    report["generated_at"] = datetime.now(UTC).isoformat()
    report["duration_seconds"] = round(time.perf_counter() - started, 3)
    report["execution"]["runs_executed"] = runs
    report["execution"]["warmup_runs"] = warmup_runs
    report["execution"]["cache_state"] = effective_cache

    dist_specs: list[tuple[str, list[float], int]] = [
        ("cleanup_elapsed_seconds", [float(t["metrics"]["cleanup_elapsed_seconds"]) for t in trials], 4),
        ("verified_files_per_second", [float(t["metrics"]["verified_files_per_second"]) for t in trials], 4),
        ("effective_output_mib_per_sec", [float(t["metrics"]["effective_output_mib_per_sec"]) for t in trials], 3),
        ("tool_wait_share_pct", [float(t["wait_breakdown"]["tool_wait_share_pct"]) for t in trials], 2),
        (
            "storage_and_orchestration_share_pct",
            [float(t["wait_breakdown"]["storage_and_orchestration_share_pct"]) for t in trials],
            2,
        ),
        (
            "journal_and_fsync_share_pct",
            [float(t["bottleneck_attribution"]["exclusive_share_pct"]["journal_and_fsync"]) for t in trials],
            2,
        ),
        (
            "write_activity_probe_share_pct",
            [float(t["bottleneck_attribution"]["exclusive_share_pct"]["write_activity_probe"]) for t in trials],
            2,
        ),
        ("peak_total_allocated_bytes", [float(t["storage"]["peak_total_allocated_bytes"]) for t in trials], 0),
        (
            "peak_space_amplification_ratio",
            [float(t["storage"]["peak_space_amplification_ratio"]) for t in trials],
            3,
        ),
        (
            "run1_to_receipt_seconds",
            [float(t["user_latency"]["run1_to_receipt_seconds"]) for t in trials],
            4,
        ),
        (
            "run2_resume_to_settled_receipt_seconds",
            [float(t["user_latency"]["run2_resume_to_settled_receipt_seconds"]) for t in trials],
            4,
        ),
    ]
    distribution = {name: _distribution_summary(vals, digits=digits) for name, vals, digits in dist_specs}
    report["distribution"] = distribution
    report["per_run_summaries"] = [
        {
            "run_index": idx + 1,
            "cache_state": t["execution"]["cache_state"],
            "cleanup_elapsed_seconds": t["metrics"]["cleanup_elapsed_seconds"],
            "verified_files_per_second": t["metrics"]["verified_files_per_second"],
            "effective_output_mib_per_sec": t["metrics"]["effective_output_mib_per_sec"],
            "tool_wait_share_pct": t["wait_breakdown"]["tool_wait_share_pct"],
            "journal_and_fsync_share_pct": t["bottleneck_attribution"]["exclusive_share_pct"]["journal_and_fsync"],
            "write_activity_probe_share_pct": t["bottleneck_attribution"]["exclusive_share_pct"][
                "write_activity_probe"
            ],
            "peak_total_allocated_bytes": t["storage"]["peak_total_allocated_bytes"],
            "all_checks_passed": t["verification"]["all_checks_passed"],
        }
        for idx, t in enumerate(trials)
    ]

    # Populate headline metrics with medians across all trials and require EVERY trial to pass verification.
    report["metrics"]["cleanup_elapsed_seconds"] = distribution["cleanup_elapsed_seconds"]["median"]
    report["metrics"]["verified_files_per_second"] = distribution["verified_files_per_second"]["median"]
    report["metrics"]["effective_output_mib_per_sec"] = distribution["effective_output_mib_per_sec"]["median"]
    report["metrics"]["tool_wait_share_pct"] = distribution["tool_wait_share_pct"]["median"]
    report["metrics"]["peak_space_amplification_ratio"] = distribution["peak_space_amplification_ratio"]["median"]
    report["metrics"]["user_time_to_settled_receipt_seconds"] = distribution["cleanup_elapsed_seconds"]["median"]
    report["wait_breakdown"]["tool_wait_share_pct"] = distribution["tool_wait_share_pct"]["median"]
    report["wait_breakdown"]["storage_and_orchestration_share_pct"] = distribution[
        "storage_and_orchestration_share_pct"
    ]["median"]
    report["verification"]["all_checks_passed"] = all(bool(t["verification"]["all_checks_passed"]) for t in trials)
    report["verification"]["trials_passed"] = sum(1 for t in trials if t["verification"]["all_checks_passed"])
    report["verification"]["trials_total"] = len(trials)
    report["decision"] = evaluate_concurrency_decision(report)
    return report


def load_report(path: Path) -> dict[str, Any]:
    """Load a previously written benchmark JSON report."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Benchmark report must be a JSON object: {path}")
    return payload


def compare_reports(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """
    Compare two harness reports.

    Returns a structured delta suitable for PR evidence. For ``e2e-cleanup``
    reports, also validates paired comparison controls (same host, manifest,
    storage class, cache state, tools/PAR2 mode, and safety verification) and
    emits a structured concurrency decision verdict.
    """
    before_metrics = before.get("metrics") if isinstance(before.get("metrics"), dict) else {}
    after_metrics = after.get("metrics") if isinstance(after.get("metrics"), dict) else {}
    is_e2e = before.get("workload") == "e2e-cleanup" and after.get("workload") == "e2e-cleanup"

    compare_keys = _E2E_COMPARE_METRICS if is_e2e else _COMPARE_METRICS

    deltas: dict[str, Any] = {}
    for key in compare_keys:
        b_raw = before_metrics.get(key)
        a_raw = after_metrics.get(key)
        try:
            b_val = float(b_raw)  # type: ignore[arg-type]
            a_val = float(a_raw)  # type: ignore[arg-type]
        except TypeError, ValueError:
            deltas[key] = {
                "before": b_raw,
                "after": a_raw,
                "delta": None,
                "pct_change": None,
                "status": "missing",
            }
            continue
        delta = a_val - b_val
        pct = None if b_val == 0 else round((delta / b_val) * 100.0, 3)
        deltas[key] = {
            "before": b_val,
            "after": a_val,
            "delta": round(delta, 3),
            "pct_change": pct,
            "status": "ok",
        }

    before_hw = before.get("hardware") if isinstance(before.get("hardware"), dict) else {}
    after_hw = after.get("hardware") if isinstance(after.get("hardware"), dict) else {}
    host_match = (
        before_hw.get("system") == after_hw.get("system")
        and before_hw.get("machine") == after_hw.get("machine")
        and before_hw.get("python") == after_hw.get("python")
    )

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "comparison": "after_minus_before",
        "host_match": host_match,
        "before": {
            "generated_at": before.get("generated_at"),
            "hardware": before_hw,
            "disk_type": before_metrics.get("disk_type"),
        },
        "after": {
            "generated_at": after.get("generated_at"),
            "hardware": after_hw,
            "disk_type": after_metrics.get("disk_type"),
        },
        "deltas": deltas,
        "notes": [
            "Positive delta means higher after-value (usually better for throughput metrics).",
            "Compare only within the same host class and path class (local SSD vs NAS).",
            "Micro-benchmark noise can dominate small changes; prefer multi-run medians for claims.",
        ],
    }

    if is_e2e:
        b_man = before.get("manifest") if isinstance(before.get("manifest"), dict) else {}
        a_man = after.get("manifest") if isinstance(after.get("manifest"), dict) else {}
        b_exec = before.get("execution") if isinstance(before.get("execution"), dict) else {}
        a_exec = after.get("execution") if isinstance(after.get("execution"), dict) else {}
        b_back = before.get("backends") if isinstance(before.get("backends"), dict) else {}
        a_back = after.get("backends") if isinstance(after.get("backends"), dict) else {}
        b_ver = before.get("verification") if isinstance(before.get("verification"), dict) else {}
        a_ver = after.get("verification") if isinstance(after.get("verification"), dict) else {}

        manifest_match = (
            b_man.get("manifest_spec_sha256") == a_man.get("manifest_spec_sha256") if b_man or a_man else True
        )
        storage_class_match = b_exec.get("storage_class") == a_exec.get("storage_class") if b_exec or a_exec else True
        cache_state_match = b_exec.get("cache_state") == a_exec.get("cache_state") if b_exec or a_exec else True
        tools_match = (
            b_back.get("par2_mode") == a_back.get("par2_mode")
            and bool(b_back.get("skipped_checks")) == bool(a_back.get("skipped_checks"))
            if b_back or a_back
            else True
        )
        no_tool_fallbacks = not (b_back.get("tool_fallbacks") or a_back.get("tool_fallbacks"))

        def _ver_ok(ver: dict[str, Any]) -> bool:
            if not ver:
                return True
            if "all_checks_passed" in ver:
                return bool(ver["all_checks_passed"])
            return all(v is not False for k, v in ver.items() if isinstance(v, bool))

        verification_both_passed = _ver_ok(b_ver) and _ver_ok(a_ver)
        comparable = all(
            (
                host_match,
                manifest_match,
                storage_class_match,
                cache_state_match,
                tools_match,
                no_tool_fallbacks,
                verification_both_passed,
            )
        )
        result["pairing_checks"] = {
            "host_match": host_match,
            "manifest_match": manifest_match,
            "storage_class_match": storage_class_match,
            "cache_state_match": cache_state_match,
            "tools_match": tools_match,
            "no_tool_fallbacks": no_tool_fallbacks,
            "verification_both_passed": verification_both_passed,
            "comparable": comparable,
        }
        result["decision"] = evaluate_concurrency_decision(after, comparison=result)

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Unpackr micro-benchmarks and emit JSON.")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        help="Write JSON report to this path (default: stdout)",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Directory used for temporary probe files (default: cwd temp)",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("BEFORE", "AFTER"),
        type=Path,
        help="Compare two existing reports instead of running a new benchmark",
    )
    parser.add_argument(
        "--workload",
        choices=("micro", "multi-archive", "e2e-cleanup"),
        default="micro",
        help="Benchmark workload to run (default: micro)",
    )
    parser.add_argument(
        "--intact-sets",
        type=int,
        default=4,
        help="Number of intact multi-archive sets for --workload e2e-cleanup (default: 4)",
    )
    parser.add_argument(
        "--video-seconds",
        type=int,
        default=12,
        help="Synthetic video duration in seconds for --workload e2e-cleanup (default: 12)",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of measured trials for --workload e2e-cleanup (default: 1)",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=0,
        help="Number of discarded warmup trials before --runs for --workload e2e-cleanup (default: 0)",
    )
    parser.add_argument(
        "--storage-class",
        choices=_STORAGE_CLASS_CHOICES,
        default="auto",
        help="Storage class tag for --workload e2e-cleanup (default: auto)",
    )
    parser.add_argument(
        "--cache-state",
        choices=_CACHE_STATE_CHOICES,
        default="unspecified",
        help="Cold/warm cache state label for --workload e2e-cleanup (default: unspecified)",
    )
    args = parser.parse_args(argv)

    if args.compare:
        before = load_report(args.compare[0])
        after = load_report(args.compare[1])
        report: dict[str, Any] = compare_reports(before, after)
    elif args.workload == "multi-archive":
        report = run_multi_archive_benchmark(args.work_dir)
    elif args.workload == "e2e-cleanup":
        report = run_e2e_cleanup_suite(
            args.work_dir,
            intact_sets=args.intact_sets,
            video_duration_seconds=args.video_seconds,
            runs=args.runs,
            warmup_runs=args.warmup,
            storage_class=args.storage_class,
            cache_state=args.cache_state,
        )
    else:
        report = run_benchmark(args.work_dir)

    payload = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
        print(f"Wrote benchmark report to {args.output}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
