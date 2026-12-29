# Roadmap

Unpackr turns a messy downloads folder into a clean one: it keeps the good content and deletes the rest. This roadmap is reliability-first: never lose the good file, then correctness, cross-platform parity, observability, then performance.

## Version Focus

- Current line: `1.11.x` (latest: `1.11.4`, December 2026) with first-class **Windows, Linux, and macOS**, Python `3.14` to `3.15`
- Primary objective: delete the junk decisively, never the good file, and make every removal reversible and explained

## Undo after process exit

The [isolated crash tests](docs/ABRUPT_UNDO.md) keep the full 18-cut x 2-order reference matrix enabled alongside a compact 100-file repeated-workload schedule grouped by `(operation, durable_journal_state, source_dest_existence)` (`45` child launches vs `2,409` exhaustive, `53.53x` fewer), a held-out interleaved order (`move,hold,move,hold`), a 9-fault seeded discrepancy gate (`0` missed; lossy reductions rejected), separate generated-file reporting in `RestoreResult.generated` / `unpackr restore`, and `ArchiveProcessor` PAR2 repair-output tracking ([#83](https://github.com/blisspixel/unpackr/issues/83)). Native cross-device runs on macOS, Linux, and network filesystems, as well as power-loss/write-cache guarantees, remain explicitly outside user-space process-exit verification.

## Quality Baseline

- CI quality gate is `80%` coverage minimum.
- The full regression suite must pass before merge.
- Dependency/version policy is enforced by `unpackr-doctor` and runtime preflight.
- Installed CLI entry points and documented path flags are covered by regression and CI smoke tests.
- Python support floor is `3.14+` (CI matrix includes `3.14` and `3.15`).
- Active documentation stays under `docs/`; superseded content belongs in `docs/archive/`.
- Platform policy lives in `src/unpackr/utils/platform_support.py` rather than ad-hoc `sys.platform` checks.
- Windows real-tool CI is a required job: 7-Zip, PAR2 and ffmpeg are installed, and a skip because one of those tools is missing fails the run.

## Guiding Principles

- Deleting junk is the job. Safeguards protect the good content (videos, music, photos, documents, a release that could still be repaired), not the junk.
- When the content might be good and Unpackr cannot tell, keep it and say why (fail closed on the good file).
- Unpackr is run by hand, when you are ready to clean; it is not meant to run on a schedule. Running it means "clean now".
- Every removal is reversible by default (quarantine) and explained (reason codes, `--json`, the summary screen).
- Ship measurable reliability gains each iteration.
- Prefer explicit policy over implicit behavior.
- Prefer PATH-resolved tools first; platform-specific absolute paths are fallbacks only.
- Windows remains a first-class target; Linux and macOS must reach the same safety bar, not a degraded subset.

## Research Summary (Cross-Platform)

Unpackr is already mostly portable:

| Layer | Status | Notes |
|-------|--------|-------|
| Python orchestration | Portable | `pathlib`, list-form subprocess, config/JSON |
| External tools | Portable | `7z` / `7zz`, `par2`, `ffmpeg` via package managers |
| Safety invariants | Portable | path containment, symlink refusal, dry-run parity |
| Process lock handling | Portable core | `psutil` open-file checks work on POSIX |
| Force-delete fallback | Was Windows-only | PowerShell path; POSIX now uses guarded `rmtree` |
| Defaults / docs / CI | Were Windows-centric | PATH-first defaults + expanded non-Windows CI |

Main historical friction was product framing and defaults (Windows paths, PowerShell-only fallbacks, doctor process checks skipped on non-Windows, Linux/macOS CI limited to smoke tests)—not an architectural hard block.

## Milestones

### Done: Cross-Platform Foundations (`1.4.0`)

Goal: make Linux and macOS supported platforms with the same safety contract as Windows.

Status:
- Complete in `1.4.0` (platform helpers, PATH-first tools, multi-OS docs/CI).

### Done: Cross-Platform Parity Hardening (`1.4.x`)

Goal: make Linux/macOS behavior as boringly reliable as Windows for real operator workloads.

Status:
- Complete in `1.4.0` (full Linux suite, expanded macOS suite, real-tool checks, POSIX launchers, filesystem quirk policy/docs).

### Done: Observability And Automation

Goal: make runtime behavior machine-verifiable in CI and local scripts.

Acceptance criteria:
- CI can block on doctor output and explicit issue counts.
- Exit semantics are documented and covered by tests.
- Structured outputs include timestamps, status, and actionable remediation hints.

Status:
- Complete for 1.4.x automation contracts: doctor JSON + CI gate; unpackr `--json`; `docs/EXIT_CODES.md`. Optional follow-up: per-folder structured event streams.

### Done: Correctness And Recovery Hardening

Goal: reduce false positives/false negatives in processing decisions.

Acceptance criteria:
- Interrupted runs are resumable without duplicate moves or unsafe deletes.
- Archive/video decision paths are reproducibly testable.
- Preservation heuristics have documented limits and examples.

Status:
- Complete for 1.4.x correctness contracts: `--resume` + `.unpackr-state.json`; `docs/PRESERVATION.md`; pre-scan inclusive thresholds (`tests/test_preservation_thresholds.py`); archive/video decision matrices (`tests/test_decision_matrix.py`); deletion-guard alignment.

### Done: Performance With Evidence (foundation)

Goal: improve throughput without regressing safety.

Acceptance criteria:
- Benchmark results published with hardware profile details.
- Performance changes must include before/after evidence.
- No safety invariant regressions in stress tests.

Status:
- Complete for evidence infrastructure: harness schema v1 + `--compare` + `--workload multi-archive` + `--workload e2e-cleanup` (#81, including exclusive bottleneck attribution, multi-run distributions, paired comparison gates, and planted Undo/journal/accounting negative controls); published sample baseline (`benchmarks/published/`); safety stress matrix (`tests/test_safety_stress_matrix.py`); resume-state merge-safe multi-writer hardening. Local Windows NVMe SSD warm 3-run end-to-end cleanup medians (`4` intact sets x `15s`: `2.1016s`, `2.8550 files/s`, `45.46%` tools vs `15.38%` journal/`fsync` + `12.69%` writer probes + `23.50%` orchestration/FS meta + `2.97%` relocation I/O; `6` intact sets x `45s`: `2.7933s`, `2.8639 files/s`, `46.72%` tools vs `21.37%` journal/`fsync` + `5.00%` writer probes + `23.58%` orchestration/FS meta + `3.33%` relocation I/O) show durable journaling, probes, and storage metadata dominate over tool CPU. **Concurrency remains deferred** with sequential execution as default unless a real multi-archive workload (with real `par2` repair) shows `tool_wait_share_pct >= 70%` on non-contended storage.

### Done: Clean Downloads, Safely (`1.5.0`)

Goal: make Unpackr the tool you point at a downloads folder and trust: decisive about junk, careful with the good file.

Status:
- Complete in `1.5.0`: reversible removals (quarantine, trash, `unpackr restore`); a decision for every file in `--json`/`--report`; previews, truncated videos and incomplete archive sets handled correctly; bait, junk, samples and unfinished downloads screened; output layouts and name deobfuscation; unattended mode with a systemd user service; PAR2 that repairs obfuscated posts and never removes unextracted volumes; dry-run/live parity; strict typing (`mypy --strict`, Pyright strict) on Python 3.12 to 3.15.

### Done: Manual Only (`1.6.0`)

- The timer/service mode is gone: one rule for every run, "clean now". Removed `unpackr service`, `--unattended`, `--notify`, `settle_minutes` and `notify`.

### Done: Windows Real-Tool Gate (`1.7.0`)

- The Windows Quality job installs 7-Zip, PAR2 (animetosho par2cmdline-turbo 1.5.0) and ffmpeg, then runs the repair, restore, and video checks with those tools. A skip because one of them is missing fails the job. A skip that belongs to another platform does not.

### Done: Integrity, Recovery, and Verified Updates (`1.8.0`)

- Size-scaled video read and PAR2 repair timeouts, AVI RIFF header truncation detection, staged archive extraction with unpacked-size disk prechecks, and path-stripped 7-Zip failure classification.
- Safe `vhealth` execution order (health before byte-exact SHA-256 duplicates, quarantine by default, evidence-based sample checks).
- Durable `--resume` semantics (dry-run never clears live checkpoints; held/errored folders are revisited on resume) and release cleanup fixes (subtree image totals, multi-disc preservation, uniform-unit sample ranking).
- Binary IEC byte formatting (`KiB`/`MiB`/`GiB`), quarantine-accurate receipts, UTC run IDs with collision suffixes, and on-demand `unpackr update [--check]` against checksummed, provenance-attested GitHub Releases.

### Done: Python 3.14 Modernization And Hot-Path Performance (`1.9.0`)

- Raised the Python support floor to `3.14+` (`3.14` and `3.15`) and adopted Python 3.14 language and stdlib features across `src/unpackr`.
- Replaced hot-path tree walks with iterative `os.scandir`, single-`lstat` symlink detection, and C-accelerated `hashlib.file_digest` hashing in `vhealth` and `unpackr update`.

### Done: Paused-Writer Archive And Mutation-Boundary Protection (`1.9.1`)

- Redesigned `write_activity.py` around explicit three-state writer probes (`active`, `no_writer`, `unknown`) with Windows `CreateFileW`, Linux `/proc` fd/fdinfo scanning, and batched POSIX `psutil` scanning; removed the stale-mtime bypass so paused writers with old modification times are never treated as settled.
- Wired batched write-activity preflight and mutation-boundary rechecks across archive extraction, archive volume deletion, broken-set cleanup, sample-video removal, and video moves/deletes (`archive_still_writing` and `video_still_writing`).
- Removed the Windows `psutil.process_iter()` fallback in `FileHandler.wait_for_file_release()`.

### Done: Durability, Positive Evidence, Supervision, PAR2 Index, And Incremental `vhealth` (`1.10.0`)

- Added directory `fsync` + atomic `EXDEV` temp-copy durability (`RunJournal`, `Remover`, `RunState`, `ErrorRecovery.safe_move`) and removed the hardcoded `< 1` MiB rejection cap on valid small videos (#67, #73, #74).
- Added Invariant I11 positive damage evidence (`ToolEvidence`), `par2` exit 4 hold classification, and filename-safe diagnostic sanitization (#69).
- Added process-group / Windows Job Object subprocess supervision, `tool_stall_seconds` progress monitoring, and immediate first-`Ctrl+C` helper termination (#70).
- Added pure-Python PAR 2.0 index + `.sfv` parsing (`par2_index.py`) for missing final volume detection, 16 KiB MD5 obfuscated rename matching, dry-run `par2_repair_expected` parity, and per-set candidate narrowing (#68, #71).
- Added opt-in SQLite verification ledger (`vhealth --incremental`, `--recheck`, `vhealth_reverify_percent`) and `(st_dev, st_ino)` hardlink deduplication exclusion (#72).

### Done: Security Hardening, Performance, Operator UX, And CI Parity (`1.11.0`)

- **Security & preflight hardening:** archive separator-bypass guard, case-insensitive symlink rejection, zip-bomb entry/ratio limits (`max_archive_entries`, `max_decompression_ratio`), `kernel32` UTF-8 setup (no CWD `chcp`), `safe_which` lookups, bounded header-only updater metadata parsing & ZIP symlink refusal, fail-closed `validate_path` and `RunLock` (`restore`/`purge` locking), Windows UNC/network/removable trash refusal & POSIX home-trash checks, and ancestor-symlink / `O(1)` quarantine conflict guards in `Remover`.
- **Reliability & safety:** SQLite busy/lock vs corruption handling and `-wal`/`-shm` symlink checks, `ffmpeg` `AV_NOPTS_VALUE`/`Duration: N/A` and path-stripped error handling, PAR2 non-recovery/size filtering and post-repair re-screening, `FILE_SHARE_READ` + long-path write-activity probing, and `LoopSafety` held volume reporting (`archive_loop_limit`).
- **Performance & benchmarks:** `VerificationLedger` v2 (`duration_s`, `is_low_quality`, indexed `json_each` batch lookups), single-probe `vhealth` metadata cache, shared ledger across `unpackr --vhealth`, pre-scan dedup, and `benchmark_harness.py --workload multi-archive`.
- **Operator UX & CI parity:** `unpackr purge` (sparing unresolved recovery runs), `unpackr runs --limit`/`--run-id`/`[incomplete recovery]`, `unpackr-doctor --destination` & unknown config key warnings, `output_layout` placeholder validation, enriched `vhealth --json`, accurate `DryRunPlan` freed-space reporting, PEP 639 packaging, full macOS CI + Windows `mypy`/`pyright`, and clean-venv wheel install smoke tests.

### Next

- Qualify [authenticated wheel updates](docs/UPDATE_POLICY.md) on offline fixtures before enabling any new trust policy (#80).

- Concurrency stays deferred: end-to-end multi-archive cleanup 3-run warm medians (#81, see `docs/BENCHMARKS.md`) show `45.5%` to `46.7%` external tool wait vs `53.3%` to `54.5%` durable journaling/`fsync`, write-activity probes, relocation I/O, and orchestration on local SSD, keeping sequential execution as the default.

## Cross-Platform Implementation Plan

### Phase A — Foundations
1. Introduce `utils/platform_support.py` for OS detection, tool candidates, process helpers, force-delete.
2. Route `SystemCheck`, `doctor`, and `FileHandler` through those helpers.
3. Make default `tool_paths` PATH-first and multi-OS aware.
4. Expand Linux CI beyond smoke tests.
5. Rewrite product docs to stop saying “Windows-only.”

Status: done.

### Phase B — Parity
1. Run the full suite on Linux CI; widen macOS coverage.
2. Add package-manager install docs and doctor remediation text per OS.
3. Validate real archive extraction/video health on non-Windows runners when tools are present.
4. Add POSIX launcher scripts and packaging notes.

Status: done in `1.4.0`.

### Phase C — Exceptional polish
1. Filesystem quirk matrix and tests (case sensitivity, symlink farms, non-ASCII paths).
2. Permission model notes for multi-user NAS layouts.
3. Optional SELinux/AppArmor troubleshooting notes if operators hit confinement issues.
4. Benchmark evidence per OS before any concurrency work.

Status: done in `1.4.0` (`utils/filesystem_policy.py`, doctor FS probe, `docs/PLATFORMS.md`, `docs/BENCHMARKS.md`, `scripts/benchmark_harness.py`).

## Release Discipline

- Every change touching deletion/move logic requires tests.
- Every packaging or CLI contract change requires an installed-command or argument-parser regression test.
- Docs updates are mandatory for behavior changes.
- Changelog entries must state user-visible impact and migration notes.
- Platform-behavior changes require tests that exercise both Windows and POSIX code paths (via real OS or monkeypatched helpers).

## References

- [Docs Index](docs/README.md)
- [Safety](docs/SAFETY.md)
- [Doctor JSON](docs/DOCTOR_JSON.md)
- [Technical Notes](docs/TECHNICAL.md)
- [Changelog](docs/CHANGELOG.md)
