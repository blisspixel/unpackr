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
