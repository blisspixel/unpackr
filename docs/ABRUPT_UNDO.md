# Undo after a process exit

[Issue #83](https://github.com/blisspixel/unpackr/issues/83) asks what happens
when the interpreter disappears between two durable operations. Run from the
installed development environment with synthetic fixtures only.

    python -m pytest -q tests/test_abrupt_undo.py tests/test_journal_durability.py

The [test driver](../tests/test_abrupt_undo.py) starts an isolated
[worker](../tests/abrupt_worker.py) in a fresh temporary directory. Only the
worker exits abruptly, with code 83. A per-test marker must match both
directories. No application crash flag or dependency is needed.

## Reference matrix

- For both action orders, compare an uninterrupted control with 18 exits.
  Stop immediately before and after preparing a move or quarantine record,
  renaming the file, appending the completed line, removing the prepared
  sidecar, and saving the folder checkpoint. A preexisting movie makes
  the publication choose a suffixed name.
- Reopen the run list, load the checkpoint and resume the remaining
  operations under a separate run ID. Undo newest first. Another fresh
  interpreter repeats Undo. Compare relative paths, sizes and SHA-256
  digests of the originals, including the preexisting destination.
  A synthetic repair output is counted separately. The test exercises
  the movement and checkpoint APIs directly, without invoking PAR2.
- Run retention against a disposable copy of the interrupted source.
  The copy is never restored because its journal contains absolute paths.
  Pending records survive. A move completed just before its JSONL append
  must remain discoverable after automatic quarantine cleanup.
- Also interrupt each leg of Undo, edit the published movie without
  changing its size, and remove or duplicate completed journal lines.
  Separate tests cover simulated write errors and malformed completion
  markers. The live tests do not damage a disk or simulate a power cut.

## Cross-device boundaries

Six additional cases stop immediately before and after the staged copy,
publication and source removal. By default the child injects a cross-device
rename error on one filesystem. Copying, flushing, publishing and unlinking
still use real files. To use an actual second filesystem, set
`UNPACKR_TEST_SECOND_FS` to an existing, disposable scratch parent there
and run the test below. The fixture creates its own temporary subdirectory
and verifies that the device identifiers differ.

    python -m pytest -q tests/test_abrupt_undo.py -k cross_device

On two Windows NTFS volumes (`C:` and `D:` via `UNPACKR_TEST_SECOND_FS`), all
six reference cases and all four compact cross-device batch equivalence classes
(`src_only`, `src_and_tmp`, `src_and_dst`, `dst_only`) recovered every original
hash. When `UNPACKR_TEST_SECOND_FS` is unset, the batch harness records the
`exdev_injected_single_fs` fallback explicitly. A completed temporary copy can
remain before publication. After publication but before unlink, the occupied
original is reported and both copies survive. Review these paths as described
in [Safety](SAFETY.md#after-an-interruption). Native cross-device runs on macOS
and Linux and network filesystems remain unverified. No throughput, power-loss
or write-cache guarantee follows.

## Compact 100-file schedule and reduction gate

The full 18-cut x 2-order reference matrix stays enabled. To cover larger
repeated workloads without launching thousands of child processes,
`tests/test_abrupt_undo.py` groups boundaries by the tuple
`(operation, durable_journal_state, source_dest_existence)` and selects one
representative cut per equivalence class:

| Schedule (100 files: 50 moves + 50 holds + checkpoint) | Abrupt cuts | Total cases (with control) | Child launches (3/case) | Reduction |
|--------------------------------------------------------|-------------|----------------------------|-------------------------|-----------|
| Exhaustive per-file schedule | `802` | `803` | `2,409` | `1.0x` |
| Compact equivalence-class schedule | `14` | `15` | `45` | `53.53x` (`57.29x` fewer abrupt cuts) |

Local run measurements (Windows, Python `3.15.3`, local NTFS SSD):

- All `15` live cases (`45` isolated `os._exit(83)` child launches) on the
  100-file repeated workload completed with every original file (and the
  preexisting colliding destination) hash-accounted for by size and SHA-256,
  unresolved runs spared by retention, and second Undo confirmed harmless.
- A held-out interleaved action order (`move,hold,move,hold`) exercised all
  `14` reduced abrupt-exit cuts, modified-destination preservation across
  repeated Undo, missing completion records, and duplicate journal application.
- A multi-file directory quarantine (`hold_dir`) matrix exercises atomic folder
  quarantine alongside a colliding video move across abrupt exits, retention,
  resume, and repeated Undo, verifying every nested file hash.
- A seeded discrepancy gate tests `13` real on-disk fault classes (missing
  prepare sidecar, missing completion record, duplicate application, retention
  purging unresolved runs, retention dropping a sidecar-only move before JSONL
  append, modified destination overwrite, non-idempotent second restore,
  unreported/deleted generated extra, premature checkpoint, corrupt/truncated
  JSONL purged by retention, corrupt sidecar hidden during restore, cross-device
  post-publish clobbering an occupied original, and cross-device staged `.tmp_*`
  mistaken for published output) against the exhaustive small reference
  (`hold,move` and `move,hold`), the held-out interleaved order, and the
  combined 18-class compact schedule (`14` same-device + `4` cross-device
  classes). The compact schedule detects `13/13` (`0` missed). Deliberately
  over-reduced schedules dropping either the `before-append`
  (`prepared_and_complete_sidecar`, `dst_only`) class or the cross-device
  post-publish (`src_and_dst`) class are rejected by the gate.
- Corrupt or truncated `.jsonl` lines, corrupt `.pending/*.json` sidecars, and
  symlinked journals or sidecars now cause `run_recovery_unresolved()` to fail
  closed (`True`), sparing quarantine during automatic retention and manual
  `unpackr purge`, while `restore_run()` restores all intact entries and appends
  explicit human-recovery warnings to `RestoreResult.skipped`.

## Separate generated-file reporting and PAR2 integration

- `Remover.record_generated()` records generated files (`op: "generated"`) in
  the run journal. `ArchiveProcessor.process_par2_files()` snapshots folder
  entries before invoking `par2` and automatically records newly created repair
  outputs when repair succeeds.
- `RestoreResult.generated` and `unpackr restore [--json]` report generated
  extras separately from `restored` and `skipped`, without deleting them on
  first or repeated Undo.
- When `par2` is installed on the host, `test_real_par2_repair_abrupt_undo`
  runs real `par2` creation and repair before an abrupt exit and verifies the
  reconstructed file appears in `generated`. Both `windows-real-tools` and
  Linux/macOS CI include `tests/test_abrupt_undo.py` and enforce via
  `scripts/assert_junit_executed.py` that `par2 not available on PATH` fails
  the real-tool gate rather than skipping silently. On local hosts without
  `par2`, that test skips explicitly while
  `test_par2_repair_records_generated_extras_separately_synthetic` verifies the
  `ArchiveProcessor` hook, CLI JSON/text reporting, and simulated journal
  write-failure fallback.

## Fault classes and environment limits

These tests explicitly separate three distinct failure classes:

1. **Process death:** isolated child processes terminated via `os._exit(83)`
   between durable steps (`tests/test_abrupt_undo.py`).
2. **Simulated write failures:** injected `OSError` / `RunJournal.failures` and
   truncated or malformed completion markers (`tests/test_journal_durability.py`
   and `record_generated` write-error coverage).
3. **Power loss, write-cache, and unsupported filesystems:** not simulated by
   user-space tests. Cross-device tests inject `EXDEV` on one filesystem unless
   `UNPACKR_TEST_SECOND_FS` is set to a second volume; native cross-device runs
   on macOS, Linux, and network filesystems remain unverified.
