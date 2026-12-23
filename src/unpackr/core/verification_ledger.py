"""Persistent SQLite verification ledger for incremental ``vhealth`` runs.

Tracks verified healthy video files by canonical path and OS file identity
(``size``, ``mtime_ns``, POSIX ``ctime_ns``, ``dev``, ``ino``) plus rule
version so unchanged library files need not be full-decoded on every pass.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import stat
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from unpackr.utils.filesystem_policy import is_linklike
from unpackr.utils.platform_support import user_state_dir

RULES_VERSION = 1

_CORRUPT_SQLITE_ERROR_CODES = frozenset({11, 26})  # SQLITE_CORRUPT, SQLITE_NOTADB
_CORRUPTION_PHRASES = ("malformed", "not a database", "file is encrypted", "corrupt")


def _is_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    """Distinguish database corruption from transient lock, busy, or I/O OperationalError."""
    if not isinstance(exc, sqlite3.OperationalError):
        return True
    errcode = getattr(exc, "sqlite_errorcode", None)
    if errcode in _CORRUPT_SQLITE_ERROR_CODES:
        return True
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _CORRUPTION_PHRASES)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS verified_videos (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER,
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    rules_version INTEGER NOT NULL,
    resolution_w INTEGER,
    resolution_h INTEGER,
    duration_s REAL,
    is_low_quality INTEGER,
    verified_at REAL NOT NULL,
    tool_version TEXT NOT NULL
)
"""


def default_ledger_path() -> Path:
    """Return the default user-state SQLite path for the verification ledger."""
    return user_state_dir("unpackr") / "verification-ledger.sqlite3"


@dataclass(frozen=True)
class FileIdentity:
    """OS file identity snapshot used to detect any modification or replacement."""

    size: int
    mtime_ns: int
    ctime_ns: int | None
    dev: int
    ino: int


@dataclass(frozen=True)
class LedgerEntry:
    """Verified video record stored in the ledger."""

    path: str
    verdict: str
    rules_version: int
    resolution: tuple[int, int] | None
    verified_at: float
    tool_version: str
    duration_s: float | None = None
    is_low_quality: bool | None = None


def _canonical_key(path: Path) -> str:
    return str(path.resolve())


def file_identity(path: Path) -> FileIdentity | None:
    """Capture the current regular-file identity, returning None for links or missing files."""
    if is_linklike(path):
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    ctime_ns = st.st_ctime_ns if os.name == "posix" else None
    return FileIdentity(
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=ctime_ns,
        dev=st.st_dev,
        ino=st.st_ino,
    )


def _entry_from_row(
    ident: FileIdentity,
    row: tuple[object, ...],
    rules_version: int,
) -> LedgerEntry | None:
    (
        row_path,
        row_size,
        row_mtime_ns,
        row_ctime_ns,
        row_dev,
        row_ino,
        verdict,
        row_rules,
        res_w,
        res_h,
        verified_at,
        tool_version,
        duration_s,
        is_low_quality,
    ) = row
    if not isinstance(row_rules, (int, float)) or isinstance(row_rules, bool):
        return None
    if not isinstance(row_size, int) or not isinstance(row_mtime_ns, int):
        return None
    if not isinstance(row_dev, int) or not isinstance(row_ino, int):
        return None
    if not isinstance(verified_at, (int, float)) or isinstance(verified_at, bool):
        return None
    if verdict != "healthy" or int(row_rules) != rules_version:
        return None
    if row_size != ident.size or row_mtime_ns != ident.mtime_ns:
        return None
    if ident.ctime_ns is not None and (
        not isinstance(row_ctime_ns, int) or isinstance(row_ctime_ns, bool) or row_ctime_ns != ident.ctime_ns
    ):
        return None
    if ident.ino != 0 and row_ino != 0 and (row_dev != ident.dev or row_ino != ident.ino):
        return None
    resolution = (int(res_w), int(res_h)) if isinstance(res_w, int) and isinstance(res_h, int) else None
    parsed_dur = (
        float(duration_s) if isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) else None
    )
    parsed_low_q = (
        bool(is_low_quality) if isinstance(is_low_quality, int) and not isinstance(is_low_quality, bool) else None
    )
    return LedgerEntry(
        path=str(row_path),
        verdict=str(verdict),
        rules_version=int(row_rules),
        resolution=resolution,
        verified_at=float(verified_at),
        tool_version=str(tool_version or ""),
        duration_s=parsed_dur,
        is_low_quality=parsed_low_q,
    )


class VerificationLedger:
    """SQLite WAL ledger storing verified-healthy video identities."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_ledger_path()

    def _paths_safe(self, *, create_parent: bool) -> bool:
        try:
            if is_linklike(self.path.parent) or is_linklike(self.path):
                logging.warning(f"Refusing verification ledger with symlink path: {self.path}")
                return False
            for sidecar_ext in ("-wal", "-shm"):
                sidecar = Path(f"{self.path}{sidecar_ext}")
                if is_linklike(sidecar):
                    logging.warning(f"Refusing verification ledger with symlink sidecar: {sidecar}")
                    return False
            if create_parent:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if is_linklike(self.path.parent):
                    logging.warning(f"Refusing verification ledger inside symlink directory: {self.path.parent}")
                    return False
        except OSError as e:
            logging.warning(f"Could not prepare verification ledger directory {self.path.parent}: {e}")
            return False
        return True

    def _quarantine_corrupt(self) -> None:
        stamp = int(time.time())
        suffix = f".corrupt.{stamp}"
        candidate = self.path.with_name(f"{self.path.name}{suffix}")
        counter = 1
        while candidate.exists():
            candidate = self.path.with_name(f"{self.path.name}{suffix}.{counter}")
            counter += 1
        for sidecar_ext in ("", "-wal", "-shm"):
            src = Path(f"{self.path}{sidecar_ext}")
            if src.exists() and not is_linklike(src):
                dst = Path(f"{candidate}{sidecar_ext}")
                try:
                    os.replace(src, dst)
                except OSError:
                    with suppress(OSError):
                        src.unlink(missing_ok=True)
        logging.warning(f"Quarantined corrupt verification ledger {self.path} -> {candidate.name}")

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(_SCHEMA_SQL)
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(verified_videos)").fetchall()}
            if "duration_s" not in cols:
                conn.execute("ALTER TABLE verified_videos ADD COLUMN duration_s REAL")
            if "is_low_quality" not in cols:
                conn.execute("ALTER TABLE verified_videos ADD COLUMN is_low_quality INTEGER")
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def _connect(self, *, create: bool) -> sqlite3.Connection | None:
        if not create and not self.path.exists():
            return None
        if not self._paths_safe(create_parent=create):
            return None
        for attempt in range(2):
            try:
                return self._open_connection()
            except sqlite3.DatabaseError as e:
                if _is_corruption_error(e) and attempt == 0:
                    logging.warning(f"Verification ledger corrupt ({e}); rebuilding clean database")
                    self._quarantine_corrupt()
                    continue
                if not _is_corruption_error(e):
                    logging.warning(f"Verification ledger unavailable ({e}); skipping cache for this run")
                return None
            except OSError as e:
                logging.warning(f"Could not open verification ledger {self.path}: {e}")
                return None
        return None

    def lookup(self, path: Path, *, rules_version: int = RULES_VERSION) -> LedgerEntry | None:
        """Return the cached healthy LedgerEntry when identity and rules_version match."""
        return self.lookup_many([path], rules_version=rules_version).get(path)

    def lookup_many(self, paths: Iterable[Path], *, rules_version: int = RULES_VERSION) -> dict[Path, LedgerEntry]:
        """Batch-lookup cached healthy LedgerEntry records for ``paths`` over a single connection."""
        wanted: dict[str, list[tuple[Path, FileIdentity]]] = {}
        for path in paths:
            ident = file_identity(path)
            if ident is None:
                continue
            try:
                key = _canonical_key(path)
            except OSError:
                continue
            wanted.setdefault(key, []).append((path, ident))
        if not wanted:
            return {}

        for attempt in range(2):
            conn = self._connect(create=False)
            if conn is None:
                return {}
            keys = list(wanted)
            try:
                rows = conn.execute(
                    """
                    SELECT path, size, mtime_ns, ctime_ns, dev, ino, verdict,
                           rules_version, resolution_w, resolution_h, verified_at, tool_version,
                           duration_s, is_low_quality
                    FROM verified_videos
                    WHERE verdict = 'healthy'
                      AND rules_version = ?
                      AND path IN (SELECT value FROM json_each(?))
                    """,
                    (rules_version, json.dumps(keys)),
                ).fetchall()
            except sqlite3.DatabaseError as e:
                conn.close()
                if _is_corruption_error(e) and attempt == 0:
                    logging.warning(f"Verification ledger read failed ({e}); rebuilding clean database")
                    self._quarantine_corrupt()
                    continue
                if not _is_corruption_error(e):
                    logging.warning(f"Verification ledger read skipped ({e}); continuing without cache")
                return {}
            finally:
                with suppress(sqlite3.Error):
                    conn.close()

            hits: dict[Path, LedgerEntry] = {}
            for row in rows:
                row_key = str(row[0])
                matches = wanted.get(row_key)
                if not matches:
                    continue
                for path, ident in matches:
                    entry = _entry_from_row(ident, row, rules_version)
                    if entry is not None:
                        hits[path] = entry
            return hits
        return {}

    def record(
        self,
        path: Path,
        *,
        verdict: str,
        resolution: tuple[int, int] | None = None,
        duration_s: float | None = None,
        is_low_quality: bool | None = None,
        rules_version: int = RULES_VERSION,
        tool_version: str = "",
        verified_at: float | None = None,
    ) -> bool:
        """Record or update one file verification verdict in the ledger."""
        ident = file_identity(path)
        if ident is None:
            return False
        try:
            key = _canonical_key(path)
        except OSError:
            return False

        res_w = resolution[0] if resolution is not None else None
        res_h = resolution[1] if resolution is not None else None
        dur_val = float(duration_s) if duration_s is not None else None
        low_q_val = int(is_low_quality) if is_low_quality is not None else None
        ts = float(verified_at) if verified_at is not None else time.time()

        for attempt in range(2):
            conn = self._connect(create=True)
            if conn is None:
                return False
            try:
                conn.execute(
                    """
                    INSERT INTO verified_videos (
                        path, size, mtime_ns, ctime_ns, dev, ino, verdict,
                        rules_version, resolution_w, resolution_h, duration_s,
                        is_low_quality, verified_at, tool_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        size = excluded.size,
                        mtime_ns = excluded.mtime_ns,
                        ctime_ns = excluded.ctime_ns,
                        dev = excluded.dev,
                        ino = excluded.ino,
                        verdict = excluded.verdict,
                        rules_version = excluded.rules_version,
                        resolution_w = excluded.resolution_w,
                        resolution_h = excluded.resolution_h,
                        duration_s = excluded.duration_s,
                        is_low_quality = excluded.is_low_quality,
                        verified_at = excluded.verified_at,
                        tool_version = excluded.tool_version
                    """,
                    (
                        key,
                        ident.size,
                        ident.mtime_ns,
                        ident.ctime_ns,
                        ident.dev,
                        ident.ino,
                        verdict,
                        rules_version,
                        res_w,
                        res_h,
                        dur_val,
                        low_q_val,
                        ts,
                        tool_version,
                    ),
                )
                conn.commit()
                return True
            except sqlite3.DatabaseError as e:
                conn.close()
                if _is_corruption_error(e) and attempt == 0:
                    logging.warning(f"Verification ledger write failed ({e}); rebuilding clean database")
                    self._quarantine_corrupt()
                    continue
                if not _is_corruption_error(e):
                    logging.warning(f"Verification ledger write skipped ({e})")
                return False
            finally:
                with suppress(sqlite3.Error):
                    conn.close()
        return False

    def select_reverify_paths(
        self,
        paths: Iterable[Path],
        percent: int,
        *,
        rules_version: int = RULES_VERSION,
        entries: dict[Path, LedgerEntry] | None = None,
        min_age_seconds: float = 0.0,
        now: float | None = None,
    ) -> set[Path]:
        """Select the oldest-verified ``percent`` of cache-hitting paths for fresh re-verification."""
        if percent <= 0:
            return set()
        resolved_entries = entries if entries is not None else self.lookup_many(paths, rules_version=rules_version)
        hits = [(entry.verified_at, path) for path, entry in resolved_entries.items()]
        if not hits:
            return set()
        if percent >= 100:
            return {p for _, p in hits}
        cutoff = (now if now is not None else time.time()) - max(0.0, min_age_seconds)
        eligible = [(ts, path) for ts, path in hits if min_age_seconds <= 0.0 or ts <= cutoff]
        if not eligible:
            return set()
        eligible.sort(key=lambda item: item[0])
        count = max(1, math.ceil(len(eligible) * percent / 100))
        return {p for _, p in eligible[:count]}
