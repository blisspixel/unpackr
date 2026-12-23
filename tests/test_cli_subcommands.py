"""Tests for ``unpackr runs`` and ``unpackr purge`` CLI subcommands."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from unpackr.core.remover import QUARANTINE_DIR, RUNS_DIR, RUN_ID_FORMAT, RunJournal
from unpackr.core.run_lock import RunLock
from unpackr.utils import cli_subcommands


def _seed_quarantined_run(source: Path, run_id: str, size: int = 2048, age_days: int = 0) -> Path:
    qdir = source / QUARANTINE_DIR / run_id
    qdir.mkdir(parents=True, exist_ok=True)
    payload = qdir / "sample.bin"
    payload.write_bytes(b"x" * size)
    journal = RunJournal(source, run_id)
    journal.write({"action": "delete_file", "from": "sample.bin", "to": f"{QUARANTINE_DIR}/{run_id}/sample.bin"})
    if age_days > 0:
        old_ts = time.time() - age_days * 86400 - 300
        os.utime(payload, (old_ts, old_ts))
        os.utime(qdir, (old_ts, old_ts))
    return qdir


def test_purge_requires_scope(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path)])
    assert exc.value.code != 0


def test_purge_rejects_invalid_run_id_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--run-id", "../bad", "--json"])
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert "invalid run id" in data["error"]


def test_purge_older_than_dry_run_selects_only_old_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_id = (datetime.now(UTC) - timedelta(days=30)).strftime(RUN_ID_FORMAT)
    new_id = datetime.now(UTC).strftime(RUN_ID_FORMAT)
    old_dir = _seed_quarantined_run(tmp_path, old_id, size=1024, age_days=30)
    new_dir = _seed_quarantined_run(tmp_path, new_id, size=4096, age_days=0)

    rc = cli_subcommands.run_subcommand(
        ["purge", "--source", str(tmp_path), "--older-than", "7", "--dry-run", "--json"]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] is True
    assert data["purged_runs"] == [old_id]
    assert data["bytes_freed"] == 1024
    assert old_dir.exists()
    assert new_dir.exists()


def test_purge_aborts_without_yes_in_non_tty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = "20260101-120000"
    qdir = _seed_quarantined_run(tmp_path, rid, size=512, age_days=20)
    monkeypatch.setattr(cli_subcommands, "_stdin_is_tty", lambda: False)

    rc = cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--all", "--json"])
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert "confirmation required" in data["error"]
    assert qdir.exists()


def test_purge_all_with_yes_spares_unresolved_and_cleans_resolved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    resolved_id = "20260101-010000"
    unresolved_id = "20260102-010000"
    resolved_dir = _seed_quarantined_run(tmp_path, resolved_id, size=3072, age_days=10)
    unresolved_dir = _seed_quarantined_run(tmp_path, unresolved_id, size=1024, age_days=10)

    # Mark unresolved_id as having an unfinished prepared sidecar.
    unresolved_journal = RunJournal(tmp_path, unresolved_id)
    unresolved_journal.prepare({"action": "move_video", "from": "a.mkv", "to": "b.mkv"})

    rc = cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--all", "--yes", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] is False
    assert data["purged_runs"] == [resolved_id]
    assert data["bytes_freed"] == 3072
    assert data["skipped_unresolved"] == [unresolved_id]
    assert not resolved_dir.exists()
    assert not (tmp_path / RUNS_DIR / f"{resolved_id}.jsonl").exists()
    assert unresolved_dir.exists()


def test_purge_respects_run_lock_contention(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rid = "20260103-010000"
    qdir = _seed_quarantined_run(tmp_path, rid, size=256)

    with patch.object(RunLock, "acquire", return_value=False), patch.object(RunLock, "holder", return_value=9999):
        rc = cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--run-id", rid, "--yes", "--json"])

    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert "another unpackr run is working" in data["error"]
    assert qdir.exists()


def test_runs_filters_by_run_id_and_limit_and_flags_unresolved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid1 = "20260101-100000"
    rid2 = "20260102-100000"
    _seed_quarantined_run(tmp_path, rid1, size=512)
    _seed_quarantined_run(tmp_path, rid2, size=512)
    RunJournal(tmp_path, rid2).prepare({"action": "move_video", "from": "v.mkv", "to": "dst/v.mkv"})

    rc = cli_subcommands.run_subcommand(["runs", "--source", str(tmp_path), "--limit", "1", "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["run_id"] == rid2
    assert rows[0]["recovery_unresolved"] is True

    rc2 = cli_subcommands.run_subcommand(["runs", "--source", str(tmp_path), "--run-id", rid2])
    assert rc2 == 0
    text = capsys.readouterr().out
    assert rid2 in text
    assert "[incomplete recovery]" in text
    assert rid1 not in text


def test_purge_and_runs_text_and_interactive_tty_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli_subcommands.run_subcommand(["runs", "--source", str(empty)]) == 0
    assert "No runs recorded" in capsys.readouterr().out

    # Plain-text invalid run-id error and empty-purge message.
    assert cli_subcommands.run_subcommand(["purge", "--source", str(empty), "--run-id", "../bad"]) == 1
    assert "invalid run id" in capsys.readouterr().out
    assert cli_subcommands.run_subcommand(["purge", "--source", str(empty), "--all", "--yes"]) == 0
    assert "No eligible quarantined runs to purge." in capsys.readouterr().out

    r1 = _seed_quarantined_run(tmp_path, "20260101-110000", size=512)
    r2 = _seed_quarantined_run(tmp_path, "20260102-110000", size=512)
    _seed_quarantined_run(tmp_path, "20260103-110000", size=512)
    RunJournal(tmp_path, "20260103-110000").prepare({"action": "move_video", "from": "a.mkv", "to": "dst/a.mkv"})

    assert cli_subcommands.run_subcommand(["runs", "--source", str(tmp_path)]) == 0
    runs_out = capsys.readouterr().out
    assert "Total in quarantine:" in runs_out

    # TTY decline & EOF both abort without touching quarantine.
    monkeypatch.setattr(cli_subcommands, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    assert cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--run-id", "20260101-110000"]) == 1
    assert "purge aborted" in capsys.readouterr().out
    assert r1.exists()

    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))
    assert cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--run-id", "20260101-110000"]) == 1
    capsys.readouterr()

    # TTY confirmation 'y' deletes resolved runs and reports spared unresolved runs in plain text.
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    assert cli_subcommands.run_subcommand(["purge", "--source", str(tmp_path), "--all"]) == 0
    purge_out = capsys.readouterr().out
    assert "Purged 2 run(s)" in purge_out
    assert "Spared 1 run(s)" in purge_out
    assert not r1.exists() and not r2.exists()
