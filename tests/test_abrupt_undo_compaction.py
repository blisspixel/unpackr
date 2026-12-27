"""Compact deterministic matrix for Undo after abrupt exits, including a 100-file workload."""

from __future__ import annotations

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
    list_runs,
    load_run_entries,
    purge_quarantine,
    run_recovery_unresolved,
)
from unpackr.utils.run_state import RunState, default_state_path

FIRST = "20010101-000000Z"
WORKER = Path(__file__).with_name("abrupt_matrix_worker.py").resolve()
SMALL_VIDEOS = 2
SMALL_VOLUMES = 2
SMALL_TOTAL = SMALL_VIDEOS + SMALL_VOLUMES
SMALL_POSITION = 2
WORKLOAD_VIDEOS = 50
WORKLOAD_VOLUMES = 50
TOTAL_FILES = WORKLOAD_VIDEOS + WORKLOAD_VOLUMES
WORKLOAD_POSITION = 25
REPAIRED = "input/release/repaired.vol"
ACTION_STEPS = ("prepare", "rename", "append", "unpend")


def compact_cuts(position: int) -> list[str]:
    """One representative for each operation, durable-state and existence class."""
    return [
        *(
            cut
            for action in ("hold", "move")
            for cut in (
                f"before-{action}-prepare@{position}",
                f"after-{action}-prepare@{position}",
                f"after-{action}-rename@{position}",
                f"after-{action}-append@{position}",
                f"after-{action}-unpend@{position}",
            )
        ),
        "before-checkpoint",
        "after-checkpoint",
    ]


COMPACT_CUTS = compact_cuts(SMALL_POSITION)

EXHAUSTIVE_REFERENCE_CUTS = [
    f"{side}-{action}-{step}"
    for side in ("before", "after")
    for action in ("hold", "move")
    for step in ACTION_STEPS
] + ["before-checkpoint", "after-checkpoint"]


def durable_state_class(cut: str) -> tuple[str, str, bool, bool]:
    """Group a cut by operation, durable record state, and source/destination existence."""
    side, label = cut.split("-", 1)
    if label == "checkpoint":
        return label, side, False, False
    action, step = label.split("-")
    step = step.partition("@")[0]
    before = side == "before"
    if step == "prepare":
        record = "none" if before else "prepared"
    elif step == "rename":
        record = "prepared" if before else "relocated"
    elif step == "append":
        record = "relocated" if before else "appended"
    else:
        record = "appended" if before else "completed"
    source_exists = record in {"none", "prepared"}
    destination_exists = record in {"relocated", "appended", "completed"}
    return action, record, source_exists, destination_exists


def seed(root: Path, library: Path, video_count: int = SMALL_VIDEOS, volume_count: int = SMALL_VOLUMES) -> str:
    token = secrets.token_hex(16)
    folder = root / "input" / "release"
    folder.mkdir(parents=True)
    library.mkdir()
    for path in (root, library):
        (path / ".fixture").write_text(token, encoding="ascii")
    for index in range(video_count):
        (folder / f"film_{index:03d}.mkv").write_bytes(f"original video {index:03d}".encode())
        (library / f"film_{index:03d}.mkv").write_bytes(f"occupied {index:03d}".encode())
    for index in range(volume_count):
        (folder / f"volume_{index:03d}.rar").write_bytes(f"archive volume {index:03d}".encode())
    return token


def child(
    root: Path,
    library: Path,
    token: str,
    mode: str,
    cut: str = "",
    order: str = "hold,move",
    video_count: int = SMALL_VIDEOS,
    volume_count: int = SMALL_VOLUMES,
):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(WORKER),
            token,
            str(library),
            mode,
            cut,
            order,
            str(video_count),
            str(volume_count),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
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


def fingerprint(payload: bytes) -> tuple[int, str]:
    return len(payload), hashlib.sha256(payload).hexdigest()


def accounting_issues(
    before: dict,
    after: dict,
    first_restored: list[str],
    second_restored: list[str],
    expected_extras: set[str] | None = None,
) -> set[str]:
    issues: set[str] = set()
    for path, expected in before.items():
        if path not in after:
            issues.add("missing_original")
        elif after[path] != expected:
            issues.add("changed_original")
    expected_extra_paths = {REPAIRED} if expected_extras is None else expected_extras
    extras = set(after) - set(before)
    if extras != expected_extra_paths:
        issues.add("generated_extras_not_separate")
    if REPAIRED in expected_extra_paths and after.get(REPAIRED) != fingerprint(b"synthetic repair"):
        issues.add("generated_extra_changed")
    if len(first_restored) != len(set(first_restored)):
        issues.add("duplicate_restore")
    if second_restored:
        issues.add("second_restore_changed_files")
    return issues


def retention_issues(unresolved: bool, count: int, before: list[dict], after: list[dict]) -> set[str]:
    issues: set[str] = set()
    if unresolved:
        if count != 0:
            issues.add("unresolved_purged")
        if before != after:
            issues.add("unresolved_records_changed")
    else:
        for entry in before:
            if entry.get("op") == "moved" and entry not in after:
                issues.add("completed_move_lost")
    return issues


def modified_destination_issues(expected: tuple[int, str], actual: tuple[int, str]) -> set[str]:
    return set() if actual == expected else {"modified_destination_altered"}


@pytest.mark.parametrize("order", ["hold,move", "move,hold"], ids=["primary-order", "held-out-order"])
@pytest.mark.parametrize("cut", COMPACT_CUTS)
def test_compact_abrupt_undo_matrix(tmp_path: Path, cut: str, order: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    source = tmp_path / "input"
    originals = snapshot(tmp_path)

    child(tmp_path, library, token, "start", cut, order)
    seen = [run.run_id for run in list_runs(source)]
    assert RunState.load(default_state_path(source)).is_completed(source / "release") == (cut == "after-checkpoint")

    # Retention runs against a disposable copy so absolute journal paths are never restored.
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        replica = shutil.copytree(source, Path(scratch) / "retention")
        unresolved = run_recovery_unresolved(replica, FIRST)
        before_entries = load_run_entries(replica, FIRST)
        count, _ = purge_quarantine(replica, 14)
        after_entries = load_run_entries(replica, FIRST)
        assert retention_issues(unresolved, count, before_entries, after_entries) == set()

    resumed = child(tmp_path, library, token, "resume", order=order)
    assert resumed["before"] == seen
    assert RunState.load(default_state_path(source)).is_completed(source / "release")
    assert len(resumed["restored"]) == len(set(resumed["restored"])) == SMALL_TOTAL
    assert resumed["repeat_restored"] == []
    recovered = snapshot(tmp_path)
    assert accounting_issues(originals, recovered, resumed["restored"], resumed["repeat_restored"]) == set()
    assert (source / "release" / "repaired.vol").read_bytes() == b"synthetic repair"


@pytest.mark.parametrize("order", ["hold,move", "move,hold"])
def test_uninterrupted_control(tmp_path: Path, order: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    source = tmp_path / "input"
    originals = snapshot(tmp_path)
    child(tmp_path, library, token, "start", order=order)
    assert RunState.load(default_state_path(source)).is_completed(source / "release")
    undone = child(tmp_path, library, token, "undo", order=order)
    assert len(undone["restored"]) == len(set(undone["restored"])) == SMALL_TOTAL
    assert undone["repeat_restored"] == []
    after = snapshot(tmp_path)
    assert accounting_issues(originals, after, undone["restored"], undone["repeat_restored"]) == set()


def test_modified_destination_is_untouched_while_other_files_restore(tmp_path: Path):
    library = tmp_path / "library"
    token = seed(tmp_path, library)
    source = tmp_path / "input"
    originals = snapshot(tmp_path)
    original_bytes = (source / "release/film_001.mkv").read_bytes()
    child(tmp_path, library, token, "start", order="hold,move")
    published = library / "film_001_1.mkv"
    edited_bytes = b"modified video 001"
    assert len(edited_bytes) == len(original_bytes)
    published.write_bytes(edited_bytes)
    os.utime(published, ns=(published.stat().st_atime_ns, published.stat().st_mtime_ns + 1_000_000_000))
    modified = fingerprint(published.read_bytes())

    first = child(tmp_path, library, token, "undo", order="hold,move")
    assert any("changed since the run" in line for line in first["skipped"])
    assert len(first["skipped"]) == 1
    assert modified_destination_issues(modified, fingerprint(published.read_bytes())) == set()
    assert not (source / "release/film_001.mkv").exists()
    assert len(first["restored"]) == SMALL_TOTAL - 1
    assert len(first["restored"]) == len(set(first["restored"]))
    assert first["repeat_restored"] == []
    remaining_originals = {key: value for key, value in originals.items() if key != "input/release/film_001.mkv"}
    after = snapshot(tmp_path)
    assert accounting_issues(
        remaining_originals,
        after,
        first["restored"],
        first["repeat_restored"],
        expected_extras={REPAIRED, "library/film_001_1.mkv"},
    ) == set()
    assert not (source / "release/film_001.mkv").exists()


@pytest.mark.parametrize(
    ("order", "cut"),
    [
        ("hold,move", f"after-hold-prepare@{WORKLOAD_POSITION}"),
        ("move,hold", f"after-hold-append@{WORKLOAD_POSITION}"),
    ],
    ids=["primary-prepared", "held-out-appended"],
)
def test_reduced_100_file_workload(tmp_path: Path, order: str, cut: str):
    library = tmp_path / "library"
    token = seed(tmp_path, library, WORKLOAD_VIDEOS, WORKLOAD_VOLUMES)
    source = tmp_path / "input"
    originals = snapshot(tmp_path)

    child(tmp_path, library, token, "start", cut, order, WORKLOAD_VIDEOS, WORKLOAD_VOLUMES)
    seen = [run.run_id for run in list_runs(source)]
    assert not RunState.load(default_state_path(source)).is_completed(source / "release")

    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        replica = shutil.copytree(source, Path(scratch) / "retention")
        unresolved = run_recovery_unresolved(replica, FIRST)
        before_entries = load_run_entries(replica, FIRST)
        count, _ = purge_quarantine(replica, 14)
        after_entries = load_run_entries(replica, FIRST)
        assert retention_issues(unresolved, count, before_entries, after_entries) == set()
        if cut.startswith("after-hold-prepare"):
            assert unresolved and count == 0

    resumed = child(
        tmp_path, library, token, "resume", order=order, video_count=WORKLOAD_VIDEOS, volume_count=WORKLOAD_VOLUMES
    )
    assert resumed["before"] == seen
    assert RunState.load(default_state_path(source)).is_completed(source / "release")
    assert len(resumed["restored"]) == len(set(resumed["restored"])) == TOTAL_FILES
    assert resumed["repeat_restored"] == []
    recovered = snapshot(tmp_path)
    assert accounting_issues(originals, recovered, resumed["restored"], resumed["repeat_restored"]) == set()

    # Each cut takes two launches (crash, resume+Undo twice). Even the
    # 12-cut schedule in both orders is over 10x smaller than an exhaustive
    # 802-cut sweep of 100 files.
    exhaustive_launches = (TOTAL_FILES * (len(ACTION_STEPS) * 2) + 2) * 2
    assert len(COMPACT_CUTS) * 2 * 2 * 10 <= exhaustive_launches


def test_compact_matrix_groups_every_durable_state_and_cuts_launches():
    compact_classes = {durable_state_class(cut) for cut in COMPACT_CUTS}
    exhaustive_classes = {durable_state_class(cut) for cut in EXHAUSTIVE_REFERENCE_CUTS}
    assert len(COMPACT_CUTS) == len(compact_classes) == 12
    assert compact_classes == exhaustive_classes


def test_seeded_discrepancies_are_detected():
    original = fingerprint(b"original movie")
    occupied = fingerprint(b"occupied")
    before = {"input/release/film.mkv": original, "library/film.mkv": occupied}
    after = {**before, REPAIRED: fingerprint(b"synthetic repair")}
    restored = ["input/release/film.mkv"]
    assert accounting_issues(before, after, restored, []) == set()

    missing = dict(after)
    missing.pop("input/release/film.mkv")
    assert "missing_original" in accounting_issues(before, missing, restored, [])

    changed = {**after, "input/release/film.mkv": fingerprint(b"changed movie")}
    assert "changed_original" in accounting_issues(before, changed, restored, [])

    unexpected = {**after, "input/release/extra.bin": fingerprint(b"extra")}
    assert "generated_extras_not_separate" in accounting_issues(before, unexpected, restored, [])

    no_repair = {key: value for key, value in after.items() if key != REPAIRED}
    assert "generated_extras_not_separate" in accounting_issues(before, no_repair, restored, [])

    altered_repair = {**after, REPAIRED: fingerprint(b"altered repair")}
    assert "generated_extra_changed" in accounting_issues(before, altered_repair, restored, [])

    assert "duplicate_restore" in accounting_issues(before, after, restored + restored, [])
    assert "second_restore_changed_files" in accounting_issues(before, after, restored, restored)
    assert modified_destination_issues(occupied, fingerprint(b"modified occupied")) == {
        "modified_destination_altered"
    }

    entries = [{"op": "moved", "id": "m"}, {"op": "quarantined", "id": "q"}]
    assert retention_issues(False, 1, entries, entries) == set()
    assert "unresolved_purged" in retention_issues(True, 1, entries, entries)
    assert "unresolved_records_changed" in retention_issues(True, 0, entries, entries[:1])
    assert "completed_move_lost" in retention_issues(False, 1, entries, entries[1:])
