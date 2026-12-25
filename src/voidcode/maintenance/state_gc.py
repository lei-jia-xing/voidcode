"""Trace retained state references and safely reclaim unused files offline."""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.artifacts import SHA256_PATTERN
from ..core.local_store import LOCAL_DIRECTORY, collect_orphaned_local_dirs
from ..core.processes._spool import PROCESS_SPOOL_DIRECTORY, SPOOL_DATA_SUFFIXES, SPOOL_MARKER_SUFFIX
from ..core.state_lock import STATE_LOCK_FILENAME, state_directory_lease
from ..core.storage import DATABASE_FILENAME, inspect_database, open_read_only
from ..sdk.maintenance import ArtifactGarbage, StateGcPlan
from ._file_references import file_matches
from ._spool_gc import collect_expired_spool
from .state_usage import iter_state_files, persisted_artifact_mentions

if TYPE_CHECKING:
    import sqlite3

_ARTIFACT_DIRECTORY = "artifacts"
_DIGEST_BYTES = re.compile(rb"(?=([0-9a-fA-F]{64}))")
_DAY_NS = 86_400 * 1_000_000_000
_SQLITE_FILES = frozenset({DATABASE_FILENAME, f"{DATABASE_FILENAME}-wal", f"{DATABASE_FILENAME}-shm", f"{DATABASE_FILENAME}-journal"})


@dataclass(frozen=True, slots=True)
class _CasFile:
    path: Path
    size: int
    has_other_links: bool


def _cas_files(root: Path) -> dict[str, list[_CasFile]]:
    try:
        entry = root.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(entry.st_mode) or root.is_junction():
        raise OSError(f"artifact store must be a regular directory: {root}")
    entries: dict[str, list[_CasFile]] = {}
    for path in sorted(root.iterdir()):
        digest = path.name.removesuffix(".media")
        if SHA256_PATTERN.fullmatch(digest) is None:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"artifact entry must be a regular file: {path}")
        entries.setdefault(digest, []).append(_CasFile(path, info.st_size, info.st_nlink != 1))
    return entries


def _digests(data: bytes) -> Iterator[str]:
    for match in _DIGEST_BYTES.finditer(data):
        yield match[1].decode("ascii").lower()


def _file_digests(path: Path) -> Iterator[str]:
    for digest in file_matches(path, _DIGEST_BYTES, overlap=63):
        yield digest.decode("ascii").lower()


def _reference_paths(
    directory: Path,
    *,
    include_spool: bool,
    include_logs: bool = True,
    excluded_local_sessions: set[str] | None = None,
    excluded_spool_files: set[str] | None = None,
) -> Iterator[Path]:
    skip = {_ARTIFACT_DIRECTORY}
    if not include_spool:
        skip.add(PROCESS_SPOOL_DIRECTORY)
    if not include_logs:
        skip.add("logs")
    for path, _size in iter_state_files(directory, skip_directories=frozenset(skip)):
        if excluded_local_sessions and len(path.parts) >= 2 and path.parts[0] == LOCAL_DIRECTORY and path.parts[1] in excluded_local_sessions:
            continue
        if excluded_spool_files and path.parts == (PROCESS_SPOOL_DIRECTORY, path.name) and path.name in excluded_spool_files:
            continue
        if len(path.parts) != 1 or path.name not in _SQLITE_FILES | {STATE_LOCK_FILENAME}:
            yield path


def _reachable(
    directory: Path,
    connection: sqlite3.Connection,
    files: dict[str, list[_CasFile]],
    *,
    excluded_branch: str | None = None,
    excluded_local_sessions: set[str] | None = None,
    excluded_spool_files: set[str] | None = None,
) -> set[str]:
    reachable = persisted_artifact_mentions(connection, files.keys(), excluded_branch=excluded_branch)
    reachable.update(digest for digest, entries in files.items() if any(entry.has_other_links for entry in entries))
    excluded_local = set(excluded_local_sessions or ())
    if excluded_branch is not None:
        excluded_local.update(
            str(row[0]) for row in connection.execute("SELECT session_id FROM sessions WHERE root_session_id = ?", (excluded_branch,)).fetchall()
        )
    include_auxiliary = excluded_branch is None
    for path in _reference_paths(
        directory,
        include_spool=include_auxiliary,
        include_logs=include_auxiliary,
        excluded_local_sessions=excluded_local,
        excluded_spool_files=excluded_spool_files,
    ):
        if len(reachable) == len(files):
            break
        reachable.update(digest for digest in _digests(os.fsencode(path)) if digest in files)
        try:
            reachable.update(digest for digest in _file_digests(directory / path) if digest in files)
        except FileNotFoundError:
            # Auxiliary files such as rotated logs can disappear during a live preview.
            continue
    pending = list(reachable)
    while pending and len(reachable) < len(files):
        for entry in files[pending.pop()]:
            for digest in _file_digests(entry.path):
                if digest in files and digest not in reachable:
                    reachable.add(digest)
                    pending.append(digest)
    return reachable


def retained_state_files(directory: Path, connection: sqlite3.Connection, *, excluded_branch: str) -> Iterator[Path]:
    """Files still reachable in the snapshot after removing the selected branch."""
    files = _cas_files(directory / _ARTIFACT_DIRECTORY)
    reachable = _reachable(directory, connection, files, excluded_branch=excluded_branch)
    excluded_local = {
        str(row[0]) for row in connection.execute("SELECT session_id FROM sessions WHERE root_session_id = ?", (excluded_branch,)).fetchall()
    }
    yield from (
        directory / path for path in _reference_paths(directory, include_spool=False, include_logs=False, excluded_local_sessions=excluded_local)
    )
    for digest in sorted(reachable):
        yield from (entry.path for entry in files[digest])


def _spool_reference_files(
    directory: Path, files: dict[str, list[_CasFile]], reachable: set[str], *, excluded_local_sessions: set[str]
) -> Iterator[Path]:
    yield from (directory / path for path in _reference_paths(directory, include_spool=False, excluded_local_sessions=excluded_local_sessions))
    for digest in reachable:
        yield from (entry.path for entry in files[digest])


def _collect(directory: Path, *, spool_age_days: int | None, apply: bool) -> StateGcPlan:
    files = _cas_files(directory / _ARTIFACT_DIRECTORY)
    spool_root = directory / PROCESS_SPOOL_DIRECTORY
    database = directory / DATABASE_FILENAME
    local_root = directory / LOCAL_DIRECTORY
    if (
        not files
        and (spool_age_days is None or not spool_root.exists())
        and not database.exists()
        and not local_root.exists()
        and not local_root.is_symlink()
        and not local_root.is_junction()
    ):
        return StateGcPlan(applied=apply)
    try:
        database.lstat()
    except FileNotFoundError:
        raise FileNotFoundError(f"database does not exist: {database}") from None
    read_context = closing(open_read_only(database)) if apply else inspect_database(database)
    with read_context as connection:
        connection.execute("BEGIN")
        live_sessions = {str(row[0]) for row in connection.execute("SELECT session_id FROM sessions").fetchall()}
        local_scratch = collect_orphaned_local_dirs(local_root, live_session_ids=live_sessions, apply=apply)
        # Only preview may pretend planned paths are gone. Apply must scan
        # actually surviving paths, including a replacement at a deleted name.
        projected_orphans = set() if apply else {item.session_id for item in local_scratch}
        reachable = _reachable(directory, connection, files, excluded_local_sessions=projected_orphans)
        spool = (
            ()
            if spool_age_days is None
            else collect_expired_spool(
                spool_root,
                connection,
                cutoff_ns=time.time_ns() - spool_age_days * _DAY_NS,
                reference_files=_spool_reference_files(directory, files, reachable, excluded_local_sessions=projected_orphans),
                apply=apply,
            )
        )
        if spool:
            # A planned spool group can be the last reference to a CAS blob.
            # Project those exact paths as absent on preview too. Apply may
            # keep groups skipped by their writer leases.
            projected_spool = (
                set() if apply else {item.process_id + suffix for item in spool for suffix in (*SPOOL_DATA_SUFFIXES, SPOOL_MARKER_SUFFIX)}
            )
            reachable = _reachable(directory, connection, files, excluded_local_sessions=projected_orphans, excluded_spool_files=projected_spool)
    garbage: list[ArtifactGarbage] = []
    for digest in sorted(files.keys() - reachable):
        entries = files[digest]
        if apply:
            for entry in entries:
                entry.path.unlink()
        garbage.append(ArtifactGarbage(digest, len(entries), sum(entry.size for entry in entries)))
    return StateGcPlan(tuple(garbage), applied=apply, process_spool=spool, local_scratch=local_scratch)


def collect_state_garbage(directory: Path, *, spool_age_days: int | None = None, apply: bool = False) -> StateGcPlan:
    """Inspect state-file reachability or perform the same scan under the offline lease."""
    if spool_age_days is not None and (type(spool_age_days) is not int or spool_age_days < 0):
        raise ValueError("spool age days must be a nonnegative integer")
    directory = directory.resolve()
    if not apply:
        return _collect(directory, spool_age_days=spool_age_days, apply=False)
    if not directory.exists():
        return StateGcPlan(applied=True)
    with state_directory_lease(directory, exclusive=True):
        return _collect(directory, spool_age_days=spool_age_days, apply=True)
