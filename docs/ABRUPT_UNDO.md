# Undo after a process exit

[Issue #83](https://github.com/blisspixel/unpackr/issues/83) asks what happens
when the interpreter disappears between two durable operations. Run from the
installed development environment with synthetic fixtures only.

    python -m pytest -q tests/test_abrupt_undo.py tests/test_journal_durability.py tests/test_abrupt_undo_compaction.py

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

On two Windows volumes all six cases recovered the originals. A completed
temporary copy can remain before publication. After publication but before
unlink, the occupied original is reported and both copies survive. Review
these paths as described in [Safety](SAFETY.md#after-an-interruption).
Native cross-device runs on macOS and Linux and network filesystems remain
unverified. No throughput, power-loss or write-cache guarantee follows.

## Compact matrix and 100-file workload

[The reduced matrix](../tests/test_abrupt_undo_compaction.py) keeps the full
reference enabled and adds one representative for each combination of
action (`hold`/`move`), durable journal state and source/destination
existence: 12 cuts, covering before preparation, prepared only, renamed,
appended and after pending removal, plus the folder checkpoint on both sides.
It runs both action orders on a tiny fixture with two moved videos and two
quarantined volumes, compares against an uninterrupted control, checks
retention on a disposable copy, and restores twice in the reopened process.
The 100-file workload (50 videos, 50 volumes, name collisions, a synthetic
repaired extra and an unfinished checkpoint) runs two representative cuts,
one in each action order including the held-out order. The schedule uses far
fewer than one tenth of the child launches an exhaustive per-file sweep
would need.

A seeded-discrepancy test verifies that missing or changed originals,
unclassified or changed generated extras, duplicate restores, a second
restore moving files, altered modified destinations and retention of
unresolved records are all rejected. The full reference matrix stays
enabled; the reduction never replaces existing coverage.

The tests still exercise movement and checkpoint APIs directly without
invoking PAR2, and count the synthetic repair output separately. Tracking
real repair outputs in the Undo report is separate follow-up work. Process
death is distinct from simulated write failures and from power loss.
