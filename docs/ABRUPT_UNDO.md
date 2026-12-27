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

On two Windows volumes all six cases recovered the originals. A completed
temporary copy can remain before publication. After publication but before
unlink, the occupied original is reported and both copies survive. Review
these paths as described in [Safety](SAFETY.md#after-an-interruption).
Native cross-device runs on macOS and Linux and network filesystems remain
unverified. No throughput, power-loss or write-cache guarantee follows.

## Remaining work

These are exhaustive boundaries for a small fixture. A 100-file reduction
experiment must compare a smaller schedule against both original orders,
including a new held-out order, missing completions and duplicate application.
Count child launches and reject the reduction if it misses any discrepancy.
The current full matrix stays enabled. Tracking real repair outputs in the
Undo report is separate from identifying the synthetic extra in the test.
