# Exit Codes And Machine Output

Stable contracts for CI and automation. Prefer machine JSON when available.

## Summary

| Command | `0` | `1` | `2` |
|---------|-----|-----|-----|
| `unpackr` | Completed or clean user abort before work | Setup/runtime failure | argparse usage error (`3`: completed with items needing attention) |
| `unpackr-doctor` | Ready (`status=ready`) | Blocked (`status=blocked`) | argparse usage error |
| `vhealth` | Completed scan | Invalid input / runtime failure | argparse usage error |

## unpackr

| Code | When |
|------|------|
| `0` | Successful processing; dry-run finished; user cancelled countdown; process-conflict abort before work; first `Ctrl+C` graceful stop (held items recorded) |
| `1` | Invalid/missing config; path validation failure; logging setup failure; another run holds `<source>/.unpackr-lock` (`run_locked`); missing required tools; scan/preflight failure; initialization failure; second `Ctrl+C` force-abort |
| `2` | Invalid CLI arguments (argparse) |
| `3` | Live run completed, but some items need attention: an archive set was kept because of the machine (disk full, timeout, 7-Zip missing or failing) or an active writer (`archive_still_writing`), an archive was blocked for unsafe paths; a release contained bait; a video was still being written (`video_still_writing`); a move finished before its recovery record did (`recovery_unconfirmed`); or par2 could not judge a release with unrecognized files (possibly renamed volumes). Details are in `errors`. Damaged downloads that were removed are listed in `damaged` and do not change the exit code. A dry run that predicts `video_still_writing` or `archive_still_writing` still exits `0`. |

### Structured run summary (`--json`)

```bash
unpackr --source "~/Downloads" --destination "~/Videos" --dry-run --json
```

When `--json` is set, stdout carries only a single JSON object, printed after the run, so `unpackr --json ... | jq` works; the banner, progress and summary screen go to stderr. The object includes:

- `timestamp_utc`, `tool`, `version`
- `exit_code`, `status` (`completed` \| `completed_with_errors` \| `cancelled` \| `failed` \| `planned`). Another run already working on the same source is `failed` (exit `1`) with `run_locked`.
- `dry_run`, `cancelled`
- `paths.source`, `paths.destination`
- `counts.*` processing counters
- `damaged`: downloads found damaged this run and removed as junk (corrupt or truncated videos, archives with CRC errors, releases PAR2 could not repair); worth downloading again
- `errors`, `warnings`, `recommended_actions`

Entries in `errors` and `warnings` start with a reason code in brackets, then `folder/item: detail`:

| Reason code | Level | Meaning |
|-------------|-------|---------|
| `archive_volume_missing` | warning | A numbered volume is missing and PAR2 could not rebuild it: the set is junk, removed and listed in `damaged` |
| `archive_unlistable` | warning | 7-Zip could not list the archive (missing volume, damage or password); junk, removed and listed in `damaged` |
| `archive_incomplete` | warning | Extraction stopped at a missing or cut-short volume; junk, removed and listed in `damaged` |
| `archive_password` | warning | Password-protected; junk, removed and listed in `damaged` |
| `archive_timeout`, `disk_space_low`, `archive_extract_failed` | error | Extraction did not finish; kept |
| `archive_unsafe_paths` | error | Entries would extract outside the folder; blocked |
| `archive_bomb_limit` | error | Archive listing exceeded `max_archive_entries` or `max_decompression_ratio`; held for review |
| `archive_loop_limit` | error | Folder archive-set extraction hit `archive_extraction_loop_limit`; remaining sets held |
| `archive_corrupt` | warning | CRC or data error; treated as junk and listed in `damaged` |
| `par2_damaged` | warning | PAR2 says the data is damaged beyond repair; with archives, 7-Zip's CRC check still decides; without, the release is junk and listed in `damaged` |
| `par2_timeout`, `par2_tool_error`, `par2_unavailable` | warning or error | par2 could not judge the data (timed out, tool error, not installed). A warning when extraction went ahead cleanly; an error when a repairable archive failed CRC after a PAR2 timeout/tool error or when unrecognized files (possibly renamed volumes) were kept |
| `video_check_timeout` | error | ffmpeg metadata probe or full read check timed out; video is kept for retry and the run exits `3` |
| `archive_dangerous_member` | error | The archive contains an executable, script or shortcut; not extracted |
| `security_executable`, `security_dangerous_ext`, `security_double_extension`, `security_bidi_name`, `security_suspicious_subtitle` | error | Bait file removed; its release fails |
| `folder_failed_security` | error | Release contained bait; nothing was moved from it |
| `security_rename_script`, `security_known_marker` | warning | Removed, but the release continues |
| `download_incomplete` | warning | Unfinished download files (`.part`, `.!qB` ...) removed as junk |
| `archive_still_writing` | error | Archive volume kept because it changed during the check or a process still has it open (including paused writers with old mtimes). Live exit `3`. Dry run exits `0` |
| `video_still_writing` | error | Final-name video kept because it changed during the check or a process still has it open. Live exit `3`. Dry run exits `0` |
| `recovery_unconfirmed` | error | A move finished before its completion record was written. The prepared record can still be restored. Live exit `3` |
| `par2_rename_pending` | warning | Dry run only: unrecognised files next to PAR2 may be renamed volumes; decided during the live run |
| `disc_structure_kept` | warning | `VIDEO_TS`/`BDMV` release kept whole |
| `run_locked` | error | Another run holds `<source>/.unpackr-lock` |
| `layout_unparsed` | warning | Name did not fit `output_layout`; moved with the flat layout |
| `renamed_deobfuscated` | item | Obfuscated video name replaced with the release name |
| `subtitle_moved` | item | Subtitle moved next to its video |
| `video_move_failed` | warning | A valid video could not be moved |
| `no_videos_kept` | warning | Videos were found but every one was removed as a preview, sample or damaged file |

A dry run reports problems it can predict (for example `archive_volume_missing`) as warnings and exits `0`.

### Removal block

Live runs add `removal`: `mode`, `run_id`, `journal`, `quarantine_path`, `quarantined_files`, `quarantined_bytes`, `removed_files`, `removed_bytes`, `trashed_files`, `retention_days` and `restore_command`. When anything was quarantined, `recommended_actions` starts with the restore command.

### Run subcommands

| Command | Exit |
|---------|------|
| `unpackr runs --source DIR [--limit N] [--run-id ID] [--json]` | `0` (`[incomplete recovery]` / `recovery_unresolved` marks unfinished recovery sidecars) |
| `unpackr restore RUN_ID\|latest --source DIR [--path GLOB] [--dry-run] [--json]` | `0` when the run has a journal or recovery sidecars (skipped items are listed), `1` when that run is missing or no runs exist |
| `unpackr purge --source DIR (--older-than DAYS \| --run-id ID \| --all) [--dry-run] [--yes] [--json]` | `0` when eligible resolved runs are purged/previewed (unresolved recovery runs are spared), `1` on invalid run ID, aborted confirmation, or lock contention |
| `unpackr update [--check] [--yes] [--json]` | `0` when up to date, check succeeded, cancelled, or verified update installed; `1` on network, verification, or install error |

### Per-file items

Runs with `--json` also include `items` (one entry per file decision) and `item_counts` (totals per action). `--report FILE` writes the same items as JSON Lines, one `{"type": "item", ...}` object per line followed by a `{"type": "summary", ...}` line with the run summary.

```json
{"path": "Movie.One/Movie.One.mkv", "folder": "Movie.One", "action": "moved",
 "reason_code": "video_ok", "detail": "14.0s", "bytes": 5321113,
 "destination": "/videos/Movie.One.mkv", "planned": false, "inferred": false,
 "evidence": null}
```

| Field | Meaning |
|-------|---------|
| `path` | Path relative to the source directory |
| `folder` | Top-level folder under the source (empty for loose files) |
| `action` | `moved`, `deleted`, `extracted`, `kept`, `skipped` or `blocked` |
| `reason_code` | Why, for example `video_ok`, `video_too_short`, `video_truncated`, `sample_with_full_version`, `archive_extracted`, `archive_volume_missing`, `archive_password`, `junk_extension`, `par2_cleanup`, `download_incomplete`, `not_processed` |
| `detail` | Human-readable specifics (duration, missing volume names) |
| `bytes` | Size before the run |
| `destination` | Final path for moved videos |
| `planned` | `true` in `--dry-run` output |
| `disposal` | For live `deleted` items: `quarantine`, `trash` or `permanent` |
| `inferred` | `true` when the action was reconciled at the end of the run rather than recorded at the decision point (for example a junk file removed together with its folder) |

Every file present in the source when the run starts has exactly one item. Files created during the run (extracted videos) appear too, under their extracted path. A dry run on an unchanged tree reports the same actions as the following live run for every file present before the run: it runs the same read-only archive checks (missing volume, listing, password, unsafe contents) and plans folder cleanup the same way. The exceptions are live-only results: videos that fail validation, archives that fail their CRC check, and PAR2 repairs; extracted files only exist during the live run. `--show-plan --json` includes `plan`, a folder-level list (`process`, `keep`, `delete`, `validate_video`); per-file items come from `--dry-run --json`.

## unpackr-doctor

| Code | When |
|------|------|
| `0` | No blocking issues (`status: "ready"`) |
| `1` | One or more blocking issues (`status: "blocked"`) |
| `2` | Invalid CLI arguments |

JSON contract: [DOCTOR_JSON.md](DOCTOR_JSON.md).

CI example:

```bash
unpackr-doctor --json > doctor.json
python -c "import json,sys; d=json.load(open('doctor.json')); sys.exit(0 if d['exit_code']==0 and d['counts']['issues']==0 else 1)"
```

## vhealth

| Code | When |
|------|------|
| `0` | Scan finished (including read-only and delete-enabled modes) |
| `1` | Missing/invalid path; invalid config; uncaught runtime error; Ctrl+C |
| `2` | Invalid CLI arguments |

```bash
vhealth --version
vhealth "~/Videos" --min-resolution 720p
vhealth "~/Videos" --incremental
vhealth "~/Videos" --incremental --recheck
```

`vhealth --json` `counts` also includes `checked_fresh` and `reused_from_ledger` alongside `healthy`, `corrupt`, `samples`, `low_quality`, `duplicates`, `potential_duplicates`, `held`, and `deleted`, plus top-level additive details `duplicate_pairs`, `potential_duplicate_pairs`, `deleted`, and `removal` (when a remover is active).

## Versioning

Package version is defined in `src/unpackr/version.py` and shown by `unpackr --version`, `unpackr-doctor --version`, `vhealth --version`, and in machine JSON `version`.
