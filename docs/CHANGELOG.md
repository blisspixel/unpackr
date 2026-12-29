# Changelog

Release dates are included where recorded.

## v1.11.4 (2026-12-29)

- **End-to-end cleanup throughput benchmark (#81):** added the multi-archive cleanup throughput harness with exclusive wall-time bottleneck attribution, storage I/O sampling, multi-run suites (`--repeats`, `--mode-order`), concurrency decision gates (`--compare-modes`), and planted negative controls proving attribution and regression detection fail closed.
- **Authenticated update preparation (#80):** added the offline post-quantum release manifest verifier, TLS 1.3 transport floor, OpenSSL 3.5+ ML-DSA-87 capability probe, and RFC 10073 classical/PQ key separation checks.
- **Abrupt-exit Undo hardening (#83):** added the compact 100-file abrupt-exit Undo matrix with generated-file reporting in `RestoreResult.generated` / `unpackr restore`, hardened journal integrity and cross-device/directory coverage, and enforced the CI `par2` gate.
- No configuration migration is needed.

## v1.11.3 (2026-12-26)

- Journaled file moves and Undo use one rename on the same filesystem, so an abrupt exit cannot strand the only copy between two renames. Staged copies still handle different filesystems.
- New move records check exact modification times. Automatic quarantine retention keeps move records missing from the JSONL log and refuses to resolve a pending action from a corrupt or mismatched completion marker.
- No configuration migration is needed. Older move records retain their two-second timestamp tolerance. If a move stopped between publication and source removal, inspect both copies before continuing. See [recovery guidance](SAFETY.md#after-an-interruption).

## v1.11.2 (2026-12-26)

- PAR2 checks archives in read-only mode before starting a repair. A verification timeout cannot interrupt a rename. Repairable sets may need a second read within the same time limit. Interrupted repairs still need inspection before retrying.
- The optional local recovery guide shows how to preview a single restore, notice a skipped file even when the command succeeds and verify recovered bytes. No configuration change is required.

- Updates now refuse wheels with multiple package metadata records or repeated name or version headers before invoking the installer. No migration is needed.

## v1.11.1 (2026-12-23)

Archive extraction symlink hardening and immutable-safe release packaging.

- **Pre-extraction symlink & listing validation (`archive_processor.py`, `doctor.py`, `system_check.py`):** validated archives via `7z l -slt` before extraction, disabled symlink extraction (`-snld`), raised the recommended `7z`/`7zz` floor to `25.01+` to cover symlink CVEs, and documented legacy `allow_legacy_7z` handling.
- **Release packaging (`.github/workflows/release.yml`):** switched tagged GitHub release creation to draft-before-publish so immutable release uploads are atomic.

## v1.11.0 (2026-12-23)

Security hardening, safety & integrity fixes, performance optimization, operator UX improvements, PEP 639 packaging, and cross-platform CI parity.

**Security & pre-flight hardening**
- Hardened 7-Zip listing preflight against pre-header `-----` separator spoofing, rejected symlinks case-insensitively (`l` attribute), enforced configurable archive entry-count (`max_archive_entries`, default `50000`) and decompression-ratio (`max_decompression_ratio`, default `100` above `1 GiB` using actual volume sizes) bomb limits (`archive_bomb_limit`), and cleaned up temporary extraction staging directories.
- Replaced Windows CWD-hijackable `chcp 65001` shell invocation with `kernel32.SetConsoleOutputCP(65001)` / `SetConsoleCP(65001)` and routed binary lookups in `config.py` and `updater.py` through `safe_which`.
- Hardened `updater.py` with size-bounded header-only `METADATA` parsing, ZIP symlink entry rejection, and URL traversal checks (`..`, `%2e%2e`, backslashes).
- Made `RunLock` fail-closed on Windows `OSError` and retry POSIX `FileNotFoundError`; acquired `RunLock` during `unpackr restore` and `unpackr purge`; hardened `defensive.py` (`validate_path` containment when `base_dir` is set, `NamedTemporaryFile` writable probes), `platform_support.py` (`_force_delete_posix` chmod fallback), and Windows component/filename sanitization (`sanitize_windows_reserved_name()`).
- Hardened desktop trash disposal (`trash.py`) to refuse Windows UNC/network/removable paths, validate POSIX trash directory ownership/permissions, and create `~/.Trash` safely on macOS; added ancestor-symlink guards, `O(1)` quarantine conflict targeting, and sidecar cleanup in `Remover`.

**Reliability & safety fixes**
- Distinguished SQLite lock/busy `OperationalError` from true corruption in `VerificationLedger` and added symlink checks for `-wal` / `-shm` database companion files.
- Updated `ffmpeg` video health checking to ignore negative `AV_NOPTS_VALUE` timestamps, accept `Duration: N/A` streams with decoded video frames, and strip the input file path/stem from stderr before matching corruption keywords.
- Hardened PAR2 and archive handling: checked `is_recovery=False` and expected volume sizes in `par2_index.py`, avoided wildcard `*` args when linklike entries exist in a folder, widened split-archive regexes (`.r00`, `.r000`, `.z01`+, `part00.rar`), re-screened folders after PAR2 repairs, held remaining unextracted volumes on `LoopSafety` break (`archive_loop_limit`), and enforced word boundaries on sample matching.
- Updated `write_activity.py` to open Windows handles with `FILE_SHARE_READ` + `\\?\` long-path support, inspect `psutil` open-file mode strings, and short-circuit `observe()` when missing/active.

**Performance**
- Added `VerificationLedger` schema v2 (`duration_s`, `is_low_quality` with idempotent `ALTER TABLE` migration and indexed `json_each` batch lookups) and seeded a single-probe `_probe_cache` in `VideoHealthChecker` (`vhealth`).
- Reused `UnpackrApp.verification_ledger` and `incremental=True` when running `unpackr --vhealth`, deduped pre-scan PAR2/archive discovery and subtitle scans, and switched `vhealth._find_videos()` to iterative `os.scandir`.
- Fixed `EnvironmentProfiler` `--work-dir` probe cleanup and added `--workload multi-archive` to `scripts/benchmark_harness.py`.

**Operator UX & diagnostics**
- Added `unpackr purge` (`--older-than`, `--run-id`, `--all`, `--dry-run`, `--yes`, `--json`) sparing runs with unresolved recovery sidecars, plus `unpackr runs --limit`, `--run-id`, and `[incomplete recovery]` indicators.
- Added `-d`/`--destination` write/filesystem/disk probes and `Config.unknown_key_warnings` reporting to `unpackr-doctor`, added `unpackr-doctor.bat`, rejected crash exit codes (`< 0`, `126`, `127`) during tool discovery, and validated `output_layout` template syntax and field names.
- Enriched `vhealth --json` with additive `duplicate_pairs`, `potential_duplicate_pairs`, `deleted`, and `removal` metadata; included junk and removed files in `DryRunPlan` disk-space summaries; aligned `presentation.py` ANSI stripping/truncation on ECMA-48 CSI sequences; and ensured `--no-color` exports `NO_COLOR=1`.

**Packaging & CI**
- Relicensed from Apache 2.0 + Commons Clause to standard Apache License 2.0 (`LICENSE`, `pyproject.toml`, `README.md`).
- Migrated `pyproject.toml` to PEP 639 license metadata, removed legacy `requirements.txt`, pruned dead Dependabot pre-commit config, and added workflow concurrency, timeouts, full macOS suite execution, Windows `mypy` + `pyright`, expanded `windows-real-tools` coverage, JUnit execution assertions, and clean-venv wheel installation smoke tests.

## v1.10.0 (2026-12-23)

Durability, positive damage evidence, process-tree supervision, pure-Python PAR 2.0 index/SFV awareness, and incremental `vhealth` ledger (#67–#74).

**Durability and small-video support**
- Added parent-directory `fsync_dir()` and explicit `flush()` + `os.fsync()` + directory `fsync` to `RunJournal`, `Remover`, and `RunState`; replaced cross-filesystem `shutil.move` in `ErrorRecovery.safe_move()` with `EXDEV`-safe temp-file copy, `fsync`, stat preservation, atomic replace, and directory `fsync` before removing the source (#73, #74).
- Removed the hardcoded `< 1` MiB rejection threshold in `VideoProcessor.check_video_health()` so valid small videos are checked normally while `0`-byte files still fail with `video_empty_file` (#67).

**Positive damage evidence (Invariant I11) and PAR2 exit 4 handling**
- Added `ToolEvidence` (`src/unpackr/core/tool_evidence.py`) and Invariant I11 (`require_positive_damage_evidence`) so damaged-download removals and `damaged` reports require explicit tool/preflight positive evidence; unknown/unjudged exits are held for retry (`evidence_missing`) instead of removed (#69).
- Classified `par2` exit code `4` ("insufficient critical data") as `par2_tool_error` / held rather than permanent damage, hardened PAR2/7-Zip/ffmpeg diagnostic line parsing against filename-keyword false positives, and added an optional `evidence` summary string to `RunReport` items (#69).

**Process-tree supervision, stall detection, and Ctrl+C handling**
- Added `SubprocessMeta` and `_ManagedProcess` in `src/unpackr/utils/safety.py` with POSIX process-group isolation (`killpg`) and Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) containment plus `tool_stall_seconds` (default `120`) progress tracking across pipes, temp output, staging growth, and `psutil` child `io_counters()` (#70).
- Wired `-bsp1` progress streaming for `7z`, temp-file progress monitoring for `ffmpeg` demux, and immediate child-process cancellation on first `Ctrl+C` (exit `0`, keeping held items; second `Ctrl+C` force-exits `1`) (#70).

**Pure-Python PAR 2.0 index, SFV detection, and dry-run parity**
- Added `src/unpackr/core/par2_index.py` to parse PAR 2.0 `Main`, `FileDesc`, `UniFileN`, and streamed `RecvSlic` packets (plus `.sfv` manifests), detect missing final archive volumes, match obfuscated files by 16 KiB MD5 during dry-run/live preflight, predict repairability (`par2_repair_expected`), and narrow multi-set `par2` candidate lists without `*` cross-contamination (#68, #71).

**`vhealth` incremental ledger and hardlink fix**
- Added `src/unpackr/core/verification_ledger.py` (SQLite WAL ledger keyed by OS file identity + `RULES_VERSION`, symlink refusal, corrupt DB quarantine/rebuild) alongside opt-in `vhealth --incremental`, `--recheck`, configurable rolling `vhealth_reverify_percent` (default `5`), and ledger population from live `unpackr` video moves (#72).
- Fixed `_detect_duplicates()` to collapse same-inode hard links `(st_dev, st_ino)` so hardlinked library copies are never flagged or removed as duplicates (#72).

## v1.9.1 (2026-12-15)

Paused-writer detection for archives and videos, explicit three-state writer probing, and mutation-boundary cleanup guards (#65).

**Write-activity and archive safety**
- Removed the stale-mtime gate on writer checks in `observe()`, `recheck()`, and `drifted()` so a paused or stalled writer holding a file open with an old modification time is never treated as settled (#65).
- Added explicit three-state writer probing (`WriterProbe` with `active`, `no_writer`, and `unknown` statuses) and batched `probe_writers()` / `observe_many()` / `recheck_many()`:
  - **Windows:** exclusive `CreateFileW(..., dwShareMode=0)` distinguishing `sharing_violation` (`active`), `no_open_handle` (`no_writer`), and `permission_limited` / `os_error` (`unknown`).
  - **Linux:** single-pass native `/proc` scan checking `/proc/<pid>/fd` (exact path, `(deleted)` suffix, or basename + device/inode) and `/proc/<pid>/fdinfo` write flags (`O_WRONLY`/`O_RDWR`, ignoring read-only `O_RDONLY` fds and failing closed when `fdinfo` is unreadable).
  - **macOS / other POSIX:** batched single-pass `psutil` open-file scan with `os.path.realpath` prefix normalization and explicit `permission_limited` / `budget_exceeded` reporting.
- Wired archive preflight (`preflight_set`) and post-extract / delete mutation boundaries (`_process_archive_set`, `process_rar_files`, `_delete_path`, and `_remove_broken_set`) so actively written archive volumes are held as `archive_still_writing` (folder preserved, `--resume` revisits it, live exit `3`, dry-run exit `0`) while settled sibling archive sets in the same folder continue normally.
- Wired `_handle_video` to `recheck()` so mutation-boundary writer detection reports `writer` accurately, and guarded `_remove_sample_videos` with `observe()` so actively written sample-named videos are held instead of deleted.
- Updated `FileHandler.wait_for_file_release()` on Windows to rely on bounded `probe_writer()` checks without falling through into unbounded `psutil.process_iter()` open-file scans.
- Updated `vhealth.py` docstring to reflect the Python `3.14+` floor and synced version/documentation references for `v1.9.1`.

## v1.9.0 (2026-12-08)

Python 3.14+ modernization, filesystem/hashing hot-path optimizations, and streamlined CI.

**Upgrade notes**
- Minimum supported Python is now `3.14+` (`3.14` and `3.15`, the actively bugfix-maintained releases). Users on older OS system Pythons (such as Ubuntu 24.04 or Debian 12/13) can install with `uv tool install`, which automatically fetches Python 3.14+.

**Performance and stdlib modernization**
- Rewrote `RunReport.begin`, `tree_contains_linklike`, `delete_tree_safely`, and `_tree_size` to use iterative `os.scandir` traversal with `DirEntry` metadata caching; `RunReport.begin` now prunes `.unpackr-*` internal folders (including `.unpackr-quarantine`) before descending.
- Reduced `is_linklike` and `FileHandler._is_linklike_path` from two syscalls (`is_symlink` + `lstat`) to a single `lstat` call.
- Switched full-file SHA-256 hashing in `vhealth` and `unpackr update` to C-accelerated `hashlib.file_digest`, and replaced O(N^2) list membership filters in `vhealth` with O(1) set lookups.
- Adopted Python 3.14 syntax and stdlib features across `src/unpackr` (PEP 695 `type` aliases and generic functions, PEP 649 deferred annotations, PEP 758 unparenthesized `except`, unconditional `shutil.rmtree(..., onexc=...)`, and unconditional `argparse(..., color=False)`).
- Reduced CI matrix from 16 jobs to 7 jobs (`3.14` and `3.15` across Windows, Linux, macOS, plus `windows-real-tools`).

## v1.8.0 (2026-12-08)

Reliability, safety, and operator-polish release covering video/archive integrity, `vhealth` safety, resume durability, security hardening, and verified on-demand updates.

**Upgrade notes**
- `vhealth` removals now honor `delete_mode` (quarantine by default, restorable via `unpackr restore <run_id> --source <dir>`) and only auto-delete exact byte-for-byte (size + full SHA-256) duplicates after health checks complete. Similar-size and copy-named matches are reported under `Potential duplicates` and never deleted automatically.
- Byte sizes across summaries, receipts, dry-run plans, `unpackr runs`, `vhealth`, and `unpackr-doctor` now consistently use binary IEC units (`KiB`, `MiB`, `GiB`, `TiB`), and quarantine receipts report `"moved to quarantine (freed after N days)"` rather than `"freed"`.
- New live runs assign UTC run IDs (`YYYYMMDD-HHMMSSZ`, with `-2`/`-3` suffixes for same-second runs); existing local-time run IDs remain readable, restorable, and purgeable.
- Check for or install future releases on demand with `unpackr update --check` or `unpackr update` (verifies SHA-256 checksums from GitHub Releases; never runs automatically).

**Video, archive, and PAR2 integrity**
- Video demux and metadata timeouts no longer remove large healthy videos as corrupt: the read timeout scales with file size (`180s` floor + `size / 20 MiB/s`, capped at `7200s`), and timeouts return a `held` verdict (`video_check_timeout`, exit `3`) kept for retry (#53).
- PAR2 repair timeouts scale with the folder's protected data size (`600s` floor, `10 MiB/s x 1.5`, capped at `21600s`) and hold archive volumes plus `.par2` files instead of discarding repairable sets when PAR2 times out or errors (#56).
- Archive extraction stages into `.unpackr-x-*` inside the release folder, verifies unpacked disk space (`1.1x` listed unpacked size + `100 MiB`, fallback `3x` archive size), validates staged trees against symlinks/internal/dangerous files before promotion, and cleans up partial output on failure (#56).
- 7-Zip failure classification strips archive paths and extracts diagnostic lines before matching keywords, so filenames containing words like `"password"` or `"crc"` no longer misclassify extraction failures (#55).
- Added pure-Python AVI RIFF header parsing (`avih`, `dmlh`, `vids` `strh` with recursion cap) to catch truncated `.avi` files, documented the MPEG-PS/TS container limit in `docs/SAFETY.md`, and preserved non-fatal ffmpeg stderr messages (such as Matroska EBML warnings) in healthy verdict details without deleting healthy files (#57).

**`vhealth` safety and summary accuracy**
- `vhealth` now runs health checks before duplicate detection, keeps the healthy/original copy when duplicates share bytes, excludes `.unpackr-*` internal folders from rescans, uses evidence-based sample detection (never size alone), skips double-probing already-screened files, and fixes ETA calculation after the first 5 completed files (#54, #59).
- `vhealth` supports `-c`/`--config`, accurate `--clean` help text, `NO_COLOR`/`TERM=dumb` handling, non-TTY safe progress output, and JSON error reporting.

**Resume durability and release cleanup**
- `--dry-run` never clears an interrupted live run's `.unpackr-state.json` checkpoint and never runs empty-folder cleanup; live runs only mark a folder completed when it finishes cleanly without holds, errors, security failures, failed deletions, or safety stops (#48, #49).
- Release image collections split across subdirectories are aggregated across the full release tree so photo collections are preserved; `dedupe_same_title` preserves multi-part markers (`-CD1`, `-DISC1`, `-PART1`) and matches `hdr`/`hdr10`/`hdr10+` tags cleanly; sample ranking uses uniform units (duration only when all videos have positive duration, else file size for all) (#58).
- UTF-16/UTF-32 subtitles are accepted as text instead of flagged as binary malware; subtitle matching enforces stem word boundaries; `Config` validates `sample_folder_names` and `junk_name_patterns` without requiring leading dots; `source_root` is never classified or deleted as a junk folder.

**Security, CI, and UX hardening**
- Hardened Windows PowerShell force-delete with Base64 UTF-8 path encoding (eliminating Unicode smart-quote injection) and `-ErrorAction Stop` on reparse checks; hardened archive path validation against header spoofing, blank timestamps, NTFS ADS, trailing dots/spaces, symlinks, internal `.unpackr-*` names, and `--` option injection; bounded RAR part gap checks; validated `run_id` and containment on `restore_run`; used atomic `os.rename()` for directory quarantine; restricted ffmpeg to `-protocol_whitelist file`.
- Added `unpackr update [--check] [--yes] [--json]` and `.github/workflows/release.yml` publishing wheel, sdist, `SHA256SUMS.txt`, `.sha256` sidecars, and GitHub build provenance attestations (#51).
- Added repository workflow instructions (`AGENTS.md`) and pinned `actions/upload-artifact` to `v7.0.2` by commit SHA, verified `par2cmdline-turbo` SHA-256 in Windows real-tool CI, and restricted push CI runs to `main` (#47, #50).
- Added `Commands:` help section to `unpackr --help`, `--version`/`--no-color`/`-c`/`-s` to `unpackr-doctor`, shell-safe path quoting for restore commands, and `--resume` hints after exit `3`.
- The README matches the safety contract: unfinished-download markers are junk, and a final-name video that is still being written is kept; `unpackr restore latest` selects the newest run, including sidecar-only runs.

## v1.7.0 (2026-10-20)

- Python 3.11 through 3.15. 3.10 is retired and is not shimmed. **Migration:** a 3.11 interpreter is enough; 3.12 is no longer required.
- A video that is still being written is kept (`video_still_writing`) and a live run exits 3. Marker files (`.part`, `.!qB`, ...) are still removed.
- Recovery records are written before a file is moved or removed. A failed prepare leaves the original in place. A move that finishes before its completion record sets `recovery_unconfirmed` and can still be restored from the prepared record.
- The progress view is a six-line dashboard. There is no Rich dependency, no screen clear, and no estimated time saved. Comment lines are dim. The end of a run is a three-line receipt with measured bytes and a restore command that includes `--source`.
- Removal wording follows `delete_mode`: Quarantine, Trash, or Delete. Damaged archives are listed under DAMAGED, RE-DOWNLOAD.
- Windows CI installs 7-Zip, PAR2 (animetosho par2cmdline-turbo 1.5.0) and ffmpeg and fails if those tests skip.
- `chcp` is invoked as a list, and a force-delete path that contains a newline or NUL is refused. Quarantine and journal writes refuse a symlink that would leave the source tree.

## v1.6.2 (2026-10-13)

- Install with `uv tool install .` or `pipx install .`. A system `python -m pip install .` is refused on externally managed Pythons (Arch, Debian, Ubuntu). Use `python -m pip install .` only inside a virtualenv.
- The installable distribution is one `unpackr` package. Imports live under `unpackr` rather than top-level `core`, `utils`, `doctor`, or `vhealth`.
- Unknown config keys print a warning and still load. `settle_minutes` and `notify` are reported as no longer used. `tool_paths` is a known key and does not warn.
- From a checkout, run `./unpackr.sh` or `unpackr.bat`. A bare `python -m unpackr` cannot see the package until unpackr is installed.

## v1.6.1 (2026-10-11)

Found by running Unpackr on a realistic messy downloads folder.

- **Photos and music are kept, however few.** A folder without videos was only kept with 10+ music files, or 10+ images totalling over 10 MB, so a small photo folder or a 3-track single was deleted as junk. Any music, photos or documents now keep the folder (`min_music_files`, `min_image_files` and `min_documents` default to `1`; raise them to clean up stray pictures). Inside a video release, fewer than 10 images or 10 MB is still cover art and goes with the release.
- The dry run lists the junk folders it will delete under CLEANUP (it used to show only processed folders, hiding exactly the ones worth checking) and applies the same "is it really removable" check as the live run.
- The dry run no longer plans an obfuscated post's randomly named volumes as junk: PAR2 may rename them back during the live run, so they are shown as `par2_rename_pending`.
- Loose videos in the source folder are processed once, not twice, and `videos_found` no longer counts every video in the tree twice.

## v1.6.0 (2026-10-11)

Unpackr is a tool you run by hand when you are ready to clean, not something to schedule.

- Removed the timer/service mode: `unpackr service install|status|uninstall`, `--unattended`, `--notify`, the `settle_minutes` and `notify` settings, desktop notifications and the `skipped` run status. Every run follows the same rule: unfinished downloads and archives that cannot be unpacked are junk.
- Kept the per-source run lock: a second run started on the same folder exits with `run_locked` (exit `1`) instead of racing the first.

**Upgrade notes**
- If you installed the service, remove it first with 1.5.x (`unpackr service uninstall --all`), or delete `~/.config/systemd/user/unpackr-*` and run `systemctl --user daemon-reload`.
- `settle_minutes` and `notify` in a config file are no longer used. Current builds warn and keep loading the rest of the file.

## v1.5.1 (2026-10-11)

- On a manual run, an archive set that cannot be unpacked is junk: a set with a volume missing that PAR2 could not rebuild, one cut short, one 7-Zip cannot read, or a password-protected one is removed (to quarantine by default) and listed under DAMAGED, RE-DOWNLOAD and in `--json` `damaged`, instead of being kept and making the run exit `3`. Sets held back by the machine (disk full, extraction timeout, 7-Zip missing or failing) are still kept, and unattended runs keep every such set for a later run. Archives with CRC errors are now removed explicitly too, so leftovers in the source root no longer linger.

## v1.5.0 (2026-10-11)

Unpackr cleans a downloads folder decisively and never throws away the good file. Removals are reversible by default, every decision is reported, PAR2 repairs obfuscated posts, and the code base is strictly typed on Python 3.12 to 3.15.

**Upgrade notes**
- Python 3.12 or newer is required (3.11 is dropped). Reinstall with `uv tool install .` (or `pipx install .`).
- 7-Zip 22.0+ is required: on macOS use `brew install sevenzip`, on Debian/Ubuntu/Fedora the `7zip` package (the old `p7zip` 16.02 is too old).
- Removals now go to `<source>/.unpackr-quarantine/` for 14 days by default; set `delete_mode` to `trash` or `permanent` for the old behavior.
- A manual run removes unfinished downloads as junk; unattended runs wait for them.
- `--json` writes only JSON to stdout; human output moved to stderr.


- PAR2 never removes archive volumes (#21). par2 is given every file in the folder (`par2 r <set>.par2 *`), so obfuscated posts with renamed volumes are matched, renamed back and extracted instead of being discarded as "damaged beyond repair". Every PAR2 set in a folder is checked, not just the first. Whatever PAR2 reports, extraction still runs and 7-Zip's CRC check decides; `.par2` files are removed only with a set that extracted. A release PAR2 says is damaged beyond repair (nothing extractable) is junk and listed for re-download; one par2 could not judge (tool error, par2 not installed) next to unrecognized files is kept and needs attention. Without par2 installed, archives still extract.
- Archive removal is guarded in depth (#21): removals pass a truthful `extraction_verified`, invariant I3 recognises split volumes (`.r00`, `.7z.001`, `.z01`, `.001`) and is wired into CLI runs, and the archive step refuses to remove anything without a configured remover instead of falling back to a permanent unlink.
- A manual run means "clean now" (#21): it does not wait for `settle_minutes`; that wait (and skipping releases that are still downloading) applies to unattended runs, which now count them in `counts.folders_settling`, show them on the summary screen and in the notification, and no longer delete a fresh junk-only folder that is still being written.
- Damaged downloads are listed (#21): corrupt or truncated videos, archives with CRC errors and releases PAR2 cannot repair appear under DAMAGED, RE-DOWNLOAD on the summary screen, in the notification and in the new `damaged` list in `--json`.
- The dry run runs the same read-only archive checks as the live run (missing volume, listing, password, unsafe contents), so it keeps and blocks the same sets and plans the same folder deletions (#21).
- 7-Zip runs with `-p-`: password-protected archives, including ones with encrypted headers, fail at once as `archive_password` instead of waiting at a prompt or reporting `archive_unlistable` (#21).
- `--json` stdout carries only the JSON summary; the banner, progress and summary screen go to stderr, so `unpackr --json | jq` works.
- The bundled `config_files/config.json` lists `.ts` and `.m2ts` as videos, matching the documented defaults (#21).
- Notifications count extracted archives again (they read a counter that did not exist).
- `unpackr-doctor` explains what a missing par2 means: damaged or renamed volumes cannot be repaired, archives still extract.
- Python 3.12 is now the minimum and 3.15 is supported; CI runs 3.12 through 3.15. **Migration:** Python 3.11 is no longer supported. Install a 3.12+ interpreter and reinstall (`uv tool install .` or `pipx install .`); `unpackr-doctor` reports an older interpreter as a blocking issue.
- Type checking is strict: `mypy --strict` and Pyright strict cover `core`, `utils`, `doctor.py`, `unpackr.py` and `vhealth.py` with no per-module relaxations, ruff applies the pyupgrade (`UP`) rules for 3.12, and the `dev` extra installs stubs for psutil, colorama and tqdm.
- Pressing Ctrl+C just after the app is created (before the run starts) exits cleanly as cancelled instead of crashing with `UnboundLocalError`.
- Malformed state files no longer crash or stop a run: a run journal line, service manifest, event log record or cached environment profile that is valid JSON but not an object is skipped (an event log record with unknown fields no longer stops the rest of the log from loading), and a configured tool path that exists but cannot be executed is skipped instead of raising.
- POSIX force-delete uses `shutil.rmtree(onexc=...)` instead of the deprecated `onerror`.

- Unattended runs (#9): `unpackr service install|status|uninstall` manages a systemd user timer (and a `.path` unit with `--on-change`), shows the units and asks before enabling them, and removes exactly what it wrote. `--unattended` turns off animation, the countdown and prompts, prints one line per folder, takes a per-source lock so overlapping runs exit cleanly, and skips downloads changed within `settle_minutes`. `--notify` (or `notify: true`) sends one desktop notification for runs that did something. Live runs on the same source can no longer overlap, and progress output has no cursor redraws when stdout is not a terminal. A six-folder unattended run takes about 0.7 s.
- Output naming (#8): `output_layout` with `flat`, `release`, `movies`, `tv` and `auto` presets or a custom template, using a local release-name parser (episodes, multi-episode, `1x02`, years inside titles). Obfuscated video names take the release folder name (`deobfuscate_names`), subtitles move with their video under a matching name (`keep_subtitles`), and the dry run shows each video's final destination.
- A timing-sensitive adaptive-policy test no longer compares disk benchmark classifications between runs.
- Bait releases fail safely (#12): executables, scripts, shortcuts, disguised double extensions, Unicode direction tricks and payload subtitles are removed and no video from the release is moved; archives listing such files are not extracted; `rename.bat`/`.sh` and RARBG's placeholder exe are removed without failing the release.
- Unfinished downloads (#13): on a manual run, `.!qB`, `.!ut`, `.part`, `.crdownload` and similar files are junk and removed (`download_incomplete`) while the finished files of the release are processed; unattended runs skip those releases (`download_in_progress`) until they finish. A bare `.part` file no longer counts as a RAR part, and the duplicate-name fix only renames numeric suffixes such as `video.mkv.1` (it used to turn `x.mkv.part` and `x.mkv.exe` into `.mkv`) and never runs in a dry run.
- Samples are found across the release (#14): `Sample/`, `Proof/` and `Screens/` folders, `sample|proof|trailer|preview|promo` names with a `max_sample_duration_seconds` cap (300), a relative rule against a long main video, and `min_sample_size_mb` as the fallback when the duration is unreadable. A long video is never removed on its name alone.
- Junk coverage (#15): tracker spam names, OS cruft, verified torrent padding and empty files are removable; `VIDEO_TS`/`BDMV` releases are kept whole; `.ts` and `.m2ts` are videos by default; opt-in `dedupe_same_title` keeps only the largest encode of a title within a release.
- When the source root holds loose files, processing it no longer walks into every release folder a second time.
- First-run polish (#5): Arch/Manjaro/Omarchy install hints from `/etc/os-release` plus the no-root static `7zz` option; doctor counts each check once (tool versions fold into the tool entry), numbers its steps correctly, gives each install recipe once, and reads the par2 1.x version with `-V`; relative `log_folder` resolves under the per-user state folder instead of the current directory; a missing destination is created on live runs (and reported, not required, for `--dry-run` and `--show-plan`); `--show-plan` lists junk folders, folders kept because they hold files Unpackr never removes, and loose videos, counts 7z and zip archives, and no longer describes every folder as RAR; `.zip` and spanned zip sets are extracted; loose videos use the configured video extensions; the 10 second countdown runs only for interactive live runs; `vhealth` answers No without a terminal instead of crashing, adds `--yes`, `--no`, `--json` and `--no-color`, honors `--skip-samples` in the per-file check, reports previews as samples, lists each sample once and only animates on a terminal.
- Process conflicts: only 7-Zip, par2 or ffmpeg processes working inside the run's source are stopped, never during `--dry-run`; unrelated processes are left running.
- Removals are reversible by default. New `delete_mode` (`quarantine` default, `trash`, `permanent`) moves removed files and folders to `<source>/.unpackr-quarantine/<run_id>/` and journals every removal and move in `<source>/.unpackr-runs/<run_id>.jsonl`. New `unpackr restore <run_id>|latest` and `unpackr runs`. Quarantined runs older than `quarantine_retention_days` (14) are purged on the next live run. `--json` gains a `removal` block and per-item `disposal`; the final screen shows what is held and how to undo. `unpackr-doctor --source` reports quarantine size against `quarantine_warn_mb` (#6).
- `--json` now includes `items`, one entry per file decision with an action and reason code, plus `item_counts`; `--report FILE` writes the same items as JSON Lines with a closing summary line. Every file present before the run gets exactly one terminal action, and the dry run produces the same items marked `planned` (#7).
- The dry run treats files it plans to move, delete or extract as gone when deciding folder cleanup, so planned folder deletions match the live run.
- `--show-plan --json` includes a folder-level `plan`.
- Videos shorter than `min_video_duration_seconds` (default 10) are removed as previews or samples and counted as samples, not reported as corrupt. A missing duration is the only duration-based corruption. The dry run probes durations and lists previews as deletions instead of "validated" moves (#2).
- Truncated videos are rejected: the stream check compares how far the first video stream actually reaches with the declared duration, and recognizes ffmpeg's "File ended prematurely" and "partial file" messages (#4).
- Archive volumes are grouped into sets. A set with a missing volume, an archive 7-Zip cannot list, a password-protected archive, or an interrupted extraction is kept with its folder instead of deleted, and listing failures are no longer reported as path traversal. Only sets that extracted successfully are removed (#3).
- A live run with items needing attention exits `3` with `status: completed_with_errors`; `errors` and `warnings` carry reason codes. The dry run lists one entry per archive set and flags incomplete sets.
- Loose videos now go through the same validation, collision-safe move and guarded delete as videos in folders.

- Polished `vhealth` for multi-OS excellence: shared package version, platform-aware help, `~/` path expansion, ffmpeg preflight guidance, shared linklike scanning, and `--version`.
- Added `unpackr --json` run summaries, `docs/EXIT_CODES.md`, and a CI gate that validates `unpackr-doctor --json` schema/exit consistency.
- Added safe `--resume` via `<source>/.unpackr-state.json`, documented preservation heuristics, and aligned pre-scan thresholds to inclusive `>=` matches.
- Added preservation threshold matrix tests (music/docs inclusive edges, image count+size dual rule, video/archive priority, deletion-guard alignment).
- Added archive/video decision matrix tests (pre-scan roles, RAR/7z part selection, sample removal keywords, containment table, sample-size edges).
- Performance evidence foundation: benchmark harness `--compare` + schema v1, published Windows baseline, safety stress matrix for delete races / resume multi-writer, merge-safe `RunState` marks.
- CI Linux benchmark-harness smoke; macOS suite expanded with preservation, decision, stress, and resume tests.
- Expanded `platform_support` regression coverage (Windows/macOS tool paths, force-delete, helper detect/kill).

## v1.4.0 (2026-08-04)

First-class multi-OS release: Windows, Linux, and macOS with the same safety contract.

### Platforms
- Added PATH-first tool discovery, POSIX force-delete, and cross-platform helper process checks.
- Added POSIX launchers (`unpackr.sh`, `unpackr-doctor.sh`, `vhealth.sh`).
- Expanded CI: full Linux suite + coverage gate, expanded macOS suite, real `7z`/`ffmpeg` optional checks.
- Documented package-manager recipes and launchers in `docs/PLATFORMS.md`.

### Filesystem Hardening
- Added `utils/filesystem_policy.py` for containment, case-collision detection, symlink-farm refusal, and Unicode normalization.
- Archive path validation rejects Windows-style absolute/`..\` members on POSIX as well as Windows.
- Doctor probes case sensitivity, symlink support, and non-ASCII filename support in the working directory.
- Documented NAS permission layout plus SELinux/AppArmor troubleshooting notes.

### Performance Discipline
- Added `scripts/benchmark_harness.py` and `docs/BENCHMARKS.md` so performance changes require before/after evidence.
- Explicitly defer concurrency until safety regression evidence exists.

### Packaging / Polish
- Package version `1.4.0` with OS classifiers for Windows, Linux, and macOS.
- README mock dashboard screenshot and multi-OS install guidance.

## v1.3.1 (2026-08-02)

Reliability, packaging, and operator-safety release for the `1.3.x` line.

### Packaging And Install
- Fixed package metadata so fresh installs include the `unpackr`, `unpackr-doctor`, and `vhealth` command modules plus bundled configuration files.
- Prevented ignored local `comments.json` customizations from leaking into built wheels.
- Made the default config path independent of the current working directory.
- Restored a repository `LICENSE` matching Apache 2.0 + Commons Clause packaging metadata.
- Added an installed CLI smoke check and wheel-contents smoke check to CI.
- Added Python 3.14 to CI and package metadata, and updated GitHub Actions runtimes.

### CLI And Configuration
- Made incomplete or conflicting source/destination arguments fail with a clear usage error instead of silently entering interactive mode.
- Made explicit `--config` paths fail early when the file does not exist and added matching config support to `unpackr-doctor`.
- Made invalid or unreadable configuration block `unpackr` and `vhealth` instead of continuing with fallback settings.
- Clarified invalid-config messaging so it no longer claims defaults will be used when startup is blocked.
- Wired documented retry and archive-loop settings into runtime properties and removed four inert default keys.
- Accepted the common `--destinantion` misspelling as a hidden compatibility alias while keeping `--destination` canonical.
- Rejected empty or null-byte `log_folder` values during config validation.

### Safety And Security
- Hardened `SystemCheck` so malformed `tool_paths` values cannot crash tool discovery.
- Aligned default safety-limit constants with the documented runtime defaults.
- Corrected safety documentation for recursion depth and global runtime limits.
- Restricted CI workflow token permissions to `contents: read`.
- Bounded captured subprocess output for temp-file archive operations.
- Fixed `InputValidator.validate_path(base_dir=...)` to raise when a path escapes the trusted base directory.
- Hardened atomic file moves so a failed final rename restores the source instead of deleting the temporary move file.
- Changed disk-space check failures to fail closed instead of assuming enough free space.
- Restricted locked-folder process termination to known helper processes and true child paths.

### Quality And Docs
- Raised and enforced the quality gate through local `pre-commit` and CI.
- Corrected the sample-threshold documentation, which previously recommended a value that would delete more small videos.
- Refreshed core docs (`README`, `ROADMAP`, `TECHNICAL`, `BUILD`, `TROUBLESHOOTING`, `SAFETY`) for current behavior.
- Updated docs to use interpreter-neutral `python -m ...` quality commands.

## v1.3.0 (2026-01-07)

- Graceful cancellation: `Ctrl+C` exits within 5 seconds.
- Terminates running `7z`/`par2`/`ffmpeg` processes on cancel.
- Shows `cancelled` status in summary with partial stats.
- Second `Ctrl+C` forces immediate exit.
- `vhealth`: fixed double-deletion bug.
- `vhealth`: cleaner progress display (single line).
- `vhealth`: suppressed noisy log messages during progress.
- `vhealth`: keeps files with `fav` prefix when duplicates are found.

## v1.2.2 (2026-01-07)

- Progress display shows `calculating...` instead of `0.0` during warmup.
- Fixed structured events module to handle non-existent files gracefully.
- Fixed success rate calculation to use terminal states only.
- Removed broken chaos tests.
- Simplified roadmap to match project philosophy.

## v1.2.1

- Modern progress display with live stats.
- Rarity-based comment system.
- Improved filename sanitization (Cyrillic/Unicode transliteration).
- Non-recursive video scanning for faster UI updates.
- UTF-8 console support on Windows.

## v1.2.0

- Fast folder scanning with `os.scandir` (2 to 3x faster).
- Dynamic timeouts based on file size (handles 50GB+ archives).

## v1.1.0

### Security
- Path traversal protection (validates archive contents before extraction)
- Command injection prevention (safe subprocess handling)
- Buffer overflow protection (temp files for large operations)

### Stability
- Exception handler cleanup (proper spinner thread cleanup)
- Memory leak fix (bounded deque for failure tracking)
- Race condition fix (double-check before deletion)
- Comprehensive config validation

## v1.0.0

- Initial release.
- PAR2 repair and verification.
- RAR/7z extraction.
- Video health validation.
- Junk file cleanup.
- Content folder preservation.
- Comprehensive logging.
- 33 tests.
