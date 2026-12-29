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
    assert data["metrics"]["user_time_to_settled_receipt_seconds"] == data["metrics"]["cleanup_elapsed_seconds"]
    assert data["execution"]["concurrency_mode"] == "sequential"
    assert data["execution"]["runs_executed"] == 1
    assert data["manifest"]["manifest_spec_sha256"]
    assert data["manifest"]["input_tree_sha256"]
    assert data["manifest"]["initial_input_bytes"] > 0
    assert data["storage"]["peak_staging_bytes"] > 0
    assert data["storage"]["peak_output_bytes"] > 0
    assert data["storage"]["peak_quarantine_bytes"] > 0
    assert data["storage"]["disk_free_bytes_before"] > 0
    assert data["storage"]["peak_space_amplification_ratio"] >= 1.0
    assert data["storage"]["sampling_overhead_seconds"] >= 0.0
    assert data["user_latency"]["run1_to_receipt_seconds"] > 0
    assert data["user_latency"]["run2_resume_to_settled_receipt_seconds"] > 0
    assert data["wait_breakdown"]["tool_wait_seconds"] > 0
    assert round(
        data["wait_breakdown"]["tool_wait_share_pct"]
        + data["wait_breakdown"]["storage_and_orchestration_share_pct"],
        1,
    ) == 100.0

    attr = data["bottleneck_attribution"]
    assert 99.5 <= sum(attr["exclusive_share_pct"].values()) <= 100.5
    assert 99.5 <= sum(attr["grouped_share_pct"].values()) <= 100.5
    assert attr["call_counts"]["journal_and_fsync"] > 0
    assert attr["call_counts"]["write_activity_probe"] > 0
    assert attr["python_process_cpu_seconds"] >= 0.0
    assert attr["dominant_bottleneck"] in {
        "subprocess_tool_bound",
        "storage_and_durability_bound",
        "mixed_tool_and_storage",
    }

    cats = data["case_distribution"]["by_category"]
    for expected_cat in (
        "intact_archive",
        "par2_repairable",
        "preserved_non_video",
        "incomplete_writer",
        "controlled_tool_failure",
    ):
        assert expected_cat in cats
        assert cats[expected_cat]["count"] >= 1

    ver = data["verification"]
    assert ver["all_checks_passed"] is True
    assert ver["undo_hashes_match"] is True
    assert ver["undo_no_unaccounted_extras"] is True
    assert ver["journal_integrity_ok"] is True
    assert ver["disposition_counts_match"] is True
    assert ver["accounting_reconciled"] is True
    assert ver["accounting_errors"] == []
    assert ver["resume_skipped_completed_folders"] is True
    assert ver["run2_reprocessed_completed"] == []
    assert ver["no_leftover_staging_dirs"] is True
    assert ver["preserved_intact"] is True
    assert ver["writer_held_in_run1"] is True
    assert ver["interrupted_in_run1"] is True
    assert ver["controlled_failure_observed"] is True
    assert ver["dst_empty_after_undo"] is True
    assert ver["second_undo_noop"] is True

    assert data["decision"]["default_concurrency"] == "sequential"
    assert data["decision"]["verdict"] in {
        "keep_sequential",
        "eligible_for_bounded_2set_prototype",
        "inconclusive_incomplete_evidence",
    }
    assert not list(tmp_path.glob("unpackr-bench-e2e-*"))


@pytest.mark.skipif(not (SEVENZ and FFMPEG), reason="needs 7-Zip and ffmpeg")
def test_e2e_cleanup_multi_run_distribution_and_paired_compare(tmp_path):
    before_path = tmp_path / "suite_a.json"
    after_path = tmp_path / "suite_b.json"
    delta_path = tmp_path / "suite_delta.json"

    for out_path in (before_path, after_path):
        rc = harness.main(
            [
                "--workload",
                "e2e-cleanup",
                "--intact-sets",
                "1",
                "--video-seconds",
                "11",
                "--runs",
                "2",
                "--storage-class",
                "local-ssd",
                "--cache-state",
                "warm",
                "--work-dir",
                str(tmp_path),
                "-o",
                str(out_path),
            ]
        )
        assert rc == 0

    suite = json.loads(before_path.read_text(encoding="utf-8"))
    assert suite["execution"]["runs_executed"] == 2
    assert suite["execution"]["storage_class"] == "local-ssd"
    assert suite["execution"]["cache_state"] == "warm"
    assert len(suite["per_run_summaries"]) == 2
    assert suite["verification"]["trials_passed"] == 2
    assert suite["verification"]["trials_total"] == 2
    elapsed_dist = suite["distribution"]["cleanup_elapsed_seconds"]
    assert elapsed_dist["count"] == 2
    assert elapsed_dist["min"] <= elapsed_dist["median"] <= elapsed_dist["max"]

    rc_cmp = harness.main(["--compare", str(before_path), str(after_path), "-o", str(delta_path)])
    assert rc_cmp == 0
    cmp_data = json.loads(delta_path.read_text(encoding="utf-8"))
    assert cmp_data["pairing_checks"]["host_match"] is True
    assert cmp_data["pairing_checks"]["manifest_match"] is True
    assert cmp_data["pairing_checks"]["storage_class_match"] is True
    assert cmp_data["pairing_checks"]["cache_state_match"] is True
    assert cmp_data["pairing_checks"]["tools_match"] is True
    assert cmp_data["pairing_checks"]["no_tool_fallbacks"] is True
    assert cmp_data["pairing_checks"]["verification_both_passed"] is True
    assert cmp_data["pairing_checks"]["comparable"] is True
    assert cmp_data["decision"]["default_concurrency"] == "sequential"


def _sample_e2e_report(
    *,
    elapsed: float = 4.0,
    vfs: float = 1.5,
    mib_s: float = 5.0,
    tool_share: float = 43.0,
    par2_mode: str = "real_repair",
    skipped_checks: list[str] | None = None,
    tool_fallbacks: list[str] | None = None,
    all_checks_passed: bool = True,
    undo_hashes_match: bool = True,
    storage_class: str = "local-ssd",
    cache_state: str = "warm",
    manifest_hash: str = "abc123",
    space_amp: float = 1.8,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "workload": "e2e-cleanup",
        "generated_at": "2026-12-29T00:00:00+00:00",
        "hardware": {"system": "Windows", "machine": "AMD64", "python": "3.15.3"},
        "execution": {
            "concurrency_mode": "sequential",
            "storage_class": storage_class,
            "cache_state": cache_state,
            "runs_executed": 3,
            "warmup_runs": 1,
        },
        "manifest": {
            "manifest_id": "e2e-cleanup:v2:test",
            "manifest_spec_sha256": manifest_hash,
            "input_tree_sha256": "tree123",
            "initial_file_count": 22,
            "initial_input_bytes": 10_000_000,
        },
        "backends": {
            "7z": "7z",
            "ffmpeg": "ffmpeg",
            "par2": "par2" if par2_mode == "real_repair" else None,
            "par2_mode": par2_mode,
            "tool_fallbacks": list(tool_fallbacks or []),
            "skipped_checks": list(skipped_checks or []),
            "tool_failures": [],
        },
        "wait_breakdown": {
            "tool_wait_seconds": round(elapsed * (tool_share / 100.0), 4),
            "storage_and_orchestration_seconds": round(elapsed * ((100.0 - tool_share) / 100.0), 4),
            "tool_wait_share_pct": tool_share,
            "storage_and_orchestration_share_pct": round(100.0 - tool_share, 2),
        },
        "metrics": {
            "cleanup_elapsed_seconds": elapsed,
            "verified_files_per_second": vfs,
            "effective_output_mib_per_sec": mib_s,
            "tool_wait_seconds": round(elapsed * (tool_share / 100.0), 4),
            "storage_and_orchestration_seconds": round(elapsed * ((100.0 - tool_share) / 100.0), 4),
            "peak_total_allocated_bytes": int(10_000_000 * space_amp),
            "tool_wait_share_pct": tool_share,
            "journal_and_fsync_seconds": 0.3,
            "write_activity_probe_seconds": 0.2,
            "peak_space_amplification_ratio": space_amp,
            "user_time_to_settled_receipt_seconds": elapsed,
        },
        "verification": {
            "all_checks_passed": all_checks_passed,
            "undo_hashes_match": undo_hashes_match,
            "undo_no_unaccounted_extras": True,
            "journal_integrity_ok": True,
            "disposition_counts_match": True,
            "accounting_reconciled": True,
            "resume_skipped_completed_folders": True,
            "no_leftover_staging_dirs": True,
            "preserved_intact": True,
            "writer_held_in_run1": True,
            "interrupted_in_run1": True,
            "controlled_failure_observed": True,
            "dst_empty_after_undo": True,
            "second_undo_noop": True,
        },
    }


class TestPlantedNegativeControls:
    """Planted negative controls proving Undo, journal, accounting, and decision gates fail closed."""

    def test_planted_undo_byte_corruption_fails_integrity(self, tmp_path):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        original = src / "Intact.Set.01" / "archive.7z"
        original.parent.mkdir()
        original.write_bytes(b"original-payload-bytes")
        originals_before = harness._tree_hashes(src, ignore_internal=True)

        # Plant a 1-byte corruption in the restored file.
        original.write_bytes(b"original-payload-byteX")

        check = harness.inspect_journal_and_undo_integrity(
            src,
            dst,
            originals_before=originals_before,
            journal_integrity_issues=[],
            unresolved_run_ids=[],
            moved_sources_rel=[],
            generated_rel=[],
            second_restored=[],
            restored_skipped=[],
        )
        assert check["undo_hashes_match"] is False
        assert check["missing_or_corrupt_originals"] == ["Intact.Set.01/archive.7z"]

    def test_planted_undo_stray_file_leak_fails_integrity(self, tmp_path):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        original = src / "Intact.Set.01" / "archive.7z"
        original.parent.mkdir()
        original.write_bytes(b"intact-bytes")
        originals_before = harness._tree_hashes(src, ignore_internal=True)

        # Plant an unaccounted stray file left behind after Undo.
        (src / "Intact.Set.01" / "leaked_orphan.tmp").write_bytes(b"stray")

        check = harness.inspect_journal_and_undo_integrity(
            src,
            dst,
            originals_before=originals_before,
            journal_integrity_issues=[],
            unresolved_run_ids=[],
            moved_sources_rel=[],
            generated_rel=[],
            second_restored=[],
            restored_skipped=[],
        )
        assert check["undo_no_unaccounted_extras"] is False
        assert check["undo_hashes_match"] is False
        assert check["unaccounted_extra_files"] == ["Intact.Set.01/leaked_orphan.tmp"]

    def test_undo_allows_journaled_moved_and_generated_par2_outputs(self, tmp_path):
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        original = src / "Par2.Set" / "Par2.Set.7z.001"
        original.parent.mkdir()
        original.write_bytes(b"vol1")
        originals_before = harness._tree_hashes(src, ignore_internal=True)

        # Simulate reversed extracted video move + PAR2 repaired generated volume.
        (src / "Par2.Set" / "Par2.Set.mkv").write_bytes(b"video")
        (src / "Par2.Set" / "Par2.Set.7z.002").write_bytes(b"repaired-vol2")

        check = harness.inspect_journal_and_undo_integrity(
            src,
            dst,
            originals_before=originals_before,
            journal_integrity_issues=[],
            unresolved_run_ids=[],
            moved_sources_rel=["Par2.Set/Par2.Set.mkv"],
            generated_rel=["Par2.Set/Par2.Set.7z.002"],
            second_restored=[],
            restored_skipped=[],
        )
        assert check["undo_no_unaccounted_extras"] is True
        assert check["undo_hashes_match"] is True

    def test_planted_corrupt_journal_and_pending_sidecar_fail_integrity(self, tmp_path):
        from unpackr.core.remover import RUNS_DIR, _journal_integrity_issues, run_recovery_unresolved

        src = tmp_path / "src"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        (src / "a.txt").write_text("ok", encoding="utf-8")
        originals_before = harness._tree_hashes(src, ignore_internal=True)

        run_id = "20261229-120000Z"
        runs_dir = src / RUNS_DIR
        runs_dir.mkdir(parents=True)
        (runs_dir / f"{run_id}.jsonl").write_text('{"op": "moved", "truncated"\n', encoding="utf-8")
        pending_dir = runs_dir / f"{run_id}.pending"
        pending_dir.mkdir()
        (pending_dir / "act1.json").write_text("{not valid json", encoding="utf-8")

        issues = _journal_integrity_issues(src, run_id)
        unresolved = [run_id] if run_recovery_unresolved(src, run_id) else []
        check = harness.inspect_journal_and_undo_integrity(
            src,
            dst,
            originals_before=originals_before,
            journal_integrity_issues=issues,
            unresolved_run_ids=unresolved,
            moved_sources_rel=[],
            generated_rel=[],
            second_restored=[],
            restored_skipped=[],
        )
        assert check["journal_integrity_ok"] is False
        assert len(check["journal_integrity_issues"]) >= 2
        assert check["unresolved_run_ids"] == [run_id]

    def test_planted_accounting_and_resume_mismatches_fail_reconciliation(self):
        run1 = {"counts": {"videos_moved": 1, "rars_extracted": 1}, "damaged": []}
        run2 = {"counts": {"videos_moved": 1, "rars_extracted": 0}, "damaged": []}
        rec = harness.reconcile_cleanup_accounting(
            run1_receipt=run1,
            run2_receipt=run2,
            expected_final_videos=["a.mkv", "b.mkv", "c.mkv"],
            published_files=["a.mkv", "b.mkv"],
            preserved_intact=True,
            writer_held_in_run1=True,
            interrupted_in_run1=True,
            controlled_failure_observed=True,
            intact_sets=1,
            run1_completed_checkpoint_count=2,
            run2_reprocessed_completed=["/src/Intact.Set.01"],
            leftover_staging_dirs=["Intact.Set.01/.unpackr-x-stale"],
            moved_journal_count=2,
            quarantined_journal_count=0,
        )
        assert rec["accounting_reconciled"] is False
        assert rec["disposition_counts_match"] is False
        assert rec["resume_skipped_completed_folders"] is False
        assert rec["no_leftover_staging_dirs"] is False
        assert len(rec["accounting_errors"]) >= 5

    def test_planted_skipped_par2_cannot_claim_speedup_in_paired_compare(self):
        before = _sample_e2e_report(elapsed=4.0, vfs=1.5, mib_s=5.0, par2_mode="real_repair")
        after = _sample_e2e_report(
            elapsed=2.5,
            vfs=2.4,
            mib_s=8.0,
            par2_mode="unavailable_on_host",
            skipped_checks=["par2_verify_and_repair (par2 binary not installed on host)"],
        )
        cmp_out = harness.compare_reports(before, after)
        assert cmp_out["pairing_checks"]["tools_match"] is False
        assert cmp_out["pairing_checks"]["comparable"] is False
        assert cmp_out["decision"]["verdict"] == "inconclusive_incomplete_evidence"
        assert cmp_out["decision"]["default_concurrency"] == "sequential"

    def test_planted_decision_gate_rejects_fallbacks_regressions_and_low_tool_wait(self):
        storage_bound = _sample_e2e_report(tool_share=44.0, par2_mode="real_repair")
        assert harness.evaluate_concurrency_decision(storage_bound)["verdict"] == "keep_sequential"

        fallback_report = _sample_e2e_report(tool_share=82.0, tool_fallbacks=["zipfile"])
        dec_fb = harness.evaluate_concurrency_decision(fallback_report)
        assert dec_fb["verdict"] == "reject_candidate_regression"
        assert "tool_fallback_present" in dec_fb["blockers"]

        corrupt_undo = _sample_e2e_report(tool_share=82.0, all_checks_passed=False, undo_hashes_match=False)
        dec_undo = harness.evaluate_concurrency_decision(corrupt_undo)
        assert dec_undo["verdict"] == "reject_candidate_regression"
        assert any(b.startswith("verification_failed:") for b in dec_undo["blockers"])

        skipped_par2_high_tool = _sample_e2e_report(
            tool_share=78.0,
            par2_mode="unavailable_on_host",
            skipped_checks=["par2_verify_and_repair (par2 binary not installed on host)"],
        )
        assert (
            harness.evaluate_concurrency_decision(skipped_par2_high_tool)["verdict"]
            == "inconclusive_incomplete_evidence"
        )

        eligible = _sample_e2e_report(tool_share=78.0, par2_mode="real_repair", skipped_checks=[])
        dec_el = harness.evaluate_concurrency_decision(eligible)
        assert dec_el["verdict"] == "eligible_for_bounded_2set_prototype"
        assert dec_el["default_concurrency"] == "sequential"

        # Paired comparison: no useful throughput improvement -> keep_sequential.
        before = _sample_e2e_report(elapsed=3.0, vfs=2.0, mib_s=7.0, space_amp=1.8)
        slower = _sample_e2e_report(elapsed=3.2, vfs=1.875, mib_s=6.5, space_amp=1.8)
        cmp_slow = harness.compare_reports(before, slower)
        assert cmp_slow["pairing_checks"]["comparable"] is True
        assert cmp_slow["decision"]["verdict"] == "keep_sequential"

        # Paired comparison: sub-floor +1% run-to-run jitter -> keep_sequential.
        jitter = _sample_e2e_report(elapsed=2.97, vfs=2.02, mib_s=7.07, space_amp=1.8)
        cmp_jitter = harness.compare_reports(before, jitter)
        assert cmp_jitter["pairing_checks"]["comparable"] is True
        assert cmp_jitter["decision"]["verdict"] == "keep_sequential"
        assert "net_useful_throughput_did_not_improve" in cmp_jitter["decision"]["blockers"]

        # Paired comparison: faster but +40% space amplification -> reject_candidate_regression.
        bloated = _sample_e2e_report(elapsed=2.0, vfs=3.0, mib_s=10.5, space_amp=2.6)
        cmp_bloat = harness.compare_reports(before, bloated)
        assert cmp_bloat["decision"]["verdict"] == "reject_candidate_regression"
        assert "peak_disk_pressure_regressed" in cmp_bloat["decision"]["blockers"]

    def test_exclusive_attribution_tracker_no_double_counting(self):
        import time

        tracker = harness._ExclusiveAttributionTracker()
        tracker.start()
        with tracker.scope("write_activity_probe"):
            time.sleep(0.01)
            with tracker.scope("tool_ffmpeg_validate"):
                time.sleep(0.02)
        with tracker.scope("quarantine_cleanup_io"):
            time.sleep(0.01)
            with tracker.scope("journal_and_fsync"):
                time.sleep(0.02)
        tracker.stop()

        summary = tracker.build_summary()
        assert 99.5 <= sum(summary["exclusive_share_pct"].values()) <= 100.5
        assert 99.5 <= sum(summary["grouped_share_pct"].values()) <= 100.5
        assert summary["exclusive_seconds"]["tool_ffmpeg_validate"] >= 0.015
        assert summary["exclusive_seconds"]["journal_and_fsync"] >= 0.015
        assert summary["call_counts"]["tool_ffmpeg_validate"] == 1
        assert summary["call_counts"]["journal_and_fsync"] == 1
