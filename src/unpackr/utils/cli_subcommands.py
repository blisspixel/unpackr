"""
Subcommands: ``unpackr runs``, ``unpackr restore``, and ``unpackr update``.

They are dispatched before the main argument parser so the main command keeps
its positional ``source destination`` form.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from unpackr.core.remover import list_runs, restore_run
from unpackr.core.run_lock import RunLock
from unpackr.utils.presentation import argument_parser_kwargs, format_bytes, quote_cli_path
from unpackr.utils.updater import run_update

SUBCOMMANDS = ("runs", "restore", "update")


def _source(value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"source directory not found: {value}")
    return path


def build_subcommand_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        **argument_parser_kwargs(),
        prog="unpackr",
        description="Inspect, undo, or update Unpackr.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    parser_color = argument_parser_kwargs()

    runs = sub.add_parser("runs", **parser_color, help="List recent runs with their actions and quarantined size")
    runs.add_argument("--source", "-s", required=True, type=_source, help="Source directory the runs processed")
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


def run_subcommand(argv: list[str]) -> int:
    args = build_subcommand_parser().parse_args(argv)
    write = print

    if args.command == "runs":
        infos = list_runs(args.source)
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
            if i.quarantine_files:
                total_q_files += i.quarantine_files
                total_q_bytes += i.quarantine_bytes
                q_runs += 1
            write(f"{i.run_id}  {counts}" + (f"  ({held})" if held else ""))
        if q_runs > 1:
            total_word = "file" if total_q_files == 1 else "files"
            write(f"Total in quarantine: {total_q_files} {total_word}, {_human_mb(total_q_bytes)} across {q_runs} runs")
        return 0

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
        write(
            json.dumps(
                {"run_id": run_id, "dry_run": args.dry_run, "restored": result.restored, "skipped": result.skipped},
                indent=2,
            )
        )
    else:
        verb = "Would restore" if args.dry_run else "Restored"
        if args.path and not result.restored and not result.skipped:
            write(f"No entries in run {run_id} matched --path {args.path!r}")
        else:
            write(f"{verb} {len(result.restored)} item(s) from run {run_id}")
        for line in result.restored:
            write(f"  + {line}")
        if result.skipped:
            write(f"Skipped {len(result.skipped)}:")
            for line in result.skipped:
                write(f"  - {line}")
    return 0
