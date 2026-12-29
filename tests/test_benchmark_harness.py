"""Regression checks for the micro-benchmark harness."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS_PATH = ROOT / "scripts" / "benchmark_harness.py"
SPEC = importlib.util.spec_from_file_location("unpackr_benchmark_harness", HARNESS_PATH)
assert SPEC and SPEC.loader
harness = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = harness
SPEC.loader.exec_module(harness)

SEVENZ = shutil.which("7zz") or shutil.which("7z")
FFMPEG = shutil.which("ffmpeg")


def test_run_benchmark_emits_required_sections(tmp_path):
    report = harness.run_benchmark(tmp_path)
    assert report["schema_version"] == harness.SCHEMA_VERSION
    assert "hardware" in report
    assert "filesystem" in report
    assert "metrics" in report
    assert report["hardware"]["platform"]
    assert report["metrics"]["sequential_read_mbps"] >= 0
    assert report["metrics"]["cpu_score"] > 0


def test_benchmark_cli_writes_json(tmp_path, monkeypatch):
    out = tmp_path / "bench.json"
    monkeypatch.setattr(
        harness,
        "run_benchmark",
        lambda work_dir=None: {
            "schema_version": 1,
            "generated_at": "now",
            "duration_seconds": 0.1,
            "hardware": {"platform": "test"},
            "filesystem": {"case_sensitive": True},
            "metrics": {"sequential_read_mbps": 1.0, "cpu_score": 1.0},
            "notes": [],
        },
    )
    assert harness.main(["--output", str(out), "--work-dir", str(tmp_path)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["hardware"]["platform"] == "test"


def test_compare_reports_emits_deltas():
    before = {
        "generated_at": "t0",
        "hardware": {"system": "Windows", "machine": "AMD64", "python": "3.14.5"},
        "metrics": {
            "disk_type": "SSD",
            "sequential_read_mbps": 100.0,
            "random_read_mbps": 50.0,
            "cpu_score": 5.0,
            "default_extraction_speed_mbps": 40.0,
            "default_video_decode_fps": 80.0,
        },
    }
    after = {
        "generated_at": "t1",
        "hardware": {"system": "Windows", "machine": "AMD64", "python": "3.14.5"},
        "metrics": {
            "disk_type": "SSD",
            "sequential_read_mbps": 120.0,
            "random_read_mbps": 45.0,
            "cpu_score": 5.0,
            "default_extraction_speed_mbps": 40.0,
            "default_video_decode_fps": 80.0,
        },
    }
    delta = harness.compare_reports(before, after)
    assert delta["host_match"] is True
    assert delta["deltas"]["sequential_read_mbps"]["delta"] == 20.0
    assert delta["deltas"]["random_read_mbps"]["pct_change"] == -10.0


def test_compare_cli_writes_delta(tmp_path):
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    out = tmp_path / "delta.json"
    sample = {
        "generated_at": "t0",
        "hardware": {"system": "Linux", "machine": "x86_64", "python": "3.12.0"},
        "metrics": {
            "sequential_read_mbps": 10.0,
            "random_read_mbps": 5.0,
            "cpu_score": 1.0,
            "default_extraction_speed_mbps": 1.0,
            "default_video_decode_fps": 1.0,
        },
    }
    before_path.write_text(json.dumps(sample), encoding="utf-8")
    sample["metrics"]["sequential_read_mbps"] = 20.0
    after_path.write_text(json.dumps(sample), encoding="utf-8")

    assert harness.main(["--compare", str(before_path), str(after_path), "-o", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["deltas"]["sequential_read_mbps"]["delta"] == 10.0


def test_published_baseline_shape():
    published = ROOT / "benchmarks" / "published" / "local-windows-dev.json"
    assert published.is_file()
    payload = json.loads(published.read_text(encoding="utf-8"))
    assert "hardware" in payload
    assert "metrics" in payload
    assert payload["hardware"]["system"]
    assert "sequential_read_mbps" in payload["metrics"]


def test_run_benchmark_cleans_cache_and_uses_work_dir(tmp_path):
    before_temp = set(tmp_path.iterdir())
    report = harness.run_benchmark(tmp_path)
    assert report["schema_version"] == harness.SCHEMA_VERSION
    assert not (tmp_path / ".unpackr-benchmark-cache.json").exists()
    assert set(tmp_path.iterdir()) == before_temp


def test_multi_archive_workload_cli(tmp_path):
    out = tmp_path / "multi.json"
    rc = harness.main(["--workload", "multi-archive", "--work-dir", str(tmp_path), "-o", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["workload"] == "multi-archive"
    assert data["metrics"]["archive_count"] == 8
    assert data["metrics"]["archives_per_second"] > 0
    assert data["metrics"]["throughput_mib_per_sec"] > 0
    assert not list(tmp_path.glob("unpackr-bench-multi-*"))


def test_e2e_cleanup_refuses_missing_required_tools(tmp_path, monkeypatch):
    from unpackr.utils.system_check import SystemCheck

    monkeypatch.setattr(SystemCheck, "get_tool_command", lambda _self, _tool: [])
    with pytest.raises(RuntimeError, match="refusing to substitute fakes"):
        harness.run_e2e_cleanup_benchmark(tmp_path, intact_sets=1, video_duration_seconds=11)


def test_compare_reports_supports_e2e_cleanup_metrics():
    before = {
        "workload": "e2e-cleanup",
        "generated_at": "t0",
        "hardware": {"system": "Windows", "machine": "AMD64", "python": "3.15.3"},
        "metrics": {
            "cleanup_elapsed_seconds": 4.0,
            "verified_files_per_second": 1.5,
            "effective_output_mib_per_sec": 5.0,
            "tool_wait_seconds": 2.0,
            "storage_and_orchestration_seconds": 2.0,
            "peak_total_allocated_bytes": 32_000_000,
        },
    }
    after = {
        "workload": "e2e-cleanup",
        "generated_at": "t1",
        "hardware": {"system": "Windows", "machine": "AMD64", "python": "3.15.3"},
        "metrics": {
            "cleanup_elapsed_seconds": 3.0,
            "verified_files_per_second": 2.0,
            "effective_output_mib_per_sec": 6.5,
            "tool_wait_seconds": 1.5,
            "storage_and_orchestration_seconds": 1.5,
            "peak_total_allocated_bytes": 32_000_000,
        },
    }
    delta = harness.compare_reports(before, after)
    assert delta["host_match"] is True
    assert delta["deltas"]["cleanup_elapsed_seconds"]["delta"] == -1.0
    assert delta["deltas"]["verified_files_per_second"]["delta"] == 0.5
    assert delta["deltas"]["effective_output_mib_per_sec"]["pct_change"] == 30.0


@pytest.mark.skipif(not (SEVENZ and FFMPEG), reason="needs 7-Zip and ffmpeg")
def test_e2e_cleanup_workload_cli_end_to_end(tmp_path):
    out = tmp_path / "e2e.json"
    rc = harness.main(
        [
            "--workload",
            "e2e-cleanup",
            "--intact-sets",
            "1",
            "--video-seconds",
            "11",
            "--work-dir",
            str(tmp_path),
            "-o",
            str(out),
        ]
    )
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["workload"] == "e2e-cleanup"
    assert data["schema_version"] == harness.SCHEMA_VERSION
    assert data["backends"]["7z"]
    assert data["backends"]["ffmpeg"]
    assert data["backends"]["tool_fallbacks"] == []
    assert any(f["tool"] == "7z" and f["exit_code"] != 0 for f in data["backends"]["tool_failures"])
    if shutil.which("par2"):
        assert data["backends"]["par2_mode"] == "real_repair"
        assert data["byte_passes"]["par2_read_passes"] == 2
    else:
        assert data["backends"]["par2_mode"] == "unavailable_on_host"
        assert data["backends"]["skipped_checks"]
        assert data["byte_passes"]["par2_read_passes"] == 0

    for stage in (
        "scan_and_plan",
        "par2_repair",
        "archive_extract",
        "media_validation",
        "destination_publish",
        "quarantine_cleanup",
        "receipt_and_summary",
        "interrupted_resume_run",
        "undo_and_verify",
    ):
        assert data["stages"][stage] >= 0.0

    assert data["metrics"]["verified_final_files"] == 3
    assert data["metrics"]["verified_files_per_second"] > 0
    assert data["storage"]["peak_staging_bytes"] > 0
    assert data["storage"]["peak_output_bytes"] > 0
    assert data["storage"]["peak_quarantine_bytes"] > 0
    assert data["storage"]["disk_free_bytes_before"] > 0
    assert data["wait_breakdown"]["tool_wait_seconds"] > 0
    assert round(
        data["wait_breakdown"]["tool_wait_share_pct"]
        + data["wait_breakdown"]["storage_and_orchestration_share_pct"],
        1,
    ) == 100.0

    ver = data["verification"]
    assert ver["undo_hashes_match"] is True
    assert ver["disposition_counts_match"] is True
    assert ver["preserved_intact"] is True
    assert ver["writer_held_in_run1"] is True
    assert ver["interrupted_in_run1"] is True
    assert ver["controlled_failure_observed"] is True
    assert ver["dst_empty_after_undo"] is True
    assert ver["second_undo_noop"] is True
    assert not list(tmp_path.glob("unpackr-bench-e2e-*"))
