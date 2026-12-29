"""
Subcommands: ``unpackr runs``, ``unpackr restore``, ``unpackr purge``, and ``unpackr update``.

They are dispatched before the main argument parser so the main command keeps
its positional ``source destination`` form.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from unpackr.core.remover import list_runs, purge_runs, restore_run, run_recovery_unresolved, validate_run_id
from unpackr.core.run_lock import RunLock
from unpackr.utils.presentation import argument_parser_kwargs, format_bytes, quote_cli_path
from unpackr.utils.updater import run_update

SUBCOMMANDS = ("runs", "restore", "purge", "update")


def _source(value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"source directory not found: {value}")
    return path


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {parsed}")
    return parsed


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except AttributeError, ValueError:
        return False


def build_subcommand_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        **argument_parser_kwargs(),
        prog="unpackr",
        description="Inspect, undo, purge, or update Unpackr.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    parser_color = argument_parser_kwargs()

    runs = sub.add_parser("runs", **parser_color, help="List recent runs with their actions and quarantined size")
    runs.add_argument("--source", "-s", required=True, type=_source, help="Source directory the runs processed")
    runs.add_argument("--limit", type=_non_negative_int, help="Maximum number of recent runs to display")
    runs.add_argument("--run-id", help="Inspect one specific run id")
    runs.add_argument("--json", action="store_true", help="Print JSON")

    restore = sub.add_parser(
        "restore",
        **parser_color,
        help="Put quarantined files back and move videos back from the destination",
        description=(
            "Restore one run. Quarantined files return to their original paths and moved videos return "
            "from the destination when they are unchanged. Files sent to the system trash or deleted "
            "permanently are listed but cannot be restored here."
        ),
    )
    restore.add_argument("run_id", help="Run id from `unpackr runs`, or 'latest'")
    restore.add_argument("--source", "-s", required=True, type=_source, help="Source directory the run processed")
    restore.add_argument("--path", help="Only restore paths matching this glob (for example '*Movie*')")
    restore.add_argument("--dry-run", action="store_true", help="Show what would be restored without moving files")
    restore.add_argument("--json", action="store_true", help="Print JSON")

    purge = sub.add_parser(
        "purge",
        **parser_color,
        help="Remove quarantined run directories (respects incomplete recovery records)",
        description=(
            "Delete quarantined files for old runs or a specific run id. Runs with unresolved prepared "
            "recovery records are always spared so restore remains safe."
        ),
    )
    purge.add_argument("--source", "-s", required=True, type=_source, help="Source directory the runs processed")
    scope = purge.add_mutually_exclusive_group()
    scope.add_argument("--older-than", type=_non_negative_int, metavar="DAYS", help="Purge runs older than DAYS")
    scope.add_argument("--run-id", help="Purge one specific run id")
    scope.add_argument("--all", action="store_true", help="Purge all resolved quarantined runs")
    purge.add_argument("--dry-run", action="store_true", help="Show what would be purged without deleting files")
    purge.add_argument("--yes", "-y", action="store_true", help="Confirm purge without interactive prompt")
    purge.add_argument("--json", action="store_true", help="Print JSON")

    update = sub.add_parser(
        "update",
        **argument_parser_kwargs(),
        help="Check for or install the latest checksummed release from GitHub",
        description=(
            "Contact GitHub releases on demand to check for a newer version of Unpackr, "
            "or download, verify SHA-256 checksums, and install it."
        ),
    )
    update.add_argument("--check", action="store_true", help="Check only; print current vs latest and exit")
    update.add_argument("--yes", "-y", action="store_true", help="Confirm installation without prompting")
    update.add_argument("--json", action="store_true", help="Print JSON")

    return parser


def _human_mb(size: int) -> str:
    return format_bytes(size)


def _handle_runs(args: argparse.Namespace, write: Any) -> int:
    infos = list_runs(args.source)
    if args.run_id:
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            if args.json:
                write(json.dumps({"run_id": args.run_id, "error": str(exc)}, indent=2))
            else:
                write(str(exc))
            return 1
        infos = [i for i in infos if i.run_id == args.run_id]
        if not infos:
            msg = f"No recorded run with id {args.run_id!r} in {args.source}"
            if args.json:
                write(json.dumps({"run_id": args.run_id, "error": msg}, indent=2))
            else:
                write(msg)
            return 1
    elif args.limit is not None and args.limit > 0:
        infos = infos[: args.limit]
    elif args.limit == 0:
        infos = []

    if args.json:
        write(
            json.dumps(
                [
                    {
                        "run_id": i.run_id,
                        "journal": str(i.journal),
                        "counts": i.counts,
                        "quarantine_files": i.quarantine_files,
                        "quarantine_bytes": i.quarantine_bytes,
                        "recovery_unresolved": run_recovery_unresolved(args.source, i.run_id),
                    }
                    for i in infos
                ],
                indent=2,
            )
        )
        return 0
    if not infos:
        write(f"No runs recorded in {args.source}")
        return 0
    total_q_files = 0
    total_q_bytes = 0
    q_runs = 0
    for i in infos:
        counts = ", ".join(f"{k} {v}" for k, v in sorted(i.counts.items())) or "no actions"
        file_word = "file" if i.quarantine_files == 1 else "files"
        held = (
            f"{i.quarantine_files} {file_word}, {_human_mb(i.quarantine_bytes)} in quarantine"
            if i.quarantine_files
            else ""
        )
        unresolved_tag = " [incomplete recovery]" if run_recovery_unresolved(args.source, i.run_id) else ""
        if i.quarantine_files:
            total_q_files += i.quarantine_files
            total_q_bytes += i.quarantine_bytes
            q_runs += 1
        write(f"{i.run_id}  {counts}" + (f"  ({held})" if held else "") + unresolved_tag)
    if q_runs > 1:
        total_word = "file" if total_q_files == 1 else "files"
        write(f"Total in quarantine: {total_q_files} {total_word}, {_human_mb(total_q_bytes)} across {q_runs} runs")
    return 0


def _handle_purge(parser: argparse.ArgumentParser, args: argparse.Namespace, write: Any) -> int:
    if args.older_than is None and not args.run_id and not args.all:
        parser.error("pass one of --older-than DAYS, --run-id ID, or --all")
    if args.run_id:
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            if args.json:
                write(json.dumps({"dry_run": args.dry_run, "error": str(exc)}, indent=2))
            else:
                write(str(exc))
            return 1

    preview = purge_runs(
        args.source,
        older_than_days=args.older_than,
        run_id=args.run_id,
        purge_all=bool(args.all),
        dry_run=True,
    )
    if not args.dry_run and preview.purged_runs and not args.yes:
        confirmed = False
        if _stdin_is_tty() and not args.json:
            try:
                ans = input(
                    f"Purge {len(preview.purged_runs)} run(s) ({_human_mb(preview.bytes_freed)})? [y/N]: "
                ).strip()
                confirmed = ans.lower() in ("y", "yes")
            except EOFError:
                confirmed = False
        if not confirmed:
            msg = "purge aborted: confirmation required (pass --yes for non-interactive runs)"
            if args.json:
                write(json.dumps({"dry_run": False, "error": msg}, indent=2))
            else:
                write(msg)
            return 1

    result = preview
    if not args.dry_run and preview.purged_runs:
        lock = RunLock(args.source)
        if not lock.acquire():
            holder = lock.holder()
            msg = (
                f"another unpackr run is working on {args.source}"
                + (f" (pid {holder})" if holder else "")
                + f" (lock: {lock.path})"
            )
            if args.json:
                write(json.dumps({"dry_run": False, "error": msg}, indent=2))
            else:
                write(msg)
            return 1
        try:
            result = purge_runs(
                args.source,
                older_than_days=args.older_than,
                run_id=args.run_id,
                purge_all=bool(args.all),
                dry_run=False,
            )
        finally:
            lock.release()

    if args.json:
        write(
            json.dumps(
                {
                    "dry_run": bool(args.dry_run),
                    "purged_runs": result.purged_runs,
                    "bytes_freed": result.bytes_freed,
                    "skipped_unresolved": result.skipped_unresolved,
                },
                indent=2,
            )
        )
        return 0

    verb = "Would purge" if args.dry_run else "Purged"
    if result.purged_runs:
        write(f"{verb} {len(result.purged_runs)} run(s) ({_human_mb(result.bytes_freed)})")
        for rid in result.purged_runs:
            write(f"  - {rid}")
    else:
        write("No eligible quarantined runs to purge.")
    if result.skipped_unresolved:
        write(f"Spared {len(result.skipped_unresolved)} run(s) with incomplete recovery records:")
        for rid in result.skipped_unresolved:
            write(f"  * {rid}")
    return 0


def run_subcommand(argv: list[str]) -> int:
    parser = build_subcommand_parser()
    args = parser.parse_args(argv)
    write = print

    if args.command == "runs":
        return _handle_runs(args, write)
    if args.command == "purge":
        return _handle_purge(parser, args, write)
    if args.command == "update":
        return run_update(
            check_only=bool(args.check),
            assume_yes=bool(args.yes),
            json_output=bool(args.json),
            write=write,
        )

    run_id = args.run_id
    if run_id == "latest":
        infos = list_runs(args.source)
        if not infos:
            msg = f"No runs recorded in {args.source}"
            if args.json:
                write(json.dumps({"run_id": run_id, "dry_run": args.dry_run, "error": msg}, indent=2))
            else:
                write(msg)
            return 1
        run_id = infos[0].run_id

    lock: RunLock | None = None
    if not args.dry_run:
        lock = RunLock(args.source)
        if not lock.acquire():
            holder = lock.holder()
            msg = (
                f"another unpackr run is working on {args.source}"
                + (f" (pid {holder})" if holder else "")
                + f" (lock: {lock.path})"
            )
            if args.json:
                write(json.dumps({"run_id": run_id, "dry_run": args.dry_run, "error": msg}, indent=2))
            else:
                write(msg)
            return 1
    try:
        result = restore_run(args.source, run_id, path_glob=args.path, dry_run=args.dry_run)
    except (FileNotFoundError, ValueError) as e:
        if args.json:
            write(json.dumps({"run_id": run_id, "dry_run": args.dry_run, "error": str(e)}, indent=2))
        else:
            write(str(e))
            write(f"Run `unpackr runs --source {quote_cli_path(args.source)}` to see recorded run IDs.")
        return 1
    finally:
        if lock is not None:
            lock.release()

    if args.json:
        payload: dict[str, Any] = {
            "run_id": run_id,
            "dry_run": args.dry_run,
            "restored": result.restored,
            "skipped": result.skipped,
        }
        if result.generated:
            payload["generated"] = result.generated
        write(json.dumps(payload, indent=2))
    else:
        verb = "Would restore" if args.dry_run else "Restored"
        if args.path and not result.restored and not result.skipped and not result.generated:
            write(f"No entries in run {run_id} matched --path {args.path!r}")
        else:
            write(f"{verb} {len(result.restored)} item(s) from run {run_id}")
        for line in result.restored:
            write(f"  + {line}")
        if result.skipped:
            write(f"Skipped {len(result.skipped)}:")
            for line in result.skipped:
                write(f"  - {line}")
        if result.generated:
            write(f"Generated extras kept separate ({len(result.generated)}):")
            for line in result.generated:
                write(f"  * {line}")
    return 0
