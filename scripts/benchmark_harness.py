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
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import redirect_stdout, suppress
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
)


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


def _staging_bytes(source_root: Path) -> int:
    """Return total bytes currently inside any ``.unpackr-x-*`` staging directories under ``source_root``."""
    total = 0
    if not source_root.exists():
        return 0
    for root, dirs, _files in os.walk(source_root):
        for name in list(dirs):
            if name.startswith((".unpackr-x-", ".unpackr-stage-")):
                total += _dir_bytes(Path(root) / name)
    return total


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
) -> dict[str, Any]:
    """Measure the complete Unpackr multi-archive cleanup pipeline on a disposable synthetic fixture.

    Exercises real PAR2 (when installed, otherwise explicitly recorded as unavailable),
    7-Zip extraction, ffmpeg validation, destination publication, quarantine, receipt
    generation, active-writer hold + interrupted resume, controlled 7-Zip failure, and
    full Undo hash/disposition verification.
    """
    from unpackr.cli import UnpackrApp
    from unpackr.core.config import Config
    from unpackr.core.remover import QUARANTINE_DIR, list_runs, restore_run
    from unpackr.utils.run_state import RunState, default_state_path
    from unpackr.utils.run_summary import build_unpackr_run_summary, dumps_run_summary
    from unpackr.utils.safety import SubprocessSafety
    from unpackr.utils.system_check import SystemCheck
    from unpackr.version import __version__

    started_total = time.perf_counter()
    intact_sets = max(1, int(intact_sets))
    video_duration_seconds = max(11, int(video_duration_seconds))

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
    storage_peaks: dict[str, int] = {
        "peak_staging_bytes": 0,
        "peak_output_bytes": 0,
        "peak_quarantine_bytes": 0,
        "peak_source_bytes": 0,
        "peak_total_allocated_bytes": 0,
        "disk_free_bytes_before": disk_before,
        "disk_free_bytes_min": disk_before,
    }
    peak_lock = threading.Lock()

    def sample_storage() -> None:
        st_b = _staging_bytes(src)
        out_b = _dir_bytes(dst)
        q_b = _dir_bytes(src / QUARANTINE_DIR)
        src_b = _dir_bytes(src)
        total_b = src_b + out_b
        free_b = shutil.disk_usage(root).free
        with peak_lock:
            storage_peaks["peak_staging_bytes"] = max(storage_peaks["peak_staging_bytes"], st_b)
            storage_peaks["peak_output_bytes"] = max(storage_peaks["peak_output_bytes"], out_b)
            storage_peaks["peak_quarantine_bytes"] = max(storage_peaks["peak_quarantine_bytes"], q_b)
            storage_peaks["peak_source_bytes"] = max(storage_peaks["peak_source_bytes"], src_b)
            storage_peaks["peak_total_allocated_bytes"] = max(storage_peaks["peak_total_allocated_bytes"], total_b)
            storage_peaks["disk_free_bytes_min"] = min(storage_peaks["disk_free_bytes_min"], free_b)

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
        fixture_setup_seconds = time.perf_counter() - setup_t0
        sample_storage()

        # 2. Instrument real SubprocessSafety calls to separate tool wait vs storage/Python time.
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

        orig_run_timeout = SubprocessSafety.run_with_timeout
        orig_run_lines = SubprocessSafety.run_with_line_handler

        def _timed_run_timeout(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[bool, str, str, int]:
            kind = _tool_kind(cmd)
            t0 = time.perf_counter()
            res = orig_run_timeout(cmd, *args, **kwargs)
            dt = time.perf_counter() - t0
            sample_storage()
            with stage_lock:
                tool_wait_by_bin[kind] = tool_wait_by_bin.get(kind, 0.0) + dt
                tool_calls_by_bin[kind] = tool_calls_by_bin.get(kind, 0) + 1
                op_name = str(kwargs.get("operation", ""))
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
            t0 = time.perf_counter()
            res = orig_run_lines(cmd, *args, **kwargs)
            dt = time.perf_counter() - t0
            sample_storage()
            with stage_lock:
                tool_wait_by_bin[kind] = tool_wait_by_bin.get(kind, 0.0) + dt
                tool_calls_by_bin[kind] = tool_calls_by_bin.get(kind, 0) + 1
                if not res[0] or res[2] != 0:
                    tool_failures.append(
                        {
                            "tool": kind,
                            "exit_code": int(res[2]),
                            "operation": str(kwargs.get("operation", "")),
                        }
                    )
            return res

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

        def _instrument_app(app: UnpackrApp, *, interrupt_before_last: bool) -> None:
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
                sample_storage()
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
                sample_storage()
                with stage_lock:
                    stage_times["archive_extract"] += dt
                return res

            def _wrap_check_vid(*args: Any, **kwargs: Any) -> Any:
                t0 = time.perf_counter()
                res = orig_check_vid(*args, **kwargs)
                dt = time.perf_counter() - t0
                sample_storage()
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
                        res = orig_remove(*r_args, **r_kwargs)
                        dt = time.perf_counter() - t0
                        sample_storage()
                        with stage_lock:
                            stage_times["quarantine_cleanup"] += dt
                        return res

                    remover.remove = _wrap_remove  # type: ignore[method-assign]

            def _wrap_process_folder(folder: Path, destination_dir: Path, current: int, total: int) -> int:
                moved = orig_process_folder(folder, destination_dir, current, total)
                sample_storage()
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

        SubprocessSafety.run_with_timeout = staticmethod(_timed_run_timeout)  # type: ignore[assignment]
        SubprocessSafety.run_with_line_handler = staticmethod(_timed_run_lines)  # type: ignore[assignment]
        try:
            # 3. Run 1: active writer held open + controlled mid-run interruption before last folder.
            cleanup_t0 = time.perf_counter()
            run1_receipt: dict[str, Any]
            run2_receipt: dict[str, Any]

            with redirect_stdout(io.StringIO()):
                with open(writer_video, "r+b") as _active_writer_handle:
                    app1 = UnpackrApp(Config(cfg_path))
                    app1.plain_progress = True
                    app1.destination_dir = dst
                    app1.run_state = RunState.load(default_state_path(src))
                    app1.run_state.configure(src, dst)
                    _instrument_app(app1, interrupt_before_last=True)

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
                    sample_storage()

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
                _instrument_app(app2, interrupt_before_last=False)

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
                cleanup_elapsed = max(1e-6, time.perf_counter() - cleanup_t0)
                sample_storage()
        finally:
            SubprocessSafety.run_with_timeout = orig_run_timeout  # type: ignore[assignment]
            SubprocessSafety.run_with_line_handler = orig_run_lines  # type: ignore[assignment]

        # 5. Verify final output, preserved files, and disposition counts BEFORE Undo.
        published_files = sorted(p.name for p in dst.iterdir() if p.is_file())
        verified_output_bytes = sum(p.stat().st_size for p in dst.iterdir() if p.is_file())
        preserved_after_cleanup = _tree_hashes(preserved_folder, ignore_internal=False)
        preserved_intact = preserved_after_cleanup == preserved_before

        total_videos_moved = int(run1_receipt["counts"]["videos_moved"]) + int(run2_receipt["counts"]["videos_moved"])
        total_rars_extracted = int(run1_receipt["counts"]["rars_extracted"]) + int(
            run2_receipt["counts"]["rars_extracted"]
        )
        all_damaged = list(run1_receipt.get("damaged", [])) + list(run2_receipt.get("damaged", []))
        controlled_failure_observed = any("locked.7z" in d for d in all_damaged) and any(
            f["tool"] == "7z" and f["exit_code"] != 0 for f in tool_failures
        )
        disposition_counts_match = (
            published_files == sorted(expected_final_videos)
            and total_videos_moved == len(expected_final_videos)
            and total_rars_extracted == intact_sets + 1
            and preserved_intact
            and writer_held_in_run1
            and interrupted_in_run1
            and controlled_failure_observed
        )

        # 6. Undo newest-first across all runs and verify every original file hash agrees.
        undo_t0 = time.perf_counter()
        restored_paths: list[str] = []
        skipped_paths: list[str] = []
        for info in list_runs(src):
            res = restore_run(src, info.run_id)
            restored_paths.extend(res.restored)
            skipped_paths.extend(res.skipped)
        # Second Undo must be a no-op.
        second_restored: list[str] = []
        for info in list_runs(src):
            second_restored.extend(restore_run(src, info.run_id).restored)

        restored_hashes = _tree_hashes(src, ignore_internal=True)
        dst_empty_after_undo = list(dst.iterdir()) == []
        # All original pre-run files must match exact size and SHA-256 after Undo.
        undo_hashes_match = (
            {key: restored_hashes.get(key) for key in originals_before} == originals_before
            and dst_empty_after_undo
            and second_restored == []
        )
        stage_times["undo_and_verify"] = time.perf_counter() - undo_t0
        sample_storage()

        # 7. Compute byte passes, wait breakdown, and throughput metrics.
        total_tool_wait = sum(tool_wait_by_bin.values())
        storage_and_orchestration = max(0.0, cleanup_elapsed - total_tool_wait)
        tool_share_pct = round((total_tool_wait / cleanup_elapsed) * 100.0, 2)
        storage_share_pct = round((storage_and_orchestration / cleanup_elapsed) * 100.0, 2)
        verified_output_mib = verified_output_bytes / (1024 * 1024)
        total_e2e_elapsed = time.perf_counter() - started_total

        par2_read_passes = 2 if par2_mode == "real_repair" else 0
        # Full payload byte passes during cleanup:
        # 1) PAR2 verify+repair read passes on PAR2 set (0 when par2 unavailable)
        # 2) 7z extraction read pass over archive bytes + 1 staging write pass (promotion is rename = 0 copies)
        # 3) ffmpeg full demux read pass over every verified video
        # 4) same-FS destination move (0 copy passes) + same-FS quarantine (0 copy passes)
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

        skipped_checks = [] if par2_cmd else ["par2_verify_and_repair (par2 binary not installed on host)"]
        fs_probe = probe_filesystem(work_dir)

        return {
            "schema_version": SCHEMA_VERSION,
            "workload": "e2e-cleanup",
            "generated_at": datetime.now(UTC).isoformat(),
            "duration_seconds": round(total_e2e_elapsed, 3),
            "hardware": _hardware_profile(),
            "filesystem": fs_probe.to_dict(),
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
            "wait_breakdown": {
                "tool_wait_seconds": round(total_tool_wait, 4),
                "storage_and_orchestration_seconds": round(storage_and_orchestration, 4),
                "tool_wait_share_pct": tool_share_pct,
                "storage_and_orchestration_share_pct": storage_share_pct,
                "by_tool_seconds": {k: round(v, 4) for k, v in tool_wait_by_bin.items()},
                "by_tool_invocations": tool_calls_by_bin,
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
                "peak_total_allocated_bytes": storage_peaks["peak_total_allocated_bytes"],
            },
            "verification": {
                "undo_hashes_match": undo_hashes_match,
                "disposition_counts_match": disposition_counts_match,
                "preserved_intact": preserved_intact,
                "writer_held_in_run1": writer_held_in_run1,
                "interrupted_in_run1": interrupted_in_run1,
                "controlled_failure_observed": controlled_failure_observed,
                "dst_empty_after_undo": dst_empty_after_undo,
                "second_undo_noop": second_restored == [],
                "original_file_count": len(originals_before),
                "restored_action_count": len(restored_paths),
                "skipped_undo_count": len(skipped_paths),
            },
            "notes": [
                "End-to-end Unpackr cleanup benchmark on disposable synthetic fixtures.",
                "Default concurrency remains sequential (1 folder/set at a time).",
                "Tool fallbacks and skipped checks are reported explicitly and never counted as throughput.",
            ],
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def load_report(path: Path) -> dict[str, Any]:
    """Load a previously written benchmark JSON report."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Benchmark report must be a JSON object: {path}")
    return payload


def compare_reports(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """
    Compare two harness reports.

    Returns a structured delta suitable for PR evidence. Does not invent
    pass/fail thresholds for micro-benchmark noise; callers interpret deltas.
    """
    before_metrics = before.get("metrics") if isinstance(before.get("metrics"), dict) else {}
    after_metrics = after.get("metrics") if isinstance(after.get("metrics"), dict) else {}

    compare_keys = (
        _E2E_COMPARE_METRICS
        if before.get("workload") == "e2e-cleanup" and after.get("workload") == "e2e-cleanup"
        else _COMPARE_METRICS
    )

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

    return {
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
    args = parser.parse_args(argv)

    if args.compare:
        before = load_report(args.compare[0])
        after = load_report(args.compare[1])
        report: dict[str, Any] = compare_reports(before, after)
    elif args.workload == "multi-archive":
        report = run_multi_archive_benchmark(args.work_dir)
    elif args.workload == "e2e-cleanup":
        report = run_e2e_cleanup_benchmark(
            args.work_dir,
            intact_sets=args.intact_sets,
            video_duration_seconds=args.video_seconds,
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
