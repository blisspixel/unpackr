"""
Reversible removal for Unpackr.

Every file or folder a run removes goes through a ``Remover``. Depending on
``delete_mode`` it is moved to ``<source>/.unpackr-quarantine/<run_id>/`` (the
default), sent to the desktop trash, or deleted permanently. Each removal, and
each video moved to the destination, is appended to the run journal
``<source>/.unpackr-runs/<run_id>.jsonl`` so ``unpackr restore`` can put
quarantined files back and reverse moves.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from unpackr.utils.defensive import ErrorRecovery
from unpackr.utils.filesystem_policy import delete_tree_safely, fsync_dir, is_linklike
from unpackr.utils.presentation import format_bytes
from unpackr.utils.trash import send_to_trash

DELETE_MODES = ("quarantine", "trash", "permanent")
QUARANTINE_DIR = ".unpackr-quarantine"
RUNS_DIR = ".unpackr-runs"
INTERNAL_PREFIX = ".unpackr-"
RUN_ID_FORMAT = "%Y%m%d-%H%M%S"
RUN_ID_UTC_FORMAT = "%Y%m%d-%H%M%SZ"
_RUN_ID_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<seq>\d+)$")
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_run_id(run_id: str) -> str:
    """Validate a run id so it cannot traverse directories or reference parent paths."""
    if not run_id or ".." in run_id or "/" in run_id or "\\" in run_id or not _SAFE_RUN_ID_RE.match(run_id):
        raise ValueError(f"invalid run id: {run_id!r}")
    return run_id


def is_internal(path: Path) -> bool:
    """True for Unpackr's own state under the source (quarantine, journals, resume state).

    Matches case-insensitively and ignores trailing Windows dots/spaces so archives
    cannot poison ``.unpackr-runs`` or ``.unpackr-state.json`` on NTFS/APFS.
    """
    prefix = INTERNAL_PREFIX.casefold()
    return any(part.rstrip(". ").casefold().startswith(prefix) for part in path.parts)


def _run_id_exists(source_root: Path, run_id: str) -> bool:
    runs_dir = source_root / RUNS_DIR
    q_dir = source_root / QUARANTINE_DIR
    return (
        os.path.lexists(runs_dir / f"{run_id}.jsonl")
        or os.path.lexists(runs_dir / f"{run_id}.pending")
        or os.path.lexists(q_dir / run_id)
    )


def new_run_id(now: datetime | None = None, source_root: Path | None = None) -> str:
    """Return a UTC run id (``YYYYMMDD-HHMMSSZ``), adding ``-2``, ``-3`` on collision."""
    if now is None:
        dt = datetime.now(UTC)
    elif now.tzinfo is not None:
        dt = now.astimezone(UTC)
    else:
        dt = now.replace(tzinfo=UTC)
    base = dt.strftime(RUN_ID_UTC_FORMAT)
    if source_root is None or not _run_id_exists(source_root, base):
        return base
    seq = 2
    while _run_id_exists(source_root, f"{base}-{seq}"):
        seq += 1
    return f"{base}-{seq}"


def _tree_size(path: Path) -> tuple[int, int]:
    """(files, bytes) under path, without following links."""
    try:
        st = path.lstat()
    except OSError:
        return 1, 0
    if path.is_symlink() or path.is_junction() or not os.path.isdir(path):
        return 1, st.st_size
    files = total = 0
    stack: list[str] = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink() or entry.is_junction():
                            files += 1
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            files += 1
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        files += 1
        except OSError:
            continue
    return files, total


class RecoveryPrepareError(OSError):
    """The recovery record could not be prepared. The original path was not touched."""


class RunJournal:
    """Append-only JSON Lines record of one run's removals and moves.

    A prepared sidecar is written and fsynced before any byte moves. The JSONL
    line is the completed record. If that append fails, the sidecar is enough
    for ``restore`` to replay the action. A partial JSONL line is ignored;
    it never hides a sidecar that was already written.
    """

    def __init__(self, source_root: Path, run_id: str) -> None:
        validate_run_id(run_id)
        self.path = source_root / RUNS_DIR / f"{run_id}.jsonl"
        self.pending_dir = source_root / RUNS_DIR / f"{run_id}.pending"
        self.run_id = run_id
        self.source_root = source_root
        # Test hook: names of the next operations that should raise OSError.
        self.failures: list[str] = []
        self._synced_dirs: set[Path] = set()

    def _ensure_dir_synced(self, directory: Path) -> None:
        """Create ``directory`` if needed and sync newly created directory entries on POSIX."""
        if directory in self._synced_dirs and directory.is_dir():
            return
        missing: list[Path] = []
        cur = directory
        while not os.path.lexists(cur) and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        directory.mkdir(parents=True, exist_ok=True)
        if missing:
            fsync_dir(cur)
            for created in reversed(missing):
                fsync_dir(created)
                self._synced_dirs.add(created)
        else:
            self._synced_dirs.add(directory)

    def _take(self, kind: str) -> bool:
        if self.failures and self.failures[0] == kind:
            self.failures.pop(0)
            return True
        return False

    def _refuse_symlink(self, path: Path) -> None:
        """Refuse to write recovery state through a symlink/junction (even dangling) or outside source."""
        if is_linklike(path):
            raise RecoveryPrepareError(f"refusing to use symlink/junction for recovery state: {path}")
        root = self.source_root.resolve()
        cur = path
        while True:
            if os.path.lexists(cur) and is_linklike(cur):
                raise RecoveryPrepareError(f"refusing to use symlink/junction for recovery state: {cur}")
            if cur == self.source_root:
                break
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        probe = path if os.path.lexists(path) else path.parent
        if os.path.lexists(probe):
            resolved = probe.resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise RecoveryPrepareError(f"recovery path escapes the source tree: {path}") from exc

    def _atomic_write(self, path: Path, entry: dict[str, Any]) -> None:
        self._refuse_symlink(path.parent)
        self._refuse_symlink(path)
        self._ensure_dir_synced(path.parent)
        self._refuse_symlink(path.parent)
        temporary = path.with_name(path.name + ".tmp")
        self._refuse_symlink(temporary)
        payload = json.dumps(entry, sort_keys=True) + "\n"
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        fsync_dir(path.parent)

    def prepare(self, entry: dict[str, Any]) -> str:
        """Durably record an action before the bytes move. Raises if nothing was stored."""
        if self._take("prepare"):
            raise RecoveryPrepareError("injected prepare failure")
        action_id = str(entry.get("id") or uuid.uuid4().hex)
        record = {
            "time": datetime.now().isoformat(timespec="seconds"),
            **entry,
            "id": action_id,
            "state": "prepared",
        }
        try:
            self._atomic_write(self.pending_dir / f"{action_id}.json", record)
        except RecoveryPrepareError:
            raise
        except OSError as exc:
            raise RecoveryPrepareError(f"could not persist recovery record: {exc}") from exc
        return action_id

    def complete(self, action_id: str, entry: dict[str, Any]) -> None:
        """Record that the relocation finished. The prepared sidecar stays if this cannot."""
        record = {
            "time": datetime.now().isoformat(timespec="seconds"),
            **entry,
            "id": action_id,
            "state": "complete",
        }
        if self._take("complete"):
            raise OSError("injected complete failure")
        self._atomic_write(self.pending_dir / f"{action_id}.complete.json", record)
        if self._take("complete-append"):
            raise OSError("injected complete-append failure")
        self._append(record)
        prepared = self.pending_dir / f"{action_id}.json"
        with contextlib.suppress(OSError):
            prepared.unlink(missing_ok=True)

    def abort(self, action_id: str) -> None:
        """Forget a prepared action whose relocation did not happen."""
        note = {"id": action_id, "state": "aborted", "time": datetime.now().isoformat(timespec="seconds")}
        with contextlib.suppress(OSError):
            self._atomic_write(self.pending_dir / f"{action_id}.aborted.json", note)
            (self.pending_dir / f"{action_id}.json").unlink(missing_ok=True)

    def _append(self, entry: dict[str, Any]) -> None:
        self._refuse_symlink(self.path.parent)
        self._refuse_symlink(self.path)
        existed = os.path.lexists(self.path)
        self._ensure_dir_synced(self.path.parent)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if not existed:
            fsync_dir(self.path.parent)

    def write(self, entry: dict[str, Any]) -> None:
        """Append one completed record. Used by callers that already relocated nothing sensitive."""
        self._append({"time": datetime.now().isoformat(timespec="seconds"), "state": "complete", **entry})

    @staticmethod
    def read(path: Path) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            if is_linklike(path):
                return entries
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            return entries
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError, RecursionError, ValueError:
                entry = None
            if isinstance(entry, dict):
                entries.append(cast(dict[str, Any], entry))
            else:
                logging.warning(f"Skipping unreadable journal line in {path}")
        return entries

    def read_sidecars(self) -> list[dict[str, Any]]:
        return _sidecar_entries(self.pending_dir)


@dataclass
class Remover:
    """Removes files and folders according to ``mode`` and journals every action."""

    mode: str = "permanent"
    source_root: Path | None = None
    run_id: str = ""
    journal: RunJournal | None = None
    quarantined_files: int = 0
    quarantined_bytes: int = 0
    trashed_files: int = 0
    removed_files: int = 0
    removed_bytes: int = 0
    recovery_unconfirmed: bool = False

    def __post_init__(self) -> None:
        if self.mode not in DELETE_MODES:
            raise ValueError(f"unknown delete_mode: {self.mode}")
        if self.mode == "quarantine" and self.source_root is None:
            raise ValueError("quarantine mode needs a source root")
        if not self.run_id:
            self.run_id = new_run_id(source_root=self.source_root)
        else:
            validate_run_id(self.run_id)
        if self.journal is None and self.source_root is not None:
            self.journal = RunJournal(self.source_root, self.run_id)

    @property
    def quarantine_dir(self) -> Path | None:
        if self.source_root is None:
            return None
        return self.source_root / QUARANTINE_DIR / self.run_id

    def _relative(self, path: Path) -> Path:
        if self.source_root is not None:
            try:
                return path.absolute().relative_to(self.source_root.absolute())
            except ValueError:
                pass
        return Path("_outside") / path.name

    def _quarantine_target(self, path: Path) -> Path:
        if self.quarantine_dir is None:
            raise ValueError("quarantine mode needs a source root")
        base = self.quarantine_dir / self._relative(path)
        target = base
        parent = base.parent
        stem = base.stem
        suffix = base.suffix
        counter = 1
        while os.path.lexists(target):
            target = parent / f"{stem}.{counter}{suffix}"
            counter += 1
        return target

    def _count_removed(self, files: int, size: int) -> None:
        self.removed_files += files
        self.removed_bytes += size

    def _prepare(self, entry: dict[str, Any]) -> str | None:
        if self.journal is None:
            return None
        return self.journal.prepare(entry)

    def _finish(self, action_id: str | None, entry: dict[str, Any]) -> None:
        if self.journal is None or action_id is None:
            return
        try:
            self.journal.complete(action_id, entry)
        except OSError as exc:
            self.recovery_unconfirmed = True
            logging.error(f"Recovery record for {entry.get('src')} is incomplete: {exc}")

    def prepare_move(self, source: Path, destination: Path) -> str | None:
        """Record a destination move before it happens. Raises RecoveryPrepareError on failure."""
        try:
            stat = source.stat()
            extra: dict[str, Any] = {"bytes": stat.st_size, "mtime": stat.st_mtime, "mtime_ns": stat.st_mtime_ns}
        except OSError:
            extra = {}
        return self._prepare(
            {"op": "moved", "src": str(source), "reason": "video_moved", "dst": str(destination), **extra}
        )

    def finish_move(self, action_id: str | None, source: Path, destination: Path) -> None:
        extra: dict[str, Any] = {"dst": str(destination)}
        try:
            stat = destination.stat()
            extra["bytes"] = stat.st_size
            extra["mtime"] = stat.st_mtime
            extra["mtime_ns"] = stat.st_mtime_ns
        except OSError:
            pass
        self._finish(action_id, {"op": "moved", "src": str(source), "reason": "video_moved", **extra})

    def abort_move(self, action_id: str | None) -> None:
        if self.journal is not None and action_id is not None:
            self.journal.abort(action_id)

    def _fail_relocation(self, action_id: str | None, path: Path) -> None:
        """Abort only while the original is still in place.

        Once the original is gone the prepared record is the only way restore can
        replay the action, so it stays and the run is marked unconfirmed.
        """
        if path.exists():
            self.abort_move(action_id)
            return
        self.recovery_unconfirmed = True
        logging.error(
            f"Recovery record for {path} is unconfirmed: the original is gone and the completion record was not written"
        )

    def remove(
        self,
        path: Path,
        reason_code: str,
        permanent: Callable[[Path], None] | None = None,
    ) -> str:
        """Remove a file or folder. Returns the disposal used ("quarantine", "trash" or "permanent").

        The recovery record is prepared before anything is relocated. A prepare
        failure leaves the original untouched and raises RecoveryPrepareError.
        If the relocation finishes and the completion record cannot be written,
        the prepared record stays so restore can replay it, and
        ``recovery_unconfirmed`` is set.

        ``permanent`` performs a permanent delete for this kind of path; it is used in
        permanent mode. Raises OSError (including PermissionError) when the path stays.
        """
        files, size = _tree_size(path)
        if self.mode == "quarantine":
            if self.source_root is not None:
                quarantine_root = self.source_root / QUARANTINE_DIR
                if is_linklike(quarantine_root) or (
                    self.quarantine_dir is not None and is_linklike(self.quarantine_dir)
                ):
                    raise RecoveryPrepareError(f"refusing to quarantine through symlink/junction {quarantine_root}")
            target = self._quarantine_target(path)
            if self.source_root is not None and not _path_stays_within(
                target.parent, (self.source_root / QUARANTINE_DIR).resolve()
            ):
                raise RecoveryPrepareError(f"quarantine target escapes quarantine root: {target}")
            action_id = self._prepare(
                {
                    "op": "quarantined",
                    "src": str(path),
                    "reason": reason_code,
                    "dst": str(target),
                    "files": files,
                    "bytes": size,
                }
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                # For directories, prefer atomic os.rename on the same filesystem so a locked
                # file inside a folder fails cleanly without shutil.move's copytree+rmtree
                # fallback partially destroying unlocked files before failing.
                if path.is_dir() and not is_linklike(path):
                    try:
                        os.rename(path, target)
                    except OSError as rename_exc:
                        if getattr(rename_exc, "errno", None) == 18:  # EXDEV: cross-device link
                            shutil.move(str(path), str(target))
                        else:
                            raise
                else:
                    shutil.move(str(path), str(target))
                fsync_dir(target.parent)
            except Exception:
                # Never discard target unless the source tree is proven intact (same file count).
                if os.path.lexists(path) and os.path.lexists(target):
                    src_files, _src_bytes = _tree_size(path)
                    if src_files >= files:
                        _discard_partial(target)
                if os.path.lexists(target):
                    # Partial files survived in quarantine target: keep prepared record for restore!
                    self.recovery_unconfirmed = True
                    logging.error(
                        f"Partial relocation kept in quarantine at {target}; leaving prepared recovery record intact"
                    )
                else:
                    self._fail_relocation(action_id, path)
                raise
            self.quarantined_files += files
            self.quarantined_bytes += size
            self._finish(
                action_id,
                {
                    "op": "quarantined",
                    "src": str(path),
                    "reason": reason_code,
                    "dst": str(target),
                    "files": files,
                    "bytes": size,
                },
            )
            return "quarantine"
        if self.mode == "trash":
            action_id = self._prepare(
                {"op": "trashed", "src": str(path), "reason": reason_code, "files": files, "bytes": size}
            )
            try:
                target = send_to_trash(path)
            except Exception:
                self._fail_relocation(action_id, path)
                raise
            self.trashed_files += files
            self._count_removed(files, size)
            self._finish(
                action_id,
                {
                    "op": "trashed",
                    "src": str(path),
                    "reason": reason_code,
                    "dst": str(target),
                    "files": files,
                    "bytes": size,
                },
            )
            return "trash"
        action_id = self._prepare(
            {"op": "deleted", "src": str(path), "reason": reason_code, "files": files, "bytes": size}
        )
        try:
            if permanent is not None:
                permanent(path)
            elif path.is_dir() and not is_linklike(path):
                delete_tree_safely(path)
            else:
                path.unlink()
        except Exception:
            self._fail_relocation(action_id, path)
            raise
        self._count_removed(files, size)
        self._finish(
            action_id, {"op": "deleted", "src": str(path), "reason": reason_code, "files": files, "bytes": size}
        )
        return "permanent"

    def record_move(self, source: Path, destination: Path) -> None:
        """Journal a video that has already been moved. Prefer prepare_move before the move."""
        try:
            action_id = self.prepare_move(source, destination)
        except RecoveryPrepareError as exc:
            self.recovery_unconfirmed = True
            logging.error(f"Could not prepare recovery record for {source}: {exc}")
            return
        self.finish_move(action_id, source, destination)

    def record_generated(self, path: Path, reason_code: str = "generated_output") -> None:
        """Journal a file generated during the run (for example a PAR2 repair output).

        Undo never deletes generated extras; recording them lets ``restore_run``
        identify them separately from restored originals and skipped conflicts.
        """
        if self.journal is None:
            return
        extra: dict[str, Any] = {}
        with contextlib.suppress(OSError):
            extra["bytes"] = path.lstat().st_size
        try:
            self.journal.write(
                {
                    "id": f"generated:{uuid.uuid4().hex}",
                    "op": "generated",
                    "src": str(path),
                    "reason": reason_code,
                    **extra,
                }
            )
        except OSError as exc:
            logging.warning(f"Could not record generated file {path}: {exc}")


# ---------------------------------------------------------------------------
# Runs, restore and retention
# ---------------------------------------------------------------------------


@dataclass
class RunInfo:
    run_id: str
    journal: Path
    counts: dict[str, int]
    quarantine_files: int
    quarantine_bytes: int


def _split_run_id(run_id: str) -> tuple[str, int]:
    """Split an optional numeric collision suffix (``20261101-084000Z-2`` -> base, 2)."""
    match = _RUN_ID_SUFFIX_RE.match(run_id)
    if match:
        candidate_base = match.group("base")
        # Only strip when the prefix parses as a timestamp run id.
        if _parse_run_id_timestamp(candidate_base) is not None:
            return candidate_base, int(match.group("seq"))
    return run_id, 1


def _parse_run_id_timestamp(base: str) -> float | None:
    """Parse UTC (``YYYYMMDD-HHMMSSZ``), offset, or legacy local run id into epoch seconds."""
    if base.endswith("Z"):
        try:
            return datetime.strptime(base, RUN_ID_UTC_FORMAT).replace(tzinfo=UTC).timestamp()
        except ValueError:
            return None
    for fmt in ("%Y%m%d-%H%M%S%z", RUN_ID_FORMAT):
        try:
            return datetime.strptime(base, fmt).timestamp()
        except ValueError:
            continue
    return None


def _run_id_time(run_id: str, hint: Path | None = None) -> float:
    """Chronology of a run id. Timestamp ids use their UTC/legacy clock; others use mtime."""
    base, _seq = _split_run_id(run_id)
    parsed = _parse_run_id_timestamp(base)
    if parsed is not None:
        return parsed
    if hint is not None:
        try:
            return hint.stat().st_mtime
        except OSError:
            return 0.0
    return 0.0


def list_runs(source_root: Path) -> list[RunInfo]:
    """Newest run id first, whether its records are a journal, sidecars, or both."""
    runs_dir = source_root / RUNS_DIR
    if is_linklike(runs_dir) or not runs_dir.is_dir():
        return []
    found: dict[str, Path] = {}
    hints: dict[str, Path] = {}
    for journal in runs_dir.glob("*.jsonl"):
        if is_linklike(journal):
            continue
        found[journal.stem] = journal
        hints[journal.stem] = journal
    for pending in runs_dir.glob("*.pending"):
        if not pending.is_dir() or is_linklike(pending):
            continue
        run_id = pending.name[: -len(".pending")]
        found.setdefault(run_id, runs_dir / f"{run_id}.jsonl")
        hints.setdefault(run_id, pending)
    ordered = sorted(
        found,
        key=lambda run_id: (_run_id_time(run_id, hints.get(run_id)), _split_run_id(run_id)[1], run_id),
        reverse=True,
    )
    infos: list[RunInfo] = []
    for run_id in ordered:
        counts: dict[str, int] = {}
        for entry in load_run_entries(source_root, run_id):
            op = str(entry.get("op", "?"))
            counts[op] = counts.get(op, 0) + 1
        qdir = source_root / QUARANTINE_DIR / run_id
        qfiles, qbytes = _tree_size(qdir) if qdir.exists() else (0, 0)
        infos.append(RunInfo(run_id, found[run_id], counts, qfiles, qbytes))
    return infos


@dataclass
class RestoreResult:
    restored: list[str] = field(default_factory=list[str])
    skipped: list[str] = field(default_factory=list[str])
    generated: list[str] = field(default_factory=list[str])


def _path_stays_within(path: Path, root_resolved: Path) -> bool:
    """Return True when ``path`` resolves inside ``root_resolved`` without crossing linklike ancestors."""
    try:
        resolved = path.resolve(strict=False)
        resolved.relative_to(root_resolved)
    except OSError, RuntimeError, ValueError:
        return False
    cur = path
    while True:
        if os.path.lexists(cur) and is_linklike(cur):
            return False
        try:
            if cur.resolve(strict=False) == root_resolved:
                break
        except OSError:
            return False
        if cur.parent == cur:
            break
        cur = cur.parent
    return True


def restore_run(source_root: Path, run_id: str, path_glob: str | None = None, dry_run: bool = False) -> RestoreResult:
    """Put quarantined files back and reverse moves for one run, newest action first."""
    try:
        validate_run_id(run_id)
    except ValueError as exc:
        raise FileNotFoundError(str(exc)) from exc
    runs_root = source_root / RUNS_DIR
    qroot_raw = source_root / QUARANTINE_DIR
    if is_linklike(runs_root) or is_linklike(qroot_raw):
        raise FileNotFoundError(f"Refusing to restore through symlinked internal directory in {source_root}")
    journal = runs_root / f"{run_id}.jsonl"
    pending = runs_root / f"{run_id}.pending"
    if not journal.is_file() and not pending.is_dir():
        raise FileNotFoundError(f"No journal for run {run_id} in {runs_root}")
    source_resolved = source_root.resolve()
    run_quarantine_root = (qroot_raw / run_id).resolve()
    result = RestoreResult()
    seen_generated: set[str] = set()

    for entry in reversed(load_run_entries(source_root, run_id)):
        op = entry.get("op")
        src = Path(entry.get("src", ""))
        dst = Path(entry["dst"]) if entry.get("dst") else None
        label = str(src)
        if path_glob and not fnmatch.fnmatch(src.as_posix(), path_glob) and not fnmatch.fnmatch(src.name, path_glob):
            continue
        if op == "quarantined" and dst is not None:
            if not _path_stays_within(src, source_resolved):
                result.skipped.append(f"{label}: restore target escapes source directory")
                continue
            try:
                rel_src = src.resolve(strict=False).relative_to(source_resolved)
            except ValueError:
                rel_src = Path(src.name)
            if is_internal(rel_src):
                result.skipped.append(f"{label}: refusing to restore into internal Unpackr path")
                continue
            if not _path_stays_within(dst, run_quarantine_root):
                result.skipped.append(f"{label}: quarantine path is outside {QUARANTINE_DIR}/{run_id}")
                continue
            if not os.path.lexists(dst):
                result.skipped.append(f"{label}: no longer in quarantine (purged?)")
                continue
            if os.path.lexists(src):
                result.skipped.append(f"{label}: something already exists at the original path")
                continue
            if not dry_run:
                src.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_file() and not is_linklike(dst):
                    if not ErrorRecovery.safe_move(dst, src, atomic=False):
                        result.skipped.append(f"{label}: could not restore quarantined file from {dst}")
                        continue
                else:
                    shutil.move(str(dst), str(src))
                    fsync_dir(src.parent)
            result.restored.append(label)
        elif op == "moved" and dst is not None:
            if not _path_stays_within(src, source_resolved):
                result.skipped.append(f"{label}: restore target escapes source directory")
                continue
            try:
                rel_src = src.resolve(strict=False).relative_to(source_resolved)
            except ValueError:
                rel_src = Path(src.name)
            if is_internal(rel_src):
                result.skipped.append(f"{label}: refusing to restore into internal Unpackr path")
                continue
            if is_linklike(dst):
                result.skipped.append(f"{label}: destination entry is a symlink or junction")
                continue
            if not dst.exists():
                result.skipped.append(f"{label}: no longer at {dst}")
                continue
            if not dst.is_file():
                result.skipped.append(f"{label}: refusing to restore non-file destination {dst}")
                continue
            if "bytes" not in entry or "mtime" not in entry:
                result.skipped.append(f"{label}: move record lacks size/mtime verification")
                continue
            stat = dst.stat()
            # Only legacy records need the coarse timestamp tolerance.
            time_changed = (
                stat.st_mtime_ns != entry["mtime_ns"]
                if "mtime_ns" in entry
                else abs(stat.st_mtime - entry["mtime"]) > 2
            )
            if stat.st_size != entry["bytes"] or time_changed:
                result.skipped.append(f"{label}: {dst} changed since the run")
                continue
            if os.path.lexists(src):
                result.skipped.append(f"{label}: something already exists at the original path")
                continue
            if not dry_run:
                src.parent.mkdir(parents=True, exist_ok=True)
                if not ErrorRecovery.safe_move(dst, src, atomic=False):
                    result.skipped.append(f"{label}: could not restore moved file from {dst}")
                    continue
            result.restored.append(label)
        elif op == "trashed":
            result.skipped.append(f"{label}: in the system trash; restore it from there")
        elif op == "deleted":
            result.skipped.append(f"{label}: deleted permanently")
        elif (
            op == "generated"
            and _path_stays_within(src, source_resolved)
            and os.path.lexists(src)
            and label not in seen_generated
        ):
            seen_generated.add(label)
            result.generated.append(label)
    result.skipped.extend(_journal_integrity_issues(source_root, run_id))
    if not dry_run:
        qdir = source_root / QUARANTINE_DIR / run_id
        _prune_empty_dirs(qdir)
    return result


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir() or is_linklike(root):
        return
    for current, _dirs, _files in os.walk(root, topdown=False):
        with contextlib.suppress(OSError):
            Path(current).rmdir()


def _run_time(run_dir: Path) -> float:
    base, _seq = _split_run_id(run_dir.name)
    parsed = _parse_run_id_timestamp(base)
    if parsed is not None:
        return parsed
    try:
        return run_dir.stat().st_mtime
    except OSError:
        return time.time()


def _remove_resolved_run_state(source_root: Path, run_id: str, *, keep_move_journal: bool = True) -> None:
    """Prune resolved sidecar dirs (and optionally non-move journals) after a quarantine purge."""
    runs_dir = source_root / RUNS_DIR
    if is_linklike(runs_dir) or not runs_dir.is_dir():
        return
    pending = runs_dir / f"{run_id}.pending"
    journal = runs_dir / f"{run_id}.jsonl"
    keep_journal = False
    if keep_move_journal:
        # A completed sidecar can be the sole Undo record after an exit
        # between its durable write and the JSONL append.
        moves = [entry for entry in RunJournal.read(journal) if entry.get("op") == "moved"]
        keep_journal = bool(moves)
        recorded = {entry["id"] for entry in moves if isinstance(entry.get("id"), str)}
        for entry in _sidecar_entries(pending):
            if entry.get("op") == "moved" and str(entry.get("id")) not in recorded:
                return
    if os.path.lexists(pending) and not is_linklike(pending):
        with contextlib.suppress(OSError):
            delete_tree_safely(pending)
    if not keep_journal and os.path.lexists(journal) and not is_linklike(journal):
        with contextlib.suppress(OSError):
            journal.unlink()


@dataclass
class PurgeResult:
    """Summary of a manual or retention quarantine purge."""

    purged_runs: list[str] = field(default_factory=list[str])
    bytes_freed: int = 0
    skipped_unresolved: list[str] = field(default_factory=list[str])


def purge_quarantine(source_root: Path, retention_days: int, now: datetime | None = None) -> tuple[int, int]:
    """Delete quarantined runs older than ``retention_days`` (0 keeps everything).

    Only direct children of ``<source>/.unpackr-quarantine`` are considered, and
    symlinks are never followed. Returns (runs_removed, bytes_freed).
    """
    qroot = source_root / QUARANTINE_DIR
    if retention_days <= 0 or not qroot.is_dir() or is_linklike(qroot):
        return 0, 0
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=retention_days)).timestamp()
    removed = freed = 0
    for run_dir in qroot.iterdir():
        if is_linklike(run_dir) or not run_dir.is_dir():
            continue
        if _run_time(run_dir) >= cutoff:
            continue
        if run_recovery_unresolved(source_root, run_dir.name):
            logging.warning(f"Keeping quarantined run {run_dir.name}: its recovery record is incomplete")
            continue
        _files, size = _tree_size(run_dir)
        try:
            delete_tree_safely(run_dir)
        except OSError as exc:
            logging.warning(f"Skipping quarantined run {run_dir.name} during purge: {exc}")
            continue
        _remove_resolved_run_state(source_root, run_dir.name, keep_move_journal=True)
        removed += 1
        freed += size
        logging.info(f"Purged quarantined run {run_dir.name} ({format_bytes(size)})")
    return removed, freed


def purge_runs(
    source_root: Path,
    *,
    older_than_days: int | None = None,
    run_id: str | None = None,
    purge_all: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> PurgeResult:
    """Purge quarantined run directories matching ``run_id``, ``older_than_days``, or ``purge_all``."""
    result = PurgeResult()
    qroot = source_root / QUARANTINE_DIR
    runs_dir = source_root / RUNS_DIR
    if is_linklike(qroot) or is_linklike(runs_dir):
        return result

    candidates: list[str] = []
    if run_id is not None:
        validate_run_id(run_id)
        if (
            (qroot.is_dir() and (qroot / run_id).is_dir() and not is_linklike(qroot / run_id))
            or (runs_dir / f"{run_id}.jsonl").is_file()
            or (runs_dir / f"{run_id}.pending").is_dir()
        ):
            candidates.append(run_id)
    else:
        seen: set[str] = set()
        if qroot.is_dir():
            for child in qroot.iterdir():
                if not is_linklike(child) and child.is_dir():
                    seen.add(child.name)
                    candidates.append(child.name)
        if runs_dir.is_dir():
            for entry in runs_dir.iterdir():
                if is_linklike(entry):
                    continue
                if entry.suffix == ".jsonl":
                    rid = entry.stem
                elif entry.name.endswith(".pending") and entry.is_dir():
                    rid = entry.name[: -len(".pending")]
                else:
                    continue
                if rid not in seen:
                    seen.add(rid)
                    candidates.append(rid)

    cutoff: float | None = None
    if not purge_all and run_id is None:
        days = 0 if older_than_days is None else max(0, older_than_days)
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=days)).timestamp()

    for rid in sorted(candidates):
        if run_recovery_unresolved(source_root, rid):
            result.skipped_unresolved.append(rid)
            continue
        qdir = qroot / rid
        if is_linklike(qdir):
            continue
        if cutoff is not None:
            ts = _run_time(qdir) if qdir.is_dir() else _run_id_time(rid, runs_dir / f"{rid}.jsonl")
            if ts >= cutoff:
                continue
        size = _tree_size(qdir)[1] if qdir.is_dir() else 0
        if not dry_run:
            if qdir.is_dir():
                try:
                    delete_tree_safely(qdir)
                except OSError as exc:
                    logging.warning(f"Skipping quarantined run {rid} during purge: {exc}")
                    continue
            _remove_resolved_run_state(source_root, rid, keep_move_journal=False)
        result.purged_runs.append(rid)
        result.bytes_freed += size
    return result


def _discard_partial(path: Path) -> None:
    """Remove a copy left behind when a relocation fails and the original is still in place."""
    try:
        if is_linklike(path) or path.is_file():
            path.unlink()
        elif path.is_dir():
            delete_tree_safely(path)
    except OSError as exc:
        logging.error(f"Could not remove partial relocation {path}: {exc}")


def _read_sidecar(path: Path) -> dict[str, Any] | None:
    if is_linklike(path):
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError:
        logging.warning(f"Skipping unreadable recovery sidecar {path}")
        return None
    return cast(dict[str, Any], entry) if isinstance(entry, dict) else None


def _sidecar_entries(pending_dir: Path) -> list[dict[str, Any]]:
    if not pending_dir.is_dir() or is_linklike(pending_dir):
        return []
    return [entry for path in sorted(pending_dir.glob("*.json")) if (entry := _read_sidecar(path)) is not None]


def load_run_entries(source_root: Path, run_id: str) -> list[dict[str, Any]]:
    """Completed and still-prepared actions for one run, one record each.

    A prepared sidecar wins when the JSONL line never landed. An aborted
    action is omitted. Legacy lines without an id are kept as-is.
    """
    journal = source_root / RUNS_DIR / f"{run_id}.jsonl"
    raw = RunJournal.read(journal) if journal.is_file() else []
    raw.extend(_sidecar_entries(source_root / RUNS_DIR / f"{run_id}.pending"))
    rank = {"prepared": 1, "complete": 2, "aborted": 3}
    legacy: list[dict[str, Any]] = []
    chosen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for entry in raw:
        action_id = entry.get("id")
        if not isinstance(action_id, str) or not action_id:
            if entry.get("state") != "aborted":
                legacy.append(entry)
            continue
        state = str(entry.get("state") or "complete")
        if action_id not in chosen:
            order.append(action_id)
            chosen[action_id] = {**entry, "state": state}
            continue
        current = chosen[action_id]
        if rank.get(state, 0) >= rank.get(str(current.get("state")), 0):
            chosen[action_id] = {**current, **entry, "state": state}
    actions = list(legacy)
    actions.extend(chosen[action_id] for action_id in order if chosen[action_id].get("state") != "aborted")
    return actions


def _journal_integrity_issues(source_root: Path, run_id: str) -> list[str]:
    """Return human-recovery warnings for unreadable, truncated, or symlinked journal/sidecar files."""
    issues: list[str] = []
    runs_dir = source_root / RUNS_DIR
    if is_linklike(runs_dir):
        return [f"{runs_dir}: symlinked or junctioned runs directory refused; inspect recovery records manually"]

    journal = runs_dir / f"{run_id}.jsonl"
    if is_linklike(journal):
        issues.append(f"{journal}: symlinked or junctioned journal refused; inspect recovery records manually")
    elif os.path.lexists(journal):
        try:
            text = journal.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            issues.append(f"{journal}: unreadable journal file; inspect recovery records manually")
        else:
            bad_lines = 0
            for raw_line in text.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError, RecursionError, ValueError:
                    bad_lines += 1
                    continue
                if not isinstance(parsed, dict):
                    bad_lines += 1
            if bad_lines:
                issues.append(
                    f"{journal}: {bad_lines} unreadable or truncated journal line(s); inspect recovery records manually"
                )

    pending = runs_dir / f"{run_id}.pending"
    if is_linklike(pending):
        issues.append(f"{pending}: symlinked or junctioned pending directory refused; inspect quarantine manually")
    elif pending.is_dir():
        for path in sorted(pending.glob("*.json")):
            if is_linklike(path):
                issues.append(f"{path}: symlinked recovery sidecar refused; inspect quarantine manually")
                continue
            try:
                parsed_sidecar = json.loads(path.read_text(encoding="utf-8"))
            except OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError:
                issues.append(f"{path}: unreadable or corrupt recovery sidecar; inspect quarantine manually")
                continue
            if not isinstance(parsed_sidecar, dict):
                issues.append(f"{path}: unreadable or corrupt recovery sidecar; inspect quarantine manually")
    return issues


def run_recovery_unresolved(source_root: Path, run_id: str) -> bool:
    """True when a prepared record has no completed or aborted partner, or journal state is corrupt.

    Those quarantined bytes must not be purged: restore can still replay them or a
    human operator must inspect corrupt recovery records. A quarantine directory
    with no pending record and an intact journal keeps the historical purge.
    """
    if _journal_integrity_issues(source_root, run_id):
        return True
    pending = source_root / RUNS_DIR / f"{run_id}.pending"
    if is_linklike(pending):
        return True
    if not pending.is_dir():
        return False
    for path in pending.glob("*.json"):
        if path.name.endswith((".complete.json", ".aborted.json")):
            continue
        # A truncated or mismatched marker must not authorize a purge.
        for state in ("complete", "aborted"):
            marker = pending / f"{path.stem}.{state}.json"
            if marker.is_file():
                entry = _read_sidecar(marker)
                if entry and entry.get("id") == path.stem and entry.get("state") == state:
                    break
        else:
            return True
    return False


def iter_quarantine(source_root: Path) -> Iterator[Path]:
    qroot = source_root / QUARANTINE_DIR
    if qroot.is_dir():
        yield from (p for p in qroot.iterdir() if p.is_dir() and not p.is_symlink())
