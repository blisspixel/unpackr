"""Child-only hooks for test_abrupt_undo. Never point the fixture at a real library."""

import errno
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from unpackr.core.archive_processor import ArchiveProcessor
from unpackr.core.config import Config
from unpackr.core.file_handler import FileHandler
from unpackr.core.remover import Remover, RunJournal, list_runs, restore_run
from unpackr.utils.defensive import ErrorRecovery
from unpackr.utils.run_state import RunState, default_state_path

FIRST = "20010101-000000Z"
SECOND = "20010101-000001Z"


def process(library: Path, cut: str, order: str, resume: bool) -> None:
    source = Path.cwd() / "input"
    folder = source / "release"
    video = folder / "film.mkv"
    note = folder / "note.nfo"
    state = RunState.load(default_state_path(source))
    state.configure(source, library)
    if state.is_completed(folder):
        return
    handler = FileHandler(Config())
    remover = Remover("quarantine", source_root=source, run_id=SECOND if resume else FIRST)
    handler.remover = remover
    # Model an already generated repair, outside the set of original files.
    repaired = folder / "repaired.vol"
    if not repaired.exists():
        repaired.write_bytes(b"synthetic repair")

    def boundary(label, operation, *args, **kwargs):
        if cut == f"before-{label}":
            os._exit(83)
        result = operation(*args, **kwargs)
        if cut == f"after-{label}":
            os._exit(83)
        return result

    prepare = RunJournal.prepare
    append = RunJournal._append
    rename = os.rename
    unlink = Path.unlink
    replace = Path.replace
    remove = os.unlink
    copy = ErrorRecovery._relocate_to_temp

    def rename_record(src, dst, *args, **kwargs):
        if Path(src) not in (video, note):
            return rename(src, dst, *args, **kwargs)
        if Path(src) == video and cross and library.stat().st_dev == folder.stat().st_dev:
            raise OSError(errno.EXDEV, "exercise staged copy")
        return boundary(f"{action}-rename", rename, src, dst, *args, **kwargs)

    def unlink_record(path, **kwargs):
        if path.parent.name == f"{FIRST}.pending" and path.suffix == ".json":
            return boundary(f"{action}-unpend", unlink, path, **kwargs)
        return unlink(path, **kwargs)

    def remove_source(path, *args, **kwargs):
        if Path(path) == video:
            return boundary("unlink", remove, path, *args, **kwargs)
        return remove(path, *args, **kwargs)

    def publish(path, target):
        if Path(target) == library / "film_1.mkv":
            return boundary("publish", replace, path, target)
        return replace(path, target)

    cross = cut.split("-")[-1] in {"copy", "publish", "unlink"}
    for action in order.split(","):
        with (
            patch.object(
                RunJournal, "prepare", lambda *args, action=action: boundary(f"{action}-prepare", prepare, *args)
            ),
            patch.object(
                RunJournal, "_append", lambda *args, action=action: boundary(f"{action}-append", append, *args)
            ),
            patch.object(os, "rename", rename_record),
            patch.object(Path, "unlink", unlink_record),
            patch.object(Path, "replace", publish),
            patch.object(os, "unlink", remove_source),
            patch.object(ErrorRecovery, "_relocate_to_temp", staticmethod(lambda *args: boundary("copy", copy, *args))),
        ):
            if action == "move" and video.exists():
                assert handler.move_file(video, library)
            if action == "hold" and note.exists():
                assert remover.remove(note, "junk_extension") == "quarantine"
    boundary("checkpoint", state.mark_completed, folder)


def process_batch(library: Path, cut: str, spec: dict, resume: bool) -> None:
    """Process a multi-file synthetic batch with an optional abrupt exit on one targeted action."""
    source = Path.cwd() / "input"
    folder = source / "release"
    state = RunState.load(default_state_path(source))
    state.configure(source, library)
    if state.is_completed(folder):
        return

    config = Config()
    handler = FileHandler(config)
    remover = Remover("quarantine", source_root=source, run_id=SECOND if resume else FIRST)
    handler.remover = remover

    par2_mode = spec.get("par2_mode", "synthetic")
    if par2_mode == "real":
        ap = ArchiveProcessor(config)
        ap.remover = remover
        if not resume:
            assert ap.process_par2_files(folder)
    elif spec.get("record_generated", True):
        repaired = folder / "repaired.vol"
        if not repaired.exists():
            repaired.write_bytes(b"synthetic repair")
            remover.record_generated(repaired, "synthetic_repair")

    target_index = spec.get("target_index")
    actions = spec.get("actions", [])

    def boundary(label, operation, *args, **kwargs):
        if cut == f"before-{label}":
            os._exit(83)
        result = operation(*args, **kwargs)
        if cut == f"after-{label}":
            os._exit(83)
        return result

    prepare = RunJournal.prepare
    append = RunJournal._append
    rename = os.rename
    unlink = Path.unlink
    replace = Path.replace
    remove = os.unlink
    copy = ErrorRecovery._relocate_to_temp
    cross = bool(spec.get("cross_device")) or cut.split("-")[-1] in {"copy", "publish", "unlink"}

    for idx, item in enumerate(actions):
        kind = item["kind"]
        target_file = source / item["rel"]
        if not target_file.exists():
            continue
        if not resume and cut and target_index == idx:

            def rename_record(src, dst, *args, target_file=target_file, kind=kind, **kwargs):
                if Path(src) != target_file:
                    return rename(src, dst, *args, **kwargs)
                if kind == "move" and cross and library.stat().st_dev == folder.stat().st_dev:
                    raise OSError(errno.EXDEV, "exercise staged copy")
                return boundary(f"{kind}-rename", rename, src, dst, *args, **kwargs)

            def unlink_record(path, kind=kind, **kwargs):
                if path.parent.name == f"{FIRST}.pending" and path.suffix == ".json":
                    return boundary(f"{kind}-unpend", unlink, path, **kwargs)
                return unlink(path, **kwargs)

            def remove_source(path, *args, target_file=target_file, **kwargs):
                if Path(path) == target_file:
                    return boundary("unlink", remove, path, *args, **kwargs)
                return remove(path, *args, **kwargs)

            def publish(path, target, target_file=target_file):
                if Path(target).parent == library and target_file.stem in Path(target).stem:
                    return boundary("publish", replace, path, target)
                return replace(path, target)

            with (
                patch.object(
                    RunJournal, "prepare", lambda *args, kind=kind: boundary(f"{kind}-prepare", prepare, *args)
                ),
                patch.object(
                    RunJournal, "_append", lambda *args, kind=kind: boundary(f"{kind}-append", append, *args)
                ),
                patch.object(os, "rename", rename_record),
                patch.object(Path, "unlink", unlink_record),
                patch.object(Path, "replace", publish),
                patch.object(os, "unlink", remove_source),
                patch.object(
                    ErrorRecovery, "_relocate_to_temp", staticmethod(lambda *args: boundary("copy", copy, *args))
                ),
            ):
                if kind == "move":
                    assert handler.move_file(target_file, library)
                elif kind == "hold_dir":
                    assert remover.remove(target_file, "folder_cleanup") == "quarantine"
                else:
                    assert remover.remove(target_file, "junk_extension") == "quarantine"
        else:
            if kind == "move":
                assert handler.move_file(target_file, library)
            elif kind == "hold_dir":
                assert remover.remove(target_file, "folder_cleanup") == "quarantine"
            else:
                assert remover.remove(target_file, "junk_extension") == "quarantine"

    if not resume and cut in ("before-checkpoint", "after-checkpoint"):
        boundary("checkpoint", state.mark_completed, folder)
    else:
        state.mark_completed(folder)


def main() -> None:
    token, path, mode, cut, order = sys.argv[1:6]
    spec = json.loads(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else {}
    library = Path(path).resolve()
    for root in (Path.cwd(), library):
        if len(token) != 32 or (root / ".fixture").read_text(encoding="ascii") != token:
            raise RuntimeError("not a marked synthetic workspace")
    source = Path.cwd() / "input"
    if mode == "start":
        process(library, cut, order, False)
        return
    if mode == "batch-start":
        process_batch(library, cut, spec, False)
        return
    runs = list_runs(source)
    if mode == "resume":
        process(library, "", order, True)
    elif mode == "batch-resume":
        process_batch(library, "", spec, True)
    rename = os.rename

    def undo_rename(src, dst):
        rename(src, dst)
        if cut == f"undo-{Path(src).name}":
            os._exit(83)

    restored, skipped, generated = [], [], []
    with patch.object(os, "rename", undo_rename):
        for info in list_runs(source):
            result = restore_run(source, info.run_id)
            restored.extend(result.restored)
            skipped.extend(result.skipped)
            generated.extend(result.generated)
    print(
        json.dumps(
            {
                "before": [r.run_id for r in runs],
                "restored": restored,
                "skipped": skipped,
                "generated": generated,
            }
        )
    )


if __name__ == "__main__":
    main()
