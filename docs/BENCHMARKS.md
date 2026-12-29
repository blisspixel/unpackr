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
python scripts/benchmark_harness.py --workload e2e-cleanup --intact-sets 4 --video-seconds 15 -o benchmarks/e2e.json
python scripts/benchmark_harness.py --compare benchmarks/e2e-before.json benchmarks/e2e-after.json
```

Each `--workload e2e-cleanup` run exercises the real `UnpackrApp` cleanup pipeline on a disposable synthetic fixture set containing:

- `N` intact `.7z` archive sets holding valid `ffmpeg`-generated H.264 `.mkv` videos plus `.nfo` junk
- One PAR2-protected split `.7z` set (real `par2` repair when installed; otherwise explicitly recorded as `par2_mode: "unavailable_on_host"` and listed under `backends.skipped_checks` without hiding or counting skipped checks as throughput)
- One preserved non-video content folder (`track_01.mp3` + `manual.pdf`)
- One active-writer folder held open by a real write handle during Run 1 (`video_still_writing`), then closed and completed via `--resume` in Run 2 alongside a controlled mid-run cancellation checkpoint
- One controlled `7z` tool failure (header-encrypted `locked.7z` exiting code `2` during `7z l -slt -p-`)
- Full newest-first `restore_run` Undo verifying every original file's SHA-256 hash, disposition counts, and idempotent second Undo

### Local Windows SSD Measurements

Host profile: Windows 11 (`AMD64`, 32 logical CPUs, Python `3.15.3`, local NTFS SSD: `782.8 MiB/s` sequential read, `675.3 MiB/s` random read, CPU score `6.616`). External tools: `7-Zip 26.6`, `ffmpeg 13.2`; `par2` (`par2cmdline`) was not installed on this host (`par2_mode: "unavailable_on_host"`, `par2_read_passes: 0`, `tool_fallbacks: []`).

| Workload | Verified files | Output payload | Cleanup elapsed | Throughput | Tool wait (`7z` + `ffmpeg`) | Storage & orchestration | Peak staging / total allocated |
|----------|----------------|----------------|-----------------|------------|-----------------------------|-------------------------|--------------------------------|
| `4` intact sets x `15s` (3-run median) | `6` | `16.636 MiB` | `2.3684s` (`[2.3275, 2.5989, 2.3684]`) | `2.5333 files/s` (`7.024 MiB/s`) | `43.13%` (`[43.13, 43.12, 43.33]`) | `56.87%` | `2.77 MiB` / `30.45 MiB` |
| `6` intact sets x `45s` (single run) | `8` | `64.926 MiB` | `3.4828s` | `2.2970 files/s` (`18.642 MiB/s`) | `44.16%` (`1.5381s`: `7z 0.6367s`, `ffmpeg 0.9014s`) | `55.84%` (`1.9447s`) | `8.12 MiB` / `121.45 MiB` |

Per-stage breakdown on the `6` intact sets x `45s` run (`3` full cleanup byte passes: `7z` archive read + `7z` staging write + `ffmpeg` demux read; `0` copy passes for same-FS staging promotion, destination rename, and quarantine rename; `2` additional read passes for pre/post-Undo SHA-256 verification):

- `archive_extract`: `1.5931s` (`7z` subprocesses: `0.6367s` across `15` invocations; remainder is staging promotion, durable volume quarantine, and writer probes)
- `media_validation`: `1.0460s` (`ffmpeg` subprocesses: `0.9014s` across `16` invocations)
- `quarantine_cleanup`: `0.4488s` (durable `fsync`ed journal + quarantine moves)
- `destination_publish`: `0.1134s`
- `par2_repair`: `0.0217s` (`par2_unavailable` recorded explicitly)
- `scan_and_plan`: `0.0073s`; `receipt_and_summary`: `0.0021s`; `interrupted_resume_run`: `0.6611s` (included in cleanup total); `undo_and_verify`: `0.6303s` (separate from cleanup total)
- Verification checks: `undo_hashes_match = true`, `disposition_counts_match = true`, `preserved_intact = true`, `writer_held_in_run1 = true`, `interrupted_in_run1 = true`, `controlled_failure_observed = true` (`7z` exit `2` on `locked.7z`), `second_undo_noop = true`.

### Concurrency Decision

Sequential execution stays the default and no concurrency prototype is enabled:

- Even on a 32-thread local NVMe SSD workstation, external tool execution (`7z` + `ffmpeg`) accounts for only `43.13%` (median) to `44.16%` of cleanup wall time. More than half (`55.84%` to `56.87%`) is spent in durable `fsync`ed recovery journals, quarantine moves, staging promotion, and writer-activity checks that share the same filesystem and recovery log.
- Parallelizing extraction on HDD or NAS shares would contend on shared I/O and double peak staging space (`2x` staging footprint) without addressing the majority storage/durability share.
- **Trigger to prototype a bounded 2-set independent prep path:** multi-run medians on a real multi-archive workload (including real `par2` repair and/or heavy compression) showing `tool_wait_share_pct >= 70%` on non-contended storage, while keeping publication, quarantine, and `RunJournal` strictly serialized and default concurrency sequential.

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
