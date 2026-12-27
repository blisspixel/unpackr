"""Child-only hooks for the compact abrupt-Undo matrix. Synthetic fixtures only."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from unpackr.core.config import Config
from unpackr.core.file_handler import FileHandler
from unpackr.core.remover import Remover, RunJournal, list_runs, restore_run
from unpackr.utils.run_state import RunState, default_state_path

FIRST = "20010101-000000Z"
SECOND = "20010101-000001Z"


def video_paths(folder: Path, count: int) -> list[Path]:
    return [folder / f"film_{index:03d}.mkv" for index in range(count)]


def volume_paths(folder: Path, count: int) -> list[Path]:
    return [folder / f"volume_{index:03d}.rar" for index in range(count)]


def process(library: Path, cut: str, order: str, resume: bool, video_count: int, volume_count: int) -> None:
    source = Path.cwd() / "input"
    folder = source / "release"
    state = RunState.load(default_state_path(source))
    state.configure(source, library)
    if state.is_completed(folder):
        return
    handler = FileHandler(Config())
    run_id = SECOND if resume else FIRST
    remover = Remover("quarantine", source_root=source, run_id=run_id)
    handler.remover = remover
    # Model a generated repair result that is not one of the originals.
    repaired = folder / "repaired.vol"
    if not repaired.exists():
        repaired.write_bytes(b"synthetic repair")

    side = ""
    target_label = ""
    target_index = 1
    if cut:
        side, _, label = cut.partition("-")
        target_label, _, raw_index = label.partition("@")
        target_index = int(raw_index or 1)
    counts: dict[str, int] = {}

    def boundary(label: str, operation, *args, **kwargs):
        if label != target_label:
            return operation(*args, **kwargs)
        if side == "before":
            counts[label] = counts.get(label, 0) + 1
            if counts[label] == target_index:
                os._exit(83)
            return operation(*args, **kwargs)
        result = operation(*args, **kwargs)
        if side == "after":
            counts[label] = counts.get(label, 0) + 1
            if counts[label] == target_index:
                os._exit(83)
        return result

    prepare = RunJournal.prepare
    append = RunJournal._append
    rename = os.rename
    unlink = Path.unlink
    active_paths: set[Path] = set()
    action = ""

    def rename_record(src, dst, *args, **kwargs):
        if Path(src) in active_paths:
            return boundary(f"{action}-rename", rename, src, dst, *args, **kwargs)
        return rename(src, dst, *args, **kwargs)

    def unlink_record(path, *args, **kwargs):
        if Path(path).parent.name == f"{run_id}.pending" and Path(path).suffix == ".json":
            return boundary(f"{action}-unpend", unlink, path, *args, **kwargs)
        return unlink(path, *args, **kwargs)

    for action in order.split(","):
        active_paths = set(
            video_paths(folder, video_count) if action == "move" else volume_paths(folder, volume_count)
        )
        with (
            patch.object(
                RunJournal, "prepare", lambda *args, action=action: boundary(f"{action}-prepare", prepare, *args)
            ),
            patch.object(
                RunJournal, "_append", lambda *args, action=action: boundary(f"{action}-append", append, *args)
            ),
            patch.object(os, "rename", rename_record),
            patch.object(Path, "unlink", unlink_record),
        ):
            for path in sorted(active_paths):
                if action == "move" and path.exists():
                    assert handler.move_file(path, library)
                if action == "hold" and path.exists():
                    assert remover.remove(path, "archive_cleanup") == "quarantine"
    boundary("checkpoint", state.mark_completed, folder)


def main() -> None:
    token, path, mode, cut, order, raw_videos, raw_volumes = sys.argv[1:]
    video_count, volume_count = int(raw_videos), int(raw_volumes)
    library = Path(path).resolve()
    for root in (Path.cwd(), library):
        if len(token) != 32 or (root / ".fixture").read_text(encoding="ascii") != token:
            raise RuntimeError("not a marked synthetic workspace")
    source = Path.cwd() / "input"
    if mode == "start":
        process(library, cut, order, False, video_count, volume_count)
        return
    runs = list_runs(source)
    if mode == "resume":
        process(library, "", order, True, video_count, volume_count)

    def restore_all() -> tuple[list[str], list[str]]:
        restored, skipped = [], []
        for info in list_runs(source):
            result = restore_run(source, info.run_id)
            restored.extend(result.restored)
            skipped.extend(result.skipped)
        return restored, skipped

    restored, skipped = restore_all()
    repeat_restored, repeat_skipped = restore_all()
    print(
        json.dumps(
            {
                "before": [run.run_id for run in runs],
                "restored": restored,
                "skipped": skipped,
                "repeat_restored": repeat_restored,
                "repeat_skipped": repeat_skipped,
            }
        )
    )


if __name__ == "__main__":
    main()
