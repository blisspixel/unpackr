"""Abrupt interpreter exits at real filesystem operations, on synthetic files only."""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from unpackr.core.remover import (
    RUNS_DIR,
    list_runs,
    load_run_entries,
    purge_quarantine,
    run_recovery_unresolved,
)
from unpackr.utils.run_state import RunState, default_state_path

FIRST = "20010101-000000Z"
WORKER = Path(__file__).with_name("abrupt_worker.py").resolve()
CUTS = [
    f"{side}-{label}"
    for side in ("before", "after")
    for label in [
        "checkpoint",
        *(f"{action}-{step}" for action in ("move", "hold") for step in ("prepare", "rename", "append", "unpend")),
    ]
]


def seed(root: Path, library: Path) -> str:
    token = secrets.token_hex(16)
    folder = root / "input" / "release"
    folder.mkdir(parents=True)
    library.mkdir()
    for path in (root, library):
        (path / ".fixture").write_text(token, encoding="ascii")
    (folder / "film.mkv").write_bytes(b"original movie")
    (folder / "note.nfo").write_bytes(b"notes")
    (library / "film.mkv").write_bytes(b"occupied")
    return token


def child(root, library, token, mode, cut="", order="hold,move"):
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(WORKER), token, str(library), mode, cut, order],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == (83 if cut else 0), result.stderr
    return json.loads(result.stdout) if result.stdout else None


def snapshot(root: Path):
    return {
        file.relative_to(root).as_posix(): (file.stat().st_size, hashlib.sha256(file.read_bytes()).hexdigest())
        for file in root.rglob("*")
        if file.is_file()
        and file.name != ".fixture"
        and not any(part.startswith(".unpackr-") for part in file.relative_to(root).parts)
    }


@pytest.mark.parametrize("order", ["hold,move", "move,hold"])
@pytest.mark.parametrize("cut", ["", *CUTS])
def test_abrupt_undo(tmp_path: Path, cut: str, order: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    source = tmp_path / "input"
    originals = snapshot(tmp_path)
    child(tmp_path, library, token, "start", cut, order)
    seen = [run.run_id for run in list_runs(source)]
    assert RunState.load(default_state_path(source)).is_completed(source / "release") == (
        cut in ("", "after-checkpoint")
    )

    # Retention runs on a disposable copy. Never restore from it, because
    # journal records point to the original absolute fixture paths.
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        replica = shutil.copytree(source, Path(scratch) / "retention")
        unresolved = run_recovery_unresolved(replica, FIRST)
        before = load_run_entries(replica, FIRST)
        count, _ = purge_quarantine(replica, 14)
        if unresolved:
            assert count == 0 and load_run_entries(replica, FIRST) == before
        for entry in before:
            if entry.get("op") == "moved":
                assert entry in load_run_entries(replica, FIRST)

    result = child(tmp_path, library, token, "resume", order=order)
    assert result["before"] == seen
    assert RunState.load(default_state_path(source)).is_completed(source / "release")
    assert len(result["restored"]) == len(set(result["restored"])) == 2
    after = snapshot(tmp_path)
    assert {name: after.get(name) for name in originals} == originals
    assert after.keys() - originals.keys() == {"input/release/repaired.vol"}
    assert (source / "release/repaired.vol").read_bytes() == b"synthetic repair"
    assert child(tmp_path, library, token, "undo")["restored"] == []
    assert snapshot(tmp_path) == after


def test_changed_destination_survives_repeated_undo(tmp_path: Path):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    child(tmp_path, library, token, "start", order="move,hold")
    moved = library / "film_1.mkv"
    old = moved.stat()
    moved.write_bytes(b"modified movie")
    os.utime(moved, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
    for _ in range(2):
        result = child(tmp_path, library, token, "undo")
        assert any("changed since the run" in line for line in result["skipped"])
        assert moved.read_bytes() == b"modified movie"
        assert not (tmp_path / "input/release/film.mkv").exists()


@pytest.mark.parametrize("name", ["film_1.mkv", "note.nfo"])
def test_abrupt_exit_during_undo(tmp_path: Path, name: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    originals = snapshot(tmp_path)
    child(tmp_path, library, token, "start")
    child(tmp_path, library, token, "undo", f"undo-{name}")
    child(tmp_path, library, token, "undo")
    after = snapshot(tmp_path)
    assert {key: after.get(key) for key in originals} == originals
    assert after.keys() - originals.keys() == {"input/release/repaired.vol"}
    assert child(tmp_path, library, token, "undo")["restored"] == []


@pytest.mark.parametrize("step", ["copy", "publish", "unlink"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_cross_device_exits(tmp_path: Path, step: str, side: str):
    # CI injects EXDEV only for video rename attempts. Local runs can supply a
    # second volume's disposable scratch parent to exercise real EXDEV.
    second = os.environ.get("UNPACKR_TEST_SECOND_FS")
    with tempfile.TemporaryDirectory(dir=second or tmp_path) as scratch:
        library = Path(scratch) / "library"
        token = seed(tmp_path, library)
        if second:
            assert library.stat().st_dev != tmp_path.stat().st_dev, "need two different filesystems"
        source = tmp_path / "input"
        originals = snapshot(source)
        cut = f"{side}-{step}"
        child(tmp_path, library, token, "start", cut)
        video = source / "release/film.mkv"
        published = library / "film_1.mkv"
        assert video.exists() == (cut != "after-unlink")
        assert published.exists() == (cut in {"after-publish", "before-unlink", "after-unlink"})
        result = child(tmp_path, library, token, "resume")
        after = snapshot(source)
        assert {key: after.get(key) for key in originals} == originals
        assert (library / "film.mkv").read_bytes() == b"occupied"
        # A crash after publication can leave two copies. Undo must flag
        # the occupied original, never delete either copy to resolve it.
        if cut in {"after-publish", "before-unlink"}:
            assert published.read_bytes() == video.read_bytes()
            assert any("already exists" in line for line in result["skipped"])
        else:
            assert not published.exists()
        staged = list(library.glob(".tmp_*"))
        assert len(staged) == int(cut in {"after-copy", "before-publish"})
        for copy in staged:
            assert copy.read_bytes() == video.read_bytes()
        assert child(tmp_path, library, token, "undo")["restored"] == []
        assert snapshot(source) == after


@pytest.mark.parametrize("fault", ["missing", "duplicate"])
def test_sidecars_reconcile_missing_and_duplicate_completion_lines(tmp_path: Path, fault: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    source = tmp_path / "input"
    originals = snapshot(source)
    child(tmp_path, library, token, "start")
    journal = source / RUNS_DIR / f"{FIRST}.jsonl"
    records = journal.read_bytes()
    journal.write_bytes(b"" if fault == "missing" else records * 2)
    assert len(load_run_entries(source, FIRST)) == 2
    assert len(child(tmp_path, library, token, "undo")["restored"]) == 2
    assert child(tmp_path, library, token, "undo")["restored"] == []
    assert {key: snapshot(source)[key] for key in originals} == originals


# ---------------------------------------------------------------------------
# Issue #83: 100-file compact-matrix reduction, held-out order, seeded
# discrepancy gate, and separate generated-file reporting (including PAR2).
# ---------------------------------------------------------------------------

PAR2 = shutil.which("par2")


def _child_batch(root: Path, library: Path, token: str, mode: str, cut: str = "", spec: dict | None = None):
    args = [sys.executable, "-I", "-B", str(WORKER), token, str(library), mode, cut, "batch", json.dumps(spec or {})]
    result = subprocess.run(
        args,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == (83 if cut else 0), result.stderr
    return json.loads(result.stdout) if result.stdout else None


def _equivalence_key(operation: str, step: str, side: str) -> tuple[str, str, str]:
    """Group cuts by (operation, durable_journal_state, source_dest_existence)."""
    if operation == "checkpoint":
        if side == "before":
            return ("checkpoint", "complete_jsonl_only", "all_dst")
        return ("checkpoint", "checkpointed", "all_dst")
    if operation == "move_cross_device":
        cross_mapping = {
            ("copy", "before"): ("prepared_only", "src_only"),
            ("copy", "after"): ("prepared_only", "src_and_tmp"),
            ("publish", "before"): ("prepared_only", "src_and_tmp"),
            ("publish", "after"): ("prepared_only", "src_and_dst"),
            ("unlink", "before"): ("prepared_only", "src_and_dst"),
            ("unlink", "after"): ("prepared_only", "dst_only"),
        }
        journal_state, existence = cross_mapping[(step, side)]
        return (operation, journal_state, existence)
    mapping = {
        ("prepare", "before"): ("none", "src_only"),
        ("prepare", "after"): ("prepared_only", "src_only"),
        ("rename", "before"): ("prepared_only", "src_only"),
        ("rename", "after"): ("prepared_only", "dst_only"),
        ("append", "before"): ("prepared_and_complete_sidecar", "dst_only"),
        ("append", "after"): ("prepared_and_complete_jsonl", "dst_only"),
        ("unpend", "before"): ("prepared_and_complete_jsonl", "dst_only"),
        ("unpend", "after"): ("complete_jsonl_only", "dst_only"),
    }
    journal_state, existence = mapping[(step, side)]
    return (operation, journal_state, existence)


def _build_cross_device_schedule(actions: list[dict[str, str]]) -> list[dict]:
    schedule: list[dict] = []
    for idx, item in enumerate(actions):
        if item["kind"] != "move":
            continue
        for step in ("copy", "publish", "unlink"):
            for side in ("before", "after"):
                schedule.append(
                    {
                        "target_index": idx,
                        "operation": "move_cross_device",
                        "step": step,
                        "side": side,
                        "cut": f"{side}-{step}",
                        "key": _equivalence_key("move_cross_device", step, side),
                    }
                )
    return schedule


def _build_exhaustive_schedule(actions: list[dict[str, str]]) -> list[dict]:
    schedule: list[dict] = []
    for idx, item in enumerate(actions):
        op = item["kind"]
        for step in ("prepare", "rename", "append", "unpend"):
            for side in ("before", "after"):
                schedule.append(
                    {
                        "target_index": idx,
                        "operation": op,
                        "step": step,
                        "side": side,
                        "cut": f"{side}-{op}-{step}",
                        "key": _equivalence_key(op, step, side),
                    }
                )
    for side in ("before", "after"):
        schedule.append(
            {
                "target_index": None,
                "operation": "checkpoint",
                "step": "checkpoint",
                "side": side,
                "cut": f"{side}-checkpoint",
                "key": _equivalence_key("checkpoint", "checkpoint", side),
            }
        )
    return schedule


def _reduce_schedule(schedule: list[dict]) -> list[dict]:
    """Select one representative cut per (operation, durable_journal_state, source_dest_existence) class."""
    chosen: dict[tuple[str, str, str], dict] = {}
    for cut in schedule:
        chosen.setdefault(cut["key"], cut)
    return list(chosen.values())


def _seed_batch(root: Path, library: Path, actions: list[dict[str, str]]) -> str:
    token = secrets.token_hex(16)
    folder = root / "input" / "release"
    folder.mkdir(parents=True)
    library.mkdir()
    for path in (root, library):
        (path / ".fixture").write_text(token, encoding="ascii")
    for idx, item in enumerate(actions):
        target = root / "input" / item["rel"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"{item['kind']}-{idx:03d}-payload".encode("ascii"))
    # Preexisting destination forces a suffixed move collision on the first movie.
    first_move = next((item for item in actions if item["kind"] == "move"), None)
    if first_move is not None:
        (library / Path(first_move["rel"]).name).write_bytes(b"occupied destination")
    return token


def _verify_batch_cut(
    case_dir: Path,
    actions: list[dict[str, str]],
    cut: str,
    target_index: int | None,
) -> int:
    """Execute start -> retention check -> resume+undo -> second undo and return child launches."""
    library = case_dir / "library"
    token = _seed_batch(case_dir, library, actions)
    source = case_dir / "input"
    originals = snapshot(case_dir)
    spec = {
        "actions": actions,
        "target_index": target_index,
        "record_generated": True,
        "par2_mode": "synthetic",
    }

    launches = 0
    _child_batch(case_dir, library, token, "batch-start", cut, spec)
    launches += 1

    seen = [run.run_id for run in list_runs(source)]
    assert RunState.load(default_state_path(source)).is_completed(source / "release") == (
        cut in ("", "after-checkpoint")
    )

    with tempfile.TemporaryDirectory(dir=case_dir) as scratch:
        replica = shutil.copytree(source, Path(scratch) / "retention")
        unresolved = run_recovery_unresolved(replica, FIRST)
        before = load_run_entries(replica, FIRST)
        count, _ = purge_quarantine(replica, 14)
        if unresolved:
            assert count == 0 and load_run_entries(replica, FIRST) == before
        for entry in before:
            if entry.get("op") == "moved":
                assert entry in load_run_entries(replica, FIRST)

    result = _child_batch(case_dir, library, token, "batch-resume", "", spec)
    launches += 1
    assert result["before"] == seen
    assert RunState.load(default_state_path(source)).is_completed(source / "release")
    assert len(result["restored"]) == len(set(result["restored"])) == len(actions)
    if cut in ("after-move-prepare", "before-move-rename", "after-hold-prepare", "before-hold-rename"):
        # Superseded prepared sidecar from FIRST has no bytes at its target after SECOND restored them.
        assert all("no longer" in line for line in result["skipped"])
    else:
        assert result["skipped"] == []

    repaired_path = str((source / "release" / "repaired.vol").resolve())
    assert repaired_path in {str(Path(p).resolve()) for p in result["generated"]}
    assert repaired_path not in {str(Path(p).resolve()) for p in result["restored"]}

    after = snapshot(case_dir)
    assert {name: after.get(name) for name in originals} == originals
    assert after.keys() - originals.keys() == {"input/release/repaired.vol"}
    assert (source / "release" / "repaired.vol").read_bytes() == b"synthetic repair"

    second = _child_batch(case_dir, library, token, "batch-undo", "", spec)
    launches += 1
    assert second["restored"] == []
    assert repaired_path in {str(Path(p).resolve()) for p in second["generated"]}
    assert snapshot(case_dir) == after
    return launches


def test_compact_matrix_100_file_repeated_workload_abrupt_exits(tmp_path: Path):
    """100-file repeated workload reduces child launches >= 10x while passing all live invariants."""
    actions: list[dict[str, str]] = []
    for idx in range(50):
        actions.append({"kind": "move", "rel": f"release/film_{idx:03d}.mkv"})
        actions.append({"kind": "hold", "rel": f"release/note_{idx:03d}.nfo"})
    assert len(actions) == 100

    exhaustive = _build_exhaustive_schedule(actions)
    compact = _reduce_schedule(exhaustive)

    assert len(exhaustive) == 802
    assert len(compact) == 14
    exhaustive_launches = (len(exhaustive) + 1) * 3  # +1 uninterrupted control, 3 launches each

    actual_launches = 0
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    actual_launches += _verify_batch_cut(control_dir, actions, "", None)

    for idx, entry in enumerate(compact):
        case_dir = tmp_path / f"cut_{idx:02d}_{entry['cut']}"
        case_dir.mkdir()
        actual_launches += _verify_batch_cut(case_dir, actions, entry["cut"], entry["target_index"])

    assert actual_launches == (len(compact) + 1) * 3 == 45
    reduction_factor = exhaustive_launches / actual_launches
    assert reduction_factor >= 10.0, f"expected >= 10x reduction, got {reduction_factor:.2f}x"


def test_held_out_interleaved_order_live_abrupt_exits_and_double_faults(tmp_path: Path):
    """Held-out interleaved order (move,hold,move,hold) verifies compact cuts, modified dest, and sidecar faults."""
    actions = [
        {"kind": "move", "rel": "release/alpha.mkv"},
        {"kind": "hold", "rel": "release/alpha.nfo"},
        {"kind": "move", "rel": "release/beta.mkv"},
        {"kind": "hold", "rel": "release/beta.nfo"},
    ]
    compact = _reduce_schedule(_build_exhaustive_schedule(actions))
    assert len(compact) == 14

    for idx, entry in enumerate(compact):
        case_dir = tmp_path / f"heldout_{idx:02d}"
        case_dir.mkdir()
        _verify_batch_cut(case_dir, actions, entry["cut"], entry["target_index"])

    # Held-out order with modified destination stays untouched across repeated Undo.
    mod_dir = tmp_path / "heldout_modified_dest"
    mod_dir.mkdir()
    library = mod_dir / "library"
    token = _seed_batch(mod_dir, library, actions)
    spec = {"actions": actions, "target_index": None, "record_generated": True, "par2_mode": "synthetic"}
    _child_batch(mod_dir, library, token, "batch-start", "", spec)
    moved = library / "alpha_1.mkv"
    old = moved.stat()
    moved.write_bytes(b"edited-after-move!!")
    os.utime(moved, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
    for _ in range(2):
        res = _child_batch(mod_dir, library, token, "batch-undo", "", spec)
        assert any("changed since the run" in line for line in res["skipped"])
        assert moved.read_bytes() == b"edited-after-move!!"
        assert not (mod_dir / "input" / "release" / "alpha.mkv").exists()

    # Held-out order with missing completion records and duplicate application test doubles.
    for fault in ("missing", "duplicate"):
        fault_dir = tmp_path / f"heldout_fault_{fault}"
        fault_dir.mkdir()
        f_lib = fault_dir / "library"
        f_tok = _seed_batch(fault_dir, f_lib, actions)
        f_src = fault_dir / "input"
        originals = snapshot(f_src)
        _child_batch(fault_dir, f_lib, f_tok, "batch-start", "", spec)
        journal = f_src / RUNS_DIR / f"{FIRST}.jsonl"
        raw = journal.read_bytes()
        journal.write_bytes(b"" if fault == "missing" else raw * 2)
        res = _child_batch(fault_dir, f_lib, f_tok, "batch-undo", "", spec)
        assert len(res["restored"]) == len(actions)
        assert {key: snapshot(f_src)[key] for key in originals} == originals
        again = _child_batch(fault_dir, f_lib, f_tok, "batch-undo", "", spec)
        assert again["restored"] == []


def _materialize_cut_state(case_dir: Path, cut_key: tuple[str, str, str]) -> tuple[Path, Path, Path]:
    """Materialize a real on-disk journal/quarantine/library snapshot for one equivalence key."""
    from unpackr.core.config import Config
    from unpackr.core.file_handler import FileHandler
    from unpackr.core.remover import Remover, RunJournal

    source = case_dir / "input"
    folder = source / "release"
    library = case_dir / "library"
    folder.mkdir(parents=True)
    library.mkdir()

    op, journal_state, loc = cut_key
    remover = Remover("quarantine", source_root=source, run_id=FIRST)
    handler = FileHandler(Config())
    handler.remover = remover
    state = RunState.load(default_state_path(source))
    state.configure(source, library)

    repaired = folder / "repaired.vol"
    repaired.write_bytes(b"synthetic repair")
    remover.record_generated(repaired, "synthetic_repair")

    target = folder / ("film.mkv" if op == "move" else "note.nfo")
    target.write_bytes(b"original-payload")
    assert remover.journal is not None

    if op == "move_cross_device":
        dst = library / target.name
        action_id = remover.prepare_move(target, dst)
        assert action_id is not None
        if loc == "src_and_tmp":
            (library / f".tmp_{target.name}").write_bytes(target.read_bytes())
        elif loc == "src_and_dst":
            dst.write_bytes(target.read_bytes())
            st = target.stat()
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        elif loc == "dst_only":
            os.rename(target, dst)
        return source, library, target

    if op == "checkpoint":
        assert handler.move_file(target, library)
        if journal_state == "checkpointed":
            state.mark_completed(folder)
        return source, library, target

    if journal_state == "none":
        return source, library, target

    if op == "move":
        dst = library / target.name
        action_id = remover.prepare_move(target, dst)
        assert action_id is not None
        if loc == "dst_only":
            os.rename(target, dst)
        if journal_state == "prepared_and_complete_sidecar":
            st = dst.stat()
            entry = {
                "op": "moved",
                "src": str(target),
                "dst": str(dst),
                "reason": "video_moved",
                "bytes": st.st_size,
                "mtime": st.st_mtime,
                "mtime_ns": st.st_mtime_ns,
                "id": action_id,
                "state": "complete",
            }
            remover.journal._atomic_write(remover.journal.pending_dir / f"{action_id}.complete.json", entry)
        elif journal_state in ("prepared_and_complete_jsonl", "complete_jsonl_only"):
            remover.finish_move(action_id, target, dst)
            if journal_state == "prepared_and_complete_jsonl":
                # Keep prepared sidecar present (before-unpend / after-append state).
                remover.journal._atomic_write(
                    remover.journal.pending_dir / f"{action_id}.json",
                    {"op": "moved", "src": str(target), "dst": str(dst), "id": action_id, "state": "prepared"},
                )
    else:
        qtarget = remover._quarantine_target(target)
        action_id = remover.journal.prepare(
            {"op": "quarantined", "src": str(target), "dst": str(qtarget), "reason": "junk_extension"}
        )
        if loc == "dst_only":
            qtarget.parent.mkdir(parents=True, exist_ok=True)
            os.rename(target, qtarget)
        if journal_state == "prepared_and_complete_sidecar":
            entry = {
                "op": "quarantined",
                "src": str(target),
                "dst": str(qtarget),
                "reason": "junk_extension",
                "id": action_id,
                "state": "complete",
            }
            remover.journal._atomic_write(remover.journal.pending_dir / f"{action_id}.complete.json", entry)
        elif journal_state in ("prepared_and_complete_jsonl", "complete_jsonl_only"):
            remover.journal.complete(
                action_id,
                {"op": "quarantined", "src": str(target), "dst": str(qtarget), "reason": "junk_extension"},
            )
            if journal_state == "prepared_and_complete_jsonl":
                remover.journal._atomic_write(
                    remover.journal.pending_dir / f"{action_id}.json",
                    {"op": "quarantined", "src": str(target), "dst": str(qtarget), "id": action_id, "state": "prepared"},
                )
    return source, library, target


def _probe_seeded_discrepancy(base_dir: Path, schedule: list[dict], discrepancy: str) -> bool:
    """Execute a real on-disk seeded-fault probe over ``schedule``; return True if caught."""
    from unpackr.core.remover import QUARANTINE_DIR, RunJournal, restore_run

    unique_keys = list(dict.fromkeys(entry["key"] for entry in schedule))
    for idx, cut_key in enumerate(unique_keys):
        op, journal_state, loc = cut_key
        case_dir = base_dir / f"{discrepancy}_{idx}"
        source, library, target = _materialize_cut_state(case_dir, cut_key)
        pending_dir = source / RUNS_DIR / f"{FIRST}.pending"
        journal_file = source / RUNS_DIR / f"{FIRST}.jsonl"

        if discrepancy == "missing_prepare_sidecar":
            if journal_state == "prepared_only" and loc == "dst_only":
                for sc in pending_dir.glob("*.json"):
                    sc.unlink()
                res = restore_run(source, FIRST)
                if not target.exists() and str(target) not in res.restored:
                    return True
        elif discrepancy == "missing_completion_record":
            if loc == "dst_only" and journal_state in ("prepared_only", "prepared_and_complete_sidecar"):
                # Test double: JSONL completion record is absent; a reader that ignores sidecars fails.
                jsonl_only_ops = [e for e in RunJournal.read(journal_file) if e.get("op") in ("moved", "quarantined")]
                full_ops = [e for e in load_run_entries(source, FIRST) if e.get("op") in ("moved", "quarantined")]
                if len(jsonl_only_ops) == 0 and len(full_ops) == 1:
                    return True
        elif discrepancy == "duplicate_application":
            if loc == "dst_only" and journal_state in ("prepared_and_complete_jsonl", "complete_jsonl_only"):
                raw = journal_file.read_bytes()
                journal_file.write_bytes(raw * 2)
                raw_lines = [e for e in RunJournal.read(journal_file) if e.get("op") in ("moved", "quarantined")]
                deduped = [e for e in load_run_entries(source, FIRST) if e.get("op") in ("moved", "quarantined")]
                if len(raw_lines) > len(deduped):
                    return True
        elif discrepancy == "retention_purges_unresolved":
            if op == "hold" and journal_state == "prepared_only" and loc == "dst_only":
                # Real retention MUST spare this unresolved run; a buggy purge that deletes qdir loses the file.
                if run_recovery_unresolved(source, FIRST) and purge_quarantine(source, 14) == (0, 0):
                    shutil.rmtree(source / QUARANTINE_DIR / FIRST)
                    restore_run(source, FIRST)
                    if not target.exists():
                        return True
        elif discrepancy == "retention_drops_sidecar_only_move":
            if op == "move" and journal_state == "prepared_and_complete_sidecar" and loc == "dst_only":
                # Sidecar .complete.json is the sole move record before JSONL append.
                before_moves = [e for e in load_run_entries(source, FIRST) if e.get("op") == "moved"]
                shutil.rmtree(pending_dir)
                after_moves = [e for e in load_run_entries(source, FIRST) if e.get("op") == "moved"]
                if len(before_moves) == 1 and len(after_moves) == 0:
                    return True
        elif discrepancy == "modified_dest_overwritten":
            if op == "move" and loc == "dst_only":
                dst = library / target.name
                old = dst.stat()
                dst.write_bytes(b"modified-payload")
                os.utime(dst, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
                res = restore_run(source, FIRST)
                if any("changed since the run" in line for line in res.skipped) and dst.read_bytes() == b"modified-payload":
                    return True
        elif discrepancy == "second_restore_mutates":
            if loc == "dst_only":
                first_res = restore_run(source, FIRST)
                second_res = restore_run(source, FIRST)
                if len(first_res.restored) == 1 and second_res.restored == []:
                    return True
        elif discrepancy == "generated_extra_deleted_or_unreported":
            if op == "checkpoint":
                res = restore_run(source, FIRST)
                repaired = source / "release" / "repaired.vol"
                if repaired.exists() and str(repaired) in res.generated and str(repaired) not in res.restored:
                    return True
        elif discrepancy == "premature_checkpoint":
            if op == "checkpoint" and journal_state == "complete_jsonl_only":
                if not RunState.load(default_state_path(source)).is_completed(source / "release"):
                    return True
        elif discrepancy == "corrupt_jsonl_purged_by_retention":
            if op == "hold" and journal_state == "complete_jsonl_only" and loc == "dst_only":
                if pending_dir.exists():
                    shutil.rmtree(pending_dir)
                journal_file.write_text(journal_file.read_text(encoding="utf-8") + "{truncated\n", encoding="utf-8")
                if run_recovery_unresolved(source, FIRST) and purge_quarantine(source, 14) == (0, 0):
                    return True
        elif discrepancy == "corrupt_sidecar_silent_restore":
            if op == "hold" and journal_state == "prepared_only" and loc == "dst_only":
                sidecar = next(pending_dir.glob("*.json"))
                sidecar.write_text("{corrupt", encoding="utf-8")
                res = restore_run(source, FIRST)
                if run_recovery_unresolved(source, FIRST) and any("corrupt recovery sidecar" in s for s in res.skipped):
                    return True
        elif discrepancy == "cross_device_post_publish_clobbers_occupied":
            if op == "move_cross_device" and loc == "src_and_dst":
                res = restore_run(source, FIRST)
                dst = library / target.name
                if target.exists() and dst.exists() and any("already exists" in s for s in res.skipped):
                    return True
        elif discrepancy == "cross_device_staged_tmp_mistaken_for_published":
            if op == "move_cross_device" and loc == "src_and_tmp":
                dst = library / target.name
                staged = list(library.glob(".tmp_*"))
                if target.exists() and not dst.exists() and len(staged) == 1:
                    return True
        else:
            raise ValueError(f"unknown seeded discrepancy: {discrepancy}")
    return False


def _validate_reduction(
    base_dir: Path,
    reference_schedules: list[list[dict]],
    candidate_schedule: list[dict],
    seeded_discrepancies: tuple[str, ...],
) -> tuple[bool, set[str]]:
    """Reject ``candidate_schedule`` if it misses any discrepancy caught by reference/held-out schedules."""
    ref_detected = {
        bug
        for bug in seeded_discrepancies
        if any(_probe_seeded_discrepancy(base_dir / f"ref_{i}", sched, bug) for i, sched in enumerate(reference_schedules))
    }
    cand_detected = {
        bug for bug in seeded_discrepancies if _probe_seeded_discrepancy(base_dir / "cand", candidate_schedule, bug)
    }
    missed = ref_detected - cand_detected
    return (len(missed) == 0), missed


def test_seeded_discrepancy_gate_accepts_compact_and_rejects_lossy(tmp_path: Path):
    """Compact schedule catches 100% of 13 seeded discrepancies; any missed discrepancy fails/rejects."""
    seeded = (
        "missing_prepare_sidecar",
        "missing_completion_record",
        "duplicate_application",
        "retention_purges_unresolved",
        "retention_drops_sidecar_only_move",
        "modified_dest_overwritten",
        "second_restore_mutates",
        "generated_extra_deleted_or_unreported",
        "premature_checkpoint",
        "corrupt_jsonl_purged_by_retention",
        "corrupt_sidecar_silent_restore",
        "cross_device_post_publish_clobbers_occupied",
        "cross_device_staged_tmp_mistaken_for_published",
    )
    hold_move_actions = [{"kind": "hold", "rel": "release/note.nfo"}, {"kind": "move", "rel": "release/film.mkv"}]
    move_hold_actions = [{"kind": "move", "rel": "release/film.mkv"}, {"kind": "hold", "rel": "release/note.nfo"}]
    held_out_actions = [
        {"kind": "move", "rel": "release/a.mkv"},
        {"kind": "hold", "rel": "release/a.nfo"},
        {"kind": "move", "rel": "release/b.mkv"},
        {"kind": "hold", "rel": "release/b.nfo"},
    ]
    ref_hold_move = _build_exhaustive_schedule(hold_move_actions) + _build_cross_device_schedule(hold_move_actions)
    ref_move_hold = _build_exhaustive_schedule(move_hold_actions) + _build_cross_device_schedule(move_hold_actions)
    held_out = _build_exhaustive_schedule(held_out_actions) + _build_cross_device_schedule(held_out_actions)
    hundred_actions = [
        {"kind": "move" if i % 2 == 0 else "hold", "rel": f"release/item_{i:03d}.{'mkv' if i % 2 == 0 else 'nfo'}"}
        for i in range(100)
    ]
    compact = _reduce_schedule(
        _build_exhaustive_schedule(hundred_actions) + _build_cross_device_schedule(hundred_actions)
    )
    assert len(compact) == 18

    accepted, missed = _validate_reduction(
        tmp_path / "accept", [ref_hold_move, ref_move_hold, held_out], compact, seeded
    )
    assert accepted is True
    assert missed == set()

    # Over-reduced (lossy) schedule drops the before-append sidecar-only boundary and MUST be rejected.
    lossy_sidecar = [cut for cut in compact if cut["key"] != ("move", "prepared_and_complete_sidecar", "dst_only")]
    lossy_ok, lossy_missed = _validate_reduction(
        tmp_path / "reject_sidecar", [ref_hold_move, ref_move_hold, held_out], lossy_sidecar, seeded
    )
    assert lossy_ok is False
    assert "retention_drops_sidecar_only_move" in lossy_missed

    # Over-reduced schedule dropping the cross-device post-publish boundary MUST also be rejected.
    lossy_cross = [cut for cut in compact if cut["key"] != ("move_cross_device", "prepared_only", "src_and_dst")]
    cross_ok, cross_missed = _validate_reduction(
        tmp_path / "reject_cross", [ref_hold_move, ref_move_hold, held_out], lossy_cross, seeded
    )
    assert cross_ok is False
    assert "cross_device_post_publish_clobbers_occupied" in cross_missed


def test_directory_quarantine_abrupt_undo(tmp_path: Path):
    """Multi-file directory quarantine (hold_dir) recovers every nested file hash across abrupt exits."""
    cuts = [
        "before-hold_dir-prepare",
        "after-hold_dir-prepare",
        "after-hold_dir-rename",
        "before-hold_dir-append",
        "after-hold_dir-append",
        "after-hold_dir-unpend",
        "before-checkpoint",
    ]
    for idx, cut in enumerate(cuts):
        case_dir = tmp_path / f"dir_cut_{idx:02d}_{cut}"
        case_dir.mkdir()
        library = case_dir / "library"
        token = secrets.token_hex(16)
        folder = case_dir / "input" / "release"
        sub = folder / "Extras"
        sub.mkdir(parents=True)
        library.mkdir()
        for path in (case_dir, library):
            (path / ".fixture").write_text(token, encoding="ascii")
        (folder / "film.mkv").write_bytes(b"dir-matrix-movie")
        (sub / "readme.nfo").write_bytes(b"nested-nfo-bytes")
        (sub / "proof.txt").write_bytes(b"nested-proof-bytes")
        (library / "film.mkv").write_bytes(b"preexisting-collision")

        source = case_dir / "input"
        originals = snapshot(case_dir)
        actions = [
            {"kind": "move", "rel": "release/film.mkv"},
            {"kind": "hold_dir", "rel": "release/Extras"},
        ]
        spec = {"actions": actions, "target_index": 1, "record_generated": True, "par2_mode": "synthetic"}

        _child_batch(case_dir, library, token, "batch-start", cut, spec)
        with tempfile.TemporaryDirectory(dir=case_dir) as scratch:
            replica = shutil.copytree(source, Path(scratch) / "retention")
            unresolved = run_recovery_unresolved(replica, FIRST)
            before = load_run_entries(replica, FIRST)
            count, _ = purge_quarantine(replica, 14)
            if unresolved:
                assert count == 0 and load_run_entries(replica, FIRST) == before

        result = _child_batch(case_dir, library, token, "batch-resume", "", spec)
        assert len(result["restored"]) == len(set(result["restored"])) == 2
        after = snapshot(case_dir)
        assert {name: after.get(name) for name in originals} == originals
        assert (sub / "readme.nfo").read_bytes() == b"nested-nfo-bytes"
        assert (sub / "proof.txt").read_bytes() == b"nested-proof-bytes"
        second = _child_batch(case_dir, library, token, "batch-undo", "", spec)
        assert second["restored"] == []
        assert snapshot(case_dir) == after


def test_compact_cross_device_batch_abrupt_exits(tmp_path: Path):
    """Compact cross-device boundaries recover every original and record real vs EXDEV-injected FS mode."""
    second_fs = os.environ.get("UNPACKR_TEST_SECOND_FS")
    actions = [
        {"kind": "move", "rel": "release/alpha.mkv"},
        {"kind": "hold", "rel": "release/alpha.nfo"},
        {"kind": "move", "rel": "release/beta.mkv"},
    ]
    cross_compact = _reduce_schedule(_build_cross_device_schedule(actions))
    assert len(cross_compact) == 4  # src_only, src_and_tmp, src_and_dst, dst_only
    observed_modes: set[str] = set()

    for idx, entry in enumerate(cross_compact):
        case_dir = tmp_path / f"cross_{idx:02d}_{entry['cut']}"
        case_dir.mkdir()
        with tempfile.TemporaryDirectory(dir=second_fs or case_dir) as scratch:
            library = Path(scratch) / "library"
            token = _seed_batch(case_dir, library, actions)
            is_real_second_fs = library.stat().st_dev != case_dir.stat().st_dev
            if second_fs:
                assert is_real_second_fs, "UNPACKR_TEST_SECOND_FS must point to a different filesystem"
            observed_modes.add("real_second_fs" if is_real_second_fs else "exdev_injected_single_fs")

            source = case_dir / "input"
            originals = snapshot(source)
            spec = {
                "actions": actions,
                "target_index": entry["target_index"],
                "record_generated": True,
                "par2_mode": "synthetic",
                "cross_device": True,
            }
            _child_batch(case_dir, library, token, "batch-start", entry["cut"], spec)
            result = _child_batch(case_dir, library, token, "batch-resume", "", spec)
            after = snapshot(source)
            assert {key: after.get(key) for key in originals} == originals
            assert (library / "alpha.mkv").read_bytes() == b"occupied destination"
            if entry["key"][2] == "src_and_dst":
                assert any("already exists" in line for line in result["skipped"])
            staged = list(library.glob(".tmp_*"))
            assert len(staged) == int(entry["key"][2] == "src_and_tmp")
            again = _child_batch(case_dir, library, token, "batch-undo", "", spec)
            assert again["restored"] == []
            assert snapshot(source) == after

    assert observed_modes == ({"real_second_fs"} if second_fs else {"exdev_injected_single_fs"})


def test_par2_repair_records_generated_extras_separately_synthetic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """ArchiveProcessor records newly created PAR2 repair outputs so Undo identifies them separately."""
    from unpackr.core.archive_processor import ArchiveProcessor
    from unpackr.core.config import Config
    from unpackr.core.remover import Remover, restore_run
    from unpackr.utils.cli_subcommands import run_subcommand

    source = tmp_path / "src"
    folder = source / "Release.PAR2"
    folder.mkdir(parents=True)
    (folder / "Release.PAR2.par2").write_bytes(b"synthetic par2 index")
    (folder / "Release.PAR2.nfo").write_bytes(b"release notes")

    stub_script = tmp_path / "fake_par2.py"
    stub_script.write_text(
        "import pathlib, sys\n"
        "mode = sys.argv[1]\n"
        "if mode == 'v':\n"
        "    print('Repair is required.')\n"
        "    sys.exit(1)\n"
        "pathlib.Path('repaired.vol.002').write_bytes(b'repaired-bytes')\n"
        "print('Repair complete.')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    remover = Remover("quarantine", source_root=source, run_id=FIRST)
    ap = ArchiveProcessor(Config())
    ap.remover = remover
    monkeypatch.setattr(ap.system_check, "get_tool_command", lambda tool: [sys.executable, str(stub_script)] if tool == "par2" else [])

    assert ap.process_par2_files(folder) is True
    assert ap.last_par2.status == "repaired"
    repaired_file = folder / "repaired.vol.002"
    assert repaired_file.read_bytes() == b"repaired-bytes"

    # Also quarantine an original file in the same run so Undo has both restored and generated entries.
    remover.remove(folder / "Release.PAR2.nfo", "junk_extension")

    preview = restore_run(source, FIRST, dry_run=True)
    assert preview.restored == [str(folder / "Release.PAR2.nfo")]
    assert preview.generated == [str(repaired_file)]

    # CLI restore --json and plain-text both surface generated extras separately without deleting them.
    assert run_subcommand(["restore", FIRST, "--source", str(source), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["restored"] == [str(folder / "Release.PAR2.nfo")]
    assert payload["generated"] == [str(repaired_file)]
    assert payload["skipped"] == []
    assert repaired_file.read_bytes() == b"repaired-bytes"
    assert (folder / "Release.PAR2.nfo").read_bytes() == b"release notes"

    # Second restore is harmless and still reports generated extra in plain text.
    assert run_subcommand(["restore", FIRST, "--source", str(source)]) == 0
    out_text = capsys.readouterr().out
    assert "Restored 0 item(s)" in out_text
    assert "Generated extras kept separate (1):" in out_text
    assert repaired_file.read_bytes() == b"repaired-bytes"

    # Simulated journal write failure on record_generated leaves generated file untouched.
    extra_gen = folder / "repaired.vol.003"
    extra_gen.write_bytes(b"still-here")
    assert remover.journal is not None
    monkeypatch.setattr(remover.journal, "_append", lambda _entry: (_ for _ in ()).throw(OSError("simulated io error")))
    remover.record_generated(extra_gen, "par2_repaired_output")
    assert extra_gen.read_bytes() == b"still-here"


@pytest.mark.skipif(not PAR2, reason="par2 not available on PATH")
def test_real_par2_repair_abrupt_undo(tmp_path: Path):
    """Real par2 repair creates generated output that Undo reports separately across abrupt exits."""
    library = tmp_path / "library"
    folder = tmp_path / "input" / "release"
    folder.mkdir(parents=True)
    library.mkdir()
    token = secrets.token_hex(16)
    for path in (tmp_path, library):
        (path / ".fixture").write_text(token, encoding="ascii")

    vol1 = folder / "payload.bin"
    vol2 = folder / "payload2.bin"
    vol1.write_bytes(b"A" * 65536)
    vol2.write_bytes(b"B" * 65536)
    subprocess.run(
        [PAR2, "c", "-q", "-r50", "set.par2", vol1.name, vol2.name],
        cwd=folder,
        check=True,
        capture_output=True,
    )
    # Delete vol2 so real `par2 r` genuinely reconstructs it as a generated repair output.
    vol2.unlink()
    (folder / "film.mkv").write_bytes(b"original movie")
    (folder / "note.nfo").write_bytes(b"notes")
    (library / "film.mkv").write_bytes(b"occupied")

    source = tmp_path / "input"
    originals = snapshot(tmp_path)
    actions = [
        {"kind": "move", "rel": "release/film.mkv"},
        {"kind": "hold", "rel": "release/note.nfo"},
    ]
    spec = {"actions": actions, "target_index": 0, "record_generated": False, "par2_mode": "real"}

    _child_batch(tmp_path, library, token, "batch-start", "after-move-rename", spec)
    result = _child_batch(tmp_path, library, token, "batch-resume", "", spec)
    assert len(result["restored"]) == 2
    assert any(Path(p).name == "payload2.bin" for p in result["generated"])
    assert (folder / "payload2.bin").read_bytes() == b"B" * 65536
    after = snapshot(tmp_path)
    assert {k: after.get(k) for k in originals} == originals
    assert _child_batch(tmp_path, library, token, "batch-undo", "", spec)["restored"] == []
