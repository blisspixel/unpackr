"""
A per-source lock so two runs never process the same downloads folder at once.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import TextIO

from unpackr.utils.filesystem_policy import is_linklike

LOCK_NAME = ".unpackr-lock"
# Windows byte-range locks block reads of the locked bytes; lock one far past the PID text.
_WIN_LOCK_OFFSET = 1 << 20


class RunLock:
    """Exclusive lock on ``<source>/.unpackr-lock`` so overlapping runs exit cleanly.

    The lock is held through an open file handle (flock on POSIX, msvcrt on Windows),
    so it is released by the OS if the process dies; a stale file never blocks a run.
    """

    def __init__(self, source: Path) -> None:
        self.path = Path(source) / LOCK_NAME
        self._handle: TextIO | None = None

    def acquire(self) -> bool:
        if is_linklike(self.path):
            return False
        if sys.platform == "win32":
            try:
                handle = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115 - kept open while the lock is held
            except OSError:
                return False
            try:
                import msvcrt

                handle.seek(_WIN_LOCK_OFFSET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                return False
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            self._handle = handle
            return True

        import fcntl

        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(3):
            if is_linklike(self.path):
                return False
            try:
                fd = os.open(self.path, flags, 0o600)
            except OSError:
                return False
            handle = os.fdopen(fd, "r+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fd_stat = os.fstat(handle.fileno())
                path_stat = os.lstat(self.path)
            except FileNotFoundError:
                handle.close()
                continue
            except OSError:
                handle.close()
                return False
            # If the previous holder unlinked the lockfile just before closing, retry on a fresh inode.
            if fd_stat.st_ino != path_stat.st_ino or fd_stat.st_dev != path_stat.st_dev:
                handle.close()
                continue
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            self._handle = handle
            return True
        return False

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(_WIN_LOCK_OFFSET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                # Unlink while still holding the exclusive lock so no waiter locks the old inode;
                # acquire() checks st_ino/st_dev to close any remaining race window.
                with contextlib.suppress(OSError):
                    self.path.unlink()
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                self.path.unlink()

    def holder(self) -> str | None:
        """PID written by the current holder, for messages."""
        try:
            if is_linklike(self.path):
                return None
            return self.path.read_text(encoding="utf-8", errors="replace").strip() or None
        except OSError:
            return None

    def __enter__(self) -> RunLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()
