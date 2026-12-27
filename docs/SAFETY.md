# Safety Contract

Unpackr exists to delete things: it turns a messy downloads folder into a clean one and keeps only what is worth keeping. This document defines what is removed, what is protected, and the safeguards that stop it from removing the good file. Run it on a downloads folder, not on folders you curate by hand.

## Removal Is Reversible By Default

With the default `delete_mode: "quarantine"`, nothing a live run removes is destroyed right away. Removed files and folders are moved to `<source>/.unpackr-quarantine/<run_id>/`, keeping their relative paths (a rename on the same filesystem, so it is instant). Recovery records live under `.unpackr-runs/`. A prepared sidecar precedes each move. A completed sidecar and a JSONL line normally follow it.

- `unpackr runs --source <dir>` lists recent runs with their actions, quarantined size, and `[incomplete recovery]` tags (`--limit`, `--run-id`, `--json`).
- `unpackr restore <run_id> --source <dir>` (or `restore latest`) acquires the source lock and puts quarantined files back and moves videos back from the destination when they are unchanged (size and modification time). `--path '<glob>'` restores part of a run; `--dry-run` previews.
- Quarantined runs older than `quarantine_retention_days` (default 14) are purged at the start of the next live run. `unpackr purge --source <dir> (--older-than DAYS | --run-id ID | --all) [--dry-run] [--yes] [--json]` lets you reclaim quarantine space on demand (under `RunLock`), while automatically sparing any run with unresolved recovery records. Purges only touch direct children of `.unpackr-quarantine`, never follow symlinks, and never modify files during `--dry-run`.
- `delete_mode: "trash"` sends removals to the desktop trash (freedesktop Trash on Linux after verifying home-trash ownership/permissions, `~/.Trash` on macOS, the Recycle Bin on local fixed Windows drives — UNC/network/removable paths are refused so deletions never bypass Trash); restore those from the trash.
- `delete_mode: "permanent"` keeps the previous behavior: removals are deleted immediately and cannot be restored by Unpackr.
- `.unpackr-quarantine` and `.unpackr-runs` are never scanned, processed or cleaned up as content.
- `unpackr-doctor --source <dir>` reports the quarantine size and warns above `quarantine_warn_mb`.

## After an interruption

1. Stop processing and inspect `unpackr runs --source <dir>`. Keep both the run journal and its `.pending` directory. A completed sidecar can be the only record of a move. Automatic quarantine retention preserves that evidence.
2. If you resumed, preview each affected run newest first with `unpackr restore <run_id> --source <dir> --dry-run`. Review every skipped path. Undo each run in that order and check the restored bytes. A repeat can report missing or occupied paths without moving anything.
3. On different filesystems, a stop during copying can leave a `.tmp_*` sibling. A stop after publication can leave the original and a published copy. Compare the files before deciding which to keep. Undo refuses an occupied original. Never assume a temporary copy is complete.
4. New moves record size and the filesystem modification time in nanoseconds. Older logs use their original two-second tolerance. Neither check proves byte identity when size and timestamp are preserved. Use an independent hash or backup if contents are in doubt.

Generated files such as repaired volumes can remain after Undo. See the [process-exit tests](ABRUPT_UNDO.md) for measured behavior and limits.

## Operating Guidance

- Point Unpackr at a downloads folder. A manual run means "clean now".
- `--dry-run` shows every decision without changing anything. Undo the newest run with `unpackr restore latest --source <dir>`. That includes a run whose records are only recovery sidecars.

## Junk, Bait And Unfinished Downloads

Usenet and torrent releases are mostly not the video you wanted. Each top-level release folder is screened before anything else happens:

- **Unfinished downloads.** Files ending in `.!qB`, `.!ut`, `.part`, `.crdownload`, `.partial`, `.download` or `.aria2` (`incomplete_download_markers`) are junk: they are removed (`download_incomplete`) and the finished files in the same release are processed as usual.
- **Still being written.** A final-name video (`video_still_writing`) or archive volume (`archive_still_writing`) whose size or modification time changes during the check, or that a process still holds open — even if its modification time is old because the writer paused — is kept. The folder stays so a later run (or `--resume`) can finish it while settled sibling archives or videos continue normally. A live run exits `3`. A dry run names the same reason and exits `0`. Writer probing distinguishes `active`, `no_writer`, and `unknown` (permission-limited or budget-exceeded scans) and rechecks immediately before extraction, move, or removal. The check is point-in-time: a writer that stays quiet and is not observable by the OS can still be missed.
- **Disc structures.** A release with `VIDEO_TS` or `BDMV` is kept whole (`disc_structure_kept`).
- **Bait.** Executables, scripts, shortcuts and installers (`.exe`, `.lnk`, `.scr`, `.bat`, `.cmd`, `.js`, `.vbs`, `.hta`, `.ps1`, `.msi`, `.jar` and more, see `dangerous_extensions`), names that disguise their type (`Movie.mkv.exe`, Unicode direction controls) and subtitles that are oversized or binary are removed (to quarantine by default) and the **whole release fails**: no video from it is moved, the decoy stays for review, and the run exits `3` with `folder_failed_security`. Archives whose listing contains such files are never extracted (`archive_dangerous_member`). Two exceptions are removed and flagged without failing the release: `rename.bat`/`rename.sh` next to a real video, and RARBG's `RARBG_DO_NOT_MIRROR.exe` placeholder. Unpackr never runs or opens any of these files.
- **Junk by name.** Tracker spam (`RARBG.txt`, `WWW.*.COM*`), OS cruft (`Thumbs.db`, `.DS_Store`, `desktop.ini`, `._*`, `@eaDir`), torrent padding files (verified all zeros) and empty files are removable whatever their extension (`junk_name_patterns`).
- **Samples.** A video named sample, proof, trailer, preview or promo, or inside a `Sample`, `Proof` or `Screens` folder anywhere in the release, is removed when it is at most `max_sample_duration_seconds` (300) long, or, with no readable duration, smaller than `min_sample_size_mb`. Next to a main video of 20 minutes or more, another video under 10% of its length and under 5 minutes is also a sample. The longest video in a release is never removed as a sample, and a long video is never removed on its name alone.

## What Gets Deleted

| Item | Configurable? |
|------|---------------|
| Junk files (NFO, SFV, URL, TXT) | Yes: `removable_extensions` |
| Sample videos (name/folder evidence within duration cap, or < 50 MiB if duration unreadable) | Yes: `max_sample_duration_seconds`, `min_sample_size_mb` |
| Previews and samples shorter than 10 seconds | Yes: `min_video_duration_seconds` |
| Corrupt/truncated videos | No: always deleted, listed under DAMAGED, RE-DOWNLOAD |
| Unfinished downloads | Yes: `incomplete_download_markers` |
| Archive sets and their `.par2` files after a successful extraction | No: always deleted |
| Archive sets that fail with CRC/data errors | No: always deleted, listed for re-download |
| Archive sets that cannot be unpacked: a volume missing that PAR2 could not rebuild, cut short, unreadable, password-protected | No: deleted, listed for re-download |
| Releases PAR2 says are damaged beyond repair (no set could be extracted) | No: always deleted, listed for re-download |
| Empty folders | No: always deleted |
| Processed folders after extraction | No: always deleted |

## What Never Gets Deleted

| Item | Configurable? |
|------|---------------|
| Videos that pass validation | Moved to destination |
| A final-name video still being written | Kept for this run (`video_still_writing`). A later run decides |
| An archive volume still being written or held open by a writer | Kept for this run (`archive_still_writing`). A later run decides |
| Folders with music, however few files | Yes: `min_music_files` (default 1) |
| Folders with photos, however few | Yes: `min_image_files` (default 1) |
| Folders with documents | Yes: `min_documents` (default 1) |
| Loose music, photos and documents in the source folder | Always kept |
| Folders with files of an unrecognized extension | Always preserved |
| Video whose health check timed out (`video_check_timeout`) | Kept for retry; the run exits `3` |
| Archive sets held back by the machine: disk full, extraction timeout, PAR2 timeout/tool error before CRC failure, 7-Zip missing or failing | Kept for retry; the run exits `3` |
| A PAR2 release par2 could not judge (not installed, tool error) next to unrecognized files, which may be renamed volumes | Kept; the run exits `3` |
| Anything in destination directory | Never touched |

Details and resume semantics: [PRESERVATION.md](PRESERVATION.md).

## Safety Mechanisms

### PAR2 deadlines

Unpackr starts with a read-only verification pass. A repairable set can start a
second pass only within the remaining time budget. A timeout during verification
leaves the repair command unstarted. A repair already in progress can rename
damaged volumes before writing replacements. If interrupted, inspect the original
folder and any backup volumes before retrying. The two passes share one deadline.

### Path Containment
- All extractions happen in the source directory
- Writes are constrained to expected source/destination targets
- Archive contents validated before extraction (no path traversal)
- Windows-style `\` members, drive letters, UNC paths, and `..` segments are rejected on every OS
- Symlinks / junctions / reparse points are refused for destructive cleanup

### Fail-Closed Validation
- When uncertain about a file that might be good, keep it and say why
- Archive volumes are grouped into sets. A set with a missing volume, a set 7-Zip cannot list, a password-protected set, or a set that fails its CRC is removed and listed under DAMAGED, RE-DOWNLOAD (`archive_volume_missing`, `archive_unlistable`, `archive_password`, `archive_corrupt`). The run still exits `0`
- Machine problems are different: disk full, an extraction timeout, a PAR2 timeout/tool error followed by CRC failure, a video check timeout (`video_check_timeout`), or 7-Zip missing keeps the files and the run exits `3`
- Only a set that extracted successfully has its volumes removed as a normal cleanup; failed extractions are staged and cleaned up so partial output is never validated or moved
- Video validation requires ffmpeg for full reliability. Truncation checks compare how far the stream demuxes against the declared duration (including RIFF/AVI header frame counts). MPEG-PS (`.mpg`) and MPEG-TS (`.ts`) containers carry no total declared duration, so a "healthy" verdict for those containers means "demuxed without error", not "complete". Non-fatal Matroska/EBML stderr messages are logged and included in the verdict detail without deleting the file
- A recovery record is written before any removal or move. If that record cannot be prepared, the original stays. If the move finishes and the completion record cannot be written, the prepared record remains and the run exits `3` (`recovery_unconfirmed`)

## Decision matrix

A manual run means "clean now". Human text and `--json` use the same reason. Dry-run wording uses the removal verb (Quarantine, Trash, or Delete), never "Skip" for something the live run removes.

| Reason | Action | Live exit |
|--------|--------|-----------|
| `download_incomplete` | removed | 0 |
| `video_still_writing` | kept | 3 |
| `archive_still_writing` | kept | 3 |
| `archive_volume_missing` | removed | 0 |
| `archive_password` | removed | 0 |
| `video_ok` | moved | 0 |

### Race Condition Prevention
- Folder state re-verified immediately before deletion
- Double-check pattern prevents unsafe deletions

### Resource Limits
- Dynamic timeouts based on file size
- Recursion depth limits (default `20` levels; `max_subfolder_depth`)
- Memory-bounded failure tracking
- Global runtime limit (default `48` hours; `max_runtime_hours`)

### Disk Space & Archive Bomb Protection
- Enforces configurable `max_archive_entries` (default `50000`) and `max_decompression_ratio` (default `100` above `1 GiB` against actual archive disk size) before extracting, holding bomb-limit violations under `archive_bomb_limit`
- Checks 1.1x the unpacked size from the 7-Zip listing plus 100 MiB free before extraction (falls back to 3x archive size when the listing gives no sizes)
- Partial extractions are isolated in a staging directory and cleaned up on failure

### Process Safety
- Subprocesses run isolated in POSIX process groups (`killpg`) or Windows Job Objects (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) and are terminated on stall (`tool_stall_seconds`), total cap timeout, or immediate `Ctrl+C`
- Activity-monitored waits track output pipes, temp files, extraction staging folders, and child `io_counters()`
- Positive damage evidence (Invariant I11): damage deletions and `damaged` reports require explicit `ToolEvidence` classified as `positive_damage`; ambiguous tool failures, `par2` exit 4, and cancellations hold items for retry
- Directory `fsync()` and `EXDEV`-safe temp-file moves preserve durability across crashes and cross-filesystem relocations

## Dry-Run Mode

Preview all operations without making changes:

```bash
unpackr --source "G:\Downloads" --destination "G:\Videos" --dry-run
```

All operations logged with `[DRY-RUN]` prefix. No files moved or deleted.

## Logging

Every run creates a timestamped log in the per-user state folder (`~/.local/state/unpackr/logs/` on Linux, `~/Library/Logs/unpackr/logs/` on macOS, `%LOCALAPPDATA%\unpackr\logs\` on Windows; or your custom `log_folder` when absolute):

```
~/.local/state/unpackr/logs/unpackr-20261208-143022.log
```

Logs include:
- All operations (extract, move, delete)
- Errors and warnings
- Video health check results with reasons
- Safety interventions (timeouts, stuck detection)

## Security

### Path Traversal Protection
Archives validated before extraction. Rejects:
- Paths containing `..`
- Absolute paths
- Paths escaping target directory

### Command Injection Prevention
All subprocess calls use array form, not shell strings.

### Buffer Overflow Protection
Large operations use temp files instead of pipes.

## PAR2 And Archives

- Pure-Python PAR 2.0 index inspection (`src/unpackr/core/par2_index.py`) and `.sfv` manifest parsing detect missing final volumes, match obfuscated volumes by 16 KiB MD5 during dry-run and live preflight, predict repairability (`par2_repair_expected`), and narrow multi-set `par2` candidate lists without `*` cross-contamination whenever every unrecognized file is accounted for.
- PAR2 runs first, once per Recovery Set ID, and falls back to `*` whenever unidentified/corrupt-header files could still belong to a set.
- PAR2 never removes anything and exit code `4` ("insufficient critical data") holds unjudged sets rather than deleting them. When archives are present, extraction runs and 7-Zip's CRC check decides whether a set is good. Without par2 installed, archives still extract.
- Archive volumes and `.par2` files are removed only after their set extracted cleanly (`extraction_verified`, enforced by invariant I3, which also recognises split volumes such as `.r00`, `.7z.001`, `.z01`). The archive step refuses to remove anything when no remover is configured, rather than falling back to a permanent delete.
- 7-Zip runs with `-p-`, so a password-protected archive fails at once (`archive_password`) instead of waiting at a prompt.
