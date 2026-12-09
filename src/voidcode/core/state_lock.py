"""Shared runtime and exclusive maintenance leases for a state directory."""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path

STATE_LOCK_FILENAME = ".state-lock"


class StateDirectoryBusy(RuntimeError):
    """The state directory is currently leased in an incompatible mode."""


@contextmanager
def state_directory_lease(directory: Path, *, exclusive: bool = False) -> Generator[None]:
    """Hold a non-blocking SQLite lock on a dedicated, empty rollback-mode file."""
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / STATE_LOCK_FILENAME
    try:
        entry = lock.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(entry.st_mode) or entry.st_size:
            raise OSError(f"invalid state directory lock file: {lock}")

    with closing(sqlite3.connect(lock, timeout=0, isolation_level=None, check_same_thread=False)) as connection:
        try:
            if exclusive:
                connection.execute("BEGIN EXCLUSIVE")
            else:
                connection.execute("BEGIN")
                # A deferred transaction acquires its persistent shared lock on first read.
                connection.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                detail = "state directory is in use" if exclusive else "state directory maintenance is in progress"
                raise StateDirectoryBusy(f"{detail}: {directory}") from exc
            raise
        yield
