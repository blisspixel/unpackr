# Benchmarks

Unpackr treats performance work as evidence-driven. No concurrency or “make it faster” change is accepted without before/after numbers and unchanged safety regressions.

## Harness

```bash
python scripts/benchmark_harness.py
python scripts/benchmark_harness.py -o benchmarks/baseline.json
python scripts/benchmark_harness.py --compare benchmarks/before.json benchmarks/after.json
python scripts/benchmark_harness.py --compare before.json after.json -o benchmarks/delta.json
```

Output fields (schema version 1):

| Field | Meaning |
|-------|---------|
| `schema_version` | Report schema integer |
| `hardware` | OS, machine, Python, CPU count |
| `filesystem` | case sensitivity, symlink support, non-ASCII names |
| `metrics.sequential_read_mbps` | rough sequential read probe |
| `metrics.random_read_mbps` | rough random read probe |
| `metrics.cpu_score` | relative CPU micro-score |
| `metrics.default_extraction_speed_mbps` | baseline estimate from the benchmark-only `core/adaptive_policy.py` module (not used at runtime; runtime uses explicit formulas in `utils/safety.py`) |

These are **micro-benchmarks** for relative comparison on one machine, not guaranteed archive throughput.

### Compare mode

`--compare BEFORE AFTER` loads two reports and emits:

- `host_match` — whether system/machine/python match (warn when false)
- `deltas.<metric>.{before,after,delta,pct_change}` — after minus before

Use the same machine and path class (local SSD vs NAS) for claims. Small single-run deltas are noise; prefer multi-run medians for product claims.

## Published sample baselines

Checked-in samples under `benchmarks/published/` document hardware-profile shape for operators and CI readers. They are **not** SLAs.

| File | Host class | Notes |
|------|------------|-------|
| `benchmarks/published/local-windows-dev.json` | Windows 11, AMD64, Python 3.14, local SSD class | Developer workstation sample |

Regenerate:

```bash
python scripts/benchmark_harness.py -o benchmarks/published/local-windows-dev.json
```

CI (Linux, Python 3.14) runs a harness **smoke** that only checks schema shape and non-negative metrics. Smoke numbers are not SLAs and must not be compared to operator NAS results.

## Required Evidence For Performance PRs

1. Baseline JSON from the harness on the target OS.
2. After-change JSON from the same machine/path class (local SSD vs NAS called out).
3. Optional delta via `python scripts/benchmark_harness.py --compare before.json after.json`.
4. Full regression suite still green (including safety/filesystem quirk tests).
5. Safety stress matrix green: `tests/test_safety_stress_matrix.py` (delete races, validated-video invariant, resume-state concurrent marks).
6. Notes on whether the workload was CPU-bound, disk-bound, or tool-bound (`7z`/`ffmpeg`).

## Safety regression matrix (concurrency gate)

Before enabling parallel extraction, validation, or deletes, all of the following must pass:

| Risk | Coverage |
|------|----------|
| Content appears between removable check and delete | `TestDeleteRaceMatrix` |
| Symlink/junction delete refusal | `TestDeleteRaceMatrix.test_safe_delete_refuses_symlink_root` |
| Validated video never deleted | `TestInvariantStressMatrix` |
| Resume state survives multi-writer access without crash | `TestRunStateConcurrencyMatrix` |
| Threaded probe + late file injection | `TestHandlerStressMatrix` |

Current product code remains **sequential by design**. The matrix documents fail-closed behavior under race-like conditions; it does not authorize concurrency.

## Interpreting Results

- Large sequential/random gaps usually mean HDD or contended NAS.
- Very high sequential rates on CI often reflect tmpfs and should not be compared to operator NAS numbers.
- CPU score is relative; compare only within the same host class.

## What Is Intentionally Deferred

Parallel extraction/validation remains deferred until:

1. This harness is the default evidence path in CI/docs (done, including `--workload multi-archive` and `--workload e2e-cleanup`).
2. A safety regression matrix for concurrent deletes/moves exists (done: `tests/test_safety_stress_matrix.py`).
3. At least one real multi-archive operator workload demonstrates a dominant CPU/tool bottleneck (`tool_wait_share_pct >= 70%` across multi-run medians on non-contended storage) justifying a bounded 2-set independent prep prototype without regressing safety invariants or storage headroom.

Until then, reliability beats speculative parallelism.

## End-To-End Multi-Archive Cleanup Baseline (Issue #81)

Run the full pipeline benchmark on disposable local SSD storage:

```bash
python scripts/benchmark_harness.py --workload e2e-cleanup
python scripts/benchmark_harness.py --workload e2e-cleanup --intact-sets 4 --video-seconds 15 --runs 3 --warmup 1 --storage-class local-ssd -o benchmarks/e2e.json
python scripts/benchmark_harness.py --compare benchmarks/e2e-before.json benchmarks/e2e-after.json
```

Each `--workload e2e-cleanup` run exercises the real `UnpackrApp` cleanup pipeline on a disposable synthetic fixture set containing:

- `N` intact `.7z` archive sets holding valid `ffmpeg`-generated H.264 `.mkv` videos plus `.nfo` junk
- One PAR2-protected split `.7z` set (real `par2` repair when installed; otherwise explicitly recorded as `par2_mode: "unavailable_on_host"` and listed under `backends.skipped_checks` without hiding or counting skipped checks as throughput)
- One preserved non-video content folder (`track_01.mp3` + `manual.pdf`)
- One active-writer folder held open by a real write handle during Run 1 (`video_still_writing`), then closed and completed via `--resume` in Run 2 alongside a controlled mid-run cancellation checkpoint
- One controlled `7z` tool failure (header-encrypted `locked.7z` exiting code `2` during `7z l -slt -p-`)
- Stack-based exclusive bottleneck attribution (`bottleneck_attribution`) separating external subprocesses (`7z` inspect/extract, `ffmpeg` probe/validate, `par2` repair), durable `RunJournal`/`RunState`/`fsync_dir`, write-activity probes, file relocation I/O, and Python orchestration/filesystem metadata with zero double-counting (`100.0%` sum)
- Per-folder and per-category case distributions (`case_distribution`), user latency to settled receipt (`user_latency`), peak disk pressure (`peak_space_amplification_ratio`, `peak_staging_ratio_to_input`), multi-run distributions (`--runs`, `--warmup`, `--storage-class`, `--cache-state`), and strict paired `--compare` gates (`host_match`, `manifest_match`, `storage_class_match`, `cache_state_match`, `tools_match`, `no_tool_fallbacks`, `verification_both_passed`)
- Full pre-Undo journal integrity (`_journal_integrity_issues`, `run_recovery_unresolved`), resume-checkpoint non-duplication, receipt/journal accounting reconciliation, and newest-first `restore_run` Undo verifying exact pre-run SHA-256 hashes, zero unaccounted extra files, empty destination, and idempotent second Undo

### Local Windows SSD Measurements

Host profile: Windows 11 (`AMD64`, 32 logical CPUs, Python `3.15.3`, local NTFS NVMe SSD: `782.8 MiB/s` sequential read, `675.3 MiB/s` random read, CPU score `6.616`). External tools: `7-Zip 26.6`, `ffmpeg 13.2`; `par2` (`par2cmdline`) was not installed on this host (`par2_mode: "unavailable_on_host"`, `par2_read_passes: 0`, `tool_fallbacks: []`).

Warm multi-run medians (`--runs 3 --warmup 1 --storage-class local-ssd`, disposable synthetic fixtures on local SSD, not operator media or NAS):

| Workload | Verified files | Output payload | Cleanup median (min / p95 / max) | Throughput | External tools (`7z` + `ffmpeg`) | Durable journal & `fsync` | Write-activity probes | Relocation I/O | Python orch & FS meta | Peak space amp (total) |
|----------|----------------|----------------|----------------------------------|------------|----------------------------------|---------------------------|-----------------------|----------------|-----------------------|------------------------|
| `4` intact sets x `15s` (warm, 3 runs + 1 warmup) | `6` | `16.636 MiB` | `2.1016s` (`2.0556` / `2.1209` / `2.1230`) | `2.8550 files/s` (`7.916 MiB/s`) | `45.46%` (`0.9554s`) | `15.38%` (`0.3233s`, `169` calls) | `12.69%` (`0.2666s`, `73` calls) | `2.97%` (`0.0625s`) | `23.50%` (`0.4938s`) | `1.838x` (`30.45 MiB`) |
| `6` intact sets x `45s` (warm, 3 runs + 1 warmup) | `8` | `64.926 MiB` | `2.7933s` (`2.6006` / `2.7969` / `2.7973`) | `2.8639 files/s` (`23.243 MiB/s`) | `46.72%` (`1.3050s`) | `21.37%` (`0.5969s`, `275` calls) | `5.00%` (`0.1396s`, `106` calls) | `3.33%` (`0.0930s`) | `23.58%` (`0.6588s`) | `1.880x` (`121.45 MiB`) |

Detailed breakdown on the `6` intact sets x `45s` 3-run median (`3` full cleanup byte passes: `7z` archive read + `7z` staging write + `ffmpeg` demux read; `0` copy passes on same-FS staging promotion, destination rename, and quarantine rename; `2` read passes for pre/post-Undo SHA-256 verification; storage sampling overhead `0.0649s`):

- **External subprocess wait (`46.72%`, `1.3050s` across `31` calls):** `tool_ffmpeg_validate` `16.07%` (`0.4488s`, `8` calls), `tool_7z_extract` `12.81%` (`0.3579s`, `7` calls), `tool_ffmpeg_probe` `10.79%` (`0.3014s`, `8` calls), `tool_7z_inspect` `7.05%` (`0.1969s`, `8` calls), `tool_par2_repair` `0.00%` (`par2_unavailable` recorded explicitly).
- **Non-tool storage, durability, and orchestration (`53.28%`, `1.4883s`):** `python_orchestration_and_fs_meta` `23.58%` (`0.6588s`; Python process CPU `1.1406s`), `journal_and_fsync` `21.37%` (`0.5969s` across `275` durable journal/checkpoint/`fsync` calls), `write_activity_probe` `5.00%` (`0.1396s` across `106` probe/settle checks), `quarantine_cleanup_io` `2.76%` (`0.0770s`, `34` calls), `destination_publish_io` `0.57%` (`0.0160s`, `8` calls).
- **User latency to settled receipt:** Run 1 to receipt `2.3239s` + Run 2 `--resume` to settled receipt `0.4626s` = `2.7933s` total; separate Undo + SHA-256 verification `0.3276s`.
- **Per-category folder timings (`case_distribution`):** `intact_archive` (`6` folders: `0.2894s` min / `0.3049s` median / `0.3421s` max), `par2_repairable` (`0.6098s`), `incomplete_writer` (`0.1402s`, held in Run 1 then published in Run 2), `controlled_tool_failure` (`0.0924s`, `7z` exit `2` on `locked.7z`), `preserved_non_video` (`0.0000s`, SHA-256 intact).
- **Paired repeatability check (`4x15s` warm suite A vs B):** all 7 `pairing_checks` passed (`comparable = true`), elapsed delta `-0.007s` (`-0.357%`), throughput delta `+0.357%` (below the `5.0%` noise floor), `peak_space_amplification_ratio` delta `0.000`, decision verdict `keep_sequential`.
- **Verification & planted negative controls (`3/3` trials passed):** `all_checks_passed = true`, `undo_hashes_match = true`, `undo_no_unaccounted_extras = true`, `journal_integrity_ok = true`, `disposition_counts_match = true`, `accounting_reconciled = true`, `resume_skipped_completed_folders = true` (`run2_reprocessed_completed = []`), `no_leftover_staging_dirs = true`, `preserved_intact = true`, `writer_held_in_run1 = true`, `interrupted_in_run1 = true`, `controlled_failure_observed = true`, `dst_empty_after_undo = true`, `second_undo_noop = true`. Planted negative controls in `tests/test_benchmark_harness.py` (`TestPlantedNegativeControls`) prove the verifier and decision gate fail closed on 1-byte Undo corruption, unaccounted stray post-Undo files, truncated `.jsonl` / corrupt `.pending` journals, receipt/resume accounting mismatches, skipped-PAR2 unpaired comparisons, hidden tool fallbacks, sub-floor throughput noise, and peak disk-pressure regressions.

### Concurrency Decision

Sequential execution stays the default (`verdict: "keep_sequential"`) and no concurrency prototype is enabled:

- Even on a 32-thread local NVMe SSD workstation, external tool execution (`7z` + `ffmpeg`) accounts for only `45.46%` (`4x15s`) to `46.72%` (`6x45s`) of cleanup wall time. More than half (`53.28%` to `54.54%`) is spent outside subprocesses, with durable `RunJournal`/`RunState`/`fsync` calls alone rising from `15.38%` (`169` calls) to `21.37%` (`275` calls) as set count grows, alongside `write_activity` probes (`5.00%` to `12.69%`), filesystem metadata/orchestration (`23.50%` to `23.58%`), and relocation I/O (`2.97%` to `3.33%`).
- Parallelizing extraction on HDD or NAS shares would contend on shared I/O and increase peak space amplification above `1.88x` without addressing the serialized journal/`fsync` and metadata share.
- **Trigger to prototype a bounded 2-set independent prep path:** multi-run medians on a real multi-archive workload (including real `par2` repair and/or heavy compression, zero skipped checks, zero tool fallbacks) showing `tool_wait_share_pct >= 70%` on non-contended storage, with paired comparison proving `>= 5%` net useful throughput gain (`verified_files_per_second`), `<= 15%` peak space-amplification increase, and `100%` passing Undo/journal/accounting verification while keeping publication, quarantine, and `RunJournal` strictly serialized and default concurrency sequential.

## `vhealth` Incremental Verification Ledger (`v1.10.0` / `v1.11.0`)

Measured on Windows (Python `3.15.2`, `ffmpeg` on PATH) over a temporary corpus of `10` distinct-size healthy `1280x720` H.264 MKV videos (`305s`–`916s` each, `> 1000 kb/s`, `vhealth_reverify_percent=0`, `--skip-samples`):

| Mode | Checked fresh | Reused from ledger | Median wall time | Speedup |
|------|---------------|--------------------|------------------|---------|
| Full `vhealth` scan | `10` | `0` | `4.037s` | `1.0x` |
| Warm `vhealth --incremental` | `0` | `10` | `0.0152s` (`[0.0152, 0.0143, 0.0156]`) | `265.0x` |

Notes:
- Schema v2 (`v1.11.0`) adds indexed batch `json_each` lookups plus cached `duration_s` and `is_low_quality` metadata, seeding `VideoHealthChecker._probe_cache` and sharing the ledger automatically with `unpackr --vhealth`.
- By default (`vhealth_reverify_percent = 5`), `--incremental` still re-verifies up to the oldest `5%` of entries verified at least 1 hour earlier on each pass while trusting newly moved/verified files immediately.
- When multiple files fall within the `+/-10%` Strategy 2 similarity window, duration probing can still reuse `_probe_cache` values seeded from the ledger.
