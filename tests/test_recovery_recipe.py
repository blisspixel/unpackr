"""Exercise the recovery recipe with real non-interactive CLI receipts."""

import json
import subprocess
import sys

from unpackr.core.remover import QUARANTINE_DIR, Remover


def test_preview_collision_and_replay(tmp_path):
    source = tmp_path.resolve()
    original = source / "first folder" / "notes.nfo"
    sibling = source / "second folder" / original.name
    run_id = "20261226-100000"
    remover = Remover("quarantine", source_root=source, run_id=run_id)
    for item in (original, sibling):
        item.parent.mkdir()
        item.write_bytes(b"saved")
        assert remover.remove(item, "junk_extension") == "quarantine"
    saved = source / QUARANTINE_DIR / run_id

    def cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "unpackr", *args, "--source", str(source), "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=True,
        )
        return json.loads(result.stdout)

    def snapshot():
        return {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}

    partial = source / "download.part"
    partial.write_bytes(b"unfinished")
    before = snapshot()
    [receipt] = cli("runs", "--run-id", run_id)
    assert receipt["quarantine_files"] == 2
    assert receipt["recovery_unresolved"] is False
    command = ("restore", run_id, "--path", original.as_posix())
    preview = cli(*command, "--dry-run")
    assert preview == {"run_id": run_id, "dry_run": True, "restored": [str(original)], "skipped": []}
    assert snapshot() == before

    # Simulate a new download arriving after the preview.
    original.write_bytes(b"new")
    for extra in [("--dry-run",), ()]:
        conflict = cli(*command, *extra)
        assert not conflict["restored"]
        assert "already exists" in conflict["skipped"][0]
        assert original.read_bytes() == b"new"
        assert (saved / original.relative_to(source)).read_bytes() == b"saved"

    original.rename(source / "user-kept.nfo")
    assert cli(*command, "--dry-run") == preview
    assert cli(*command) == {**preview, "dry_run": False}
    replay = cli(*command)
    assert not replay["restored"] and replay["skipped"]
    assert original.read_bytes() == b"saved"
    assert not (saved / original.relative_to(source)).exists()
    assert not sibling.exists()
    assert (saved / sibling.relative_to(source)).read_bytes() == b"saved"
    assert partial.read_bytes() == b"unfinished"
    assert (source / "user-kept.nfo").read_bytes() == b"new"
