"""Read-only inventory of a state directory and artifact mentions in SQLite."""

from __future__ import annotations

import re
import stat
from collections import Counter
from collections.abc import Iterator, Mapping, Set
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..core.artifacts import SHA256_PATTERN
from ..core.storage import DATABASE_FILENAME, inspect_database
from ..core.storage._database import ForeignDatabaseError
from ._references import DOCUMENTS

if TYPE_CHECKING:
    import sqlite3

type _Category = Literal["database", "artifacts", "process_spool", "other"]

_DATABASE_FILES = frozenset({DATABASE_FILENAME, f"{DATABASE_FILENAME}-wal", f"{DATABASE_FILENAME}-shm", f"{DATABASE_FILENAME}-journal"})
_DIGEST_IN_TEXT = re.compile(r"(?=([0-9a-fA-F]{64}))")

# Scan persisted content across all workspaces sharing the database. Historic
# state can carry artifact references after its current projection has changed.
_ARTIFACT_MENTION_TEXT = f"""
    SELECT term.key, term.atom
    FROM ({DOCUMENTS}) AS documents, json_tree(documents.document) AS term
    WHERE ((typeof(term.key) = 'text' AND length(term.key) >= 64)
        OR (term.type = 'text' AND length(term.atom) >= 64))
      AND (:excluded_branch IS NULL OR documents.session_id IS NULL OR documents.session_id NOT IN (
          SELECT session_id FROM sessions WHERE root_session_id = :excluded_branch
      ))
"""


@dataclass(frozen=True, slots=True)
class FileUsage:
    files: int
    bytes: int


@dataclass(frozen=True, slots=True)
class ArtifactMentions:
    mentioned: FileUsage
    unmentioned: FileUsage


@dataclass(frozen=True, slots=True)
class StateUsage:
    total: FileUsage
    database: FileUsage
    sqlite_freelist_bytes: int | None
    artifacts: FileUsage
    process_spool: FileUsage
    other: FileUsage
    artifact_mentions: ArtifactMentions | None


def _raise_walk_error(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


def iter_state_files(directory: Path, *, skip_directories: frozenset[str] = frozenset()) -> Iterator[tuple[Path, int]]:
    for parent, directories, files in directory.walk(on_error=_raise_walk_error):
        directories[:] = [name for name in directories if not (parent / name).is_junction() and (parent != directory or name not in skip_directories)]
        for name in files:
            path = parent / name
            with suppress(FileNotFoundError):
                entry = path.lstat()
                if stat.S_ISREG(entry.st_mode):
                    yield path.relative_to(directory), entry.st_size


def _category(path: Path) -> _Category:
    match path.parts:
        case ("artifacts", _, *_):
            return "artifacts"
        case ("process-spool", _, *_):
            return "process_spool"
        case (name,) if name in _DATABASE_FILES:
            return "database"
        case _:
            return "other"


def persisted_artifact_mentions(connection: sqlite3.Connection, digests: Set[str], *, excluded_branch: str | None = None) -> set[str]:
    mentioned: set[str] = set()
    if digests:
        for key, value in connection.execute(_ARTIFACT_MENTION_TEXT, {"excluded_branch": excluded_branch}):
            for item in (key, value):
                if isinstance(item, str):
                    mentioned.update(digest for match in _DIGEST_IN_TEXT.finditer(item) if (digest := match[1].lower()) in digests)
            if len(mentioned) == len(digests):
                break
    return mentioned


def _inspect_database(database: Path, blobs: Mapping[str, int]) -> tuple[int | None, set[str]]:
    try:
        entry = database.lstat()
    except FileNotFoundError:
        return None, set()
    if not stat.S_ISREG(entry.st_mode):
        raise ForeignDatabaseError(f"state usage requires a regular database file: {database}")
    with inspect_database(database) as connection:
        connection.execute("BEGIN")
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        free_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        return page_size * free_pages, persisted_artifact_mentions(connection, blobs.keys())


def inspect_state_usage(directory: Path, *, include_artifact_mentions: bool = False) -> StateUsage:
    """Measure regular files and optionally compare CAS filenames with persisted text."""
    files: Counter[_Category] = Counter()
    sizes: Counter[_Category] = Counter()
    blobs: dict[str, int] = {}
    for path, size in iter_state_files(directory):
        category = _category(path)
        if category == "database":
            continue
        files[category] += 1
        sizes[category] += size
        if include_artifact_mentions and path.parent == Path("artifacts") and SHA256_PATTERN.fullmatch(path.name):
            blobs[path.name] = size

    freelist_bytes, mentioned = _inspect_database(directory / DATABASE_FILENAME, blobs)
    # A live SQLite reader can recreate sidecars during a concurrent writer close.
    # Sample database files after the inspection so those bytes are not hidden.
    for name in _DATABASE_FILES:
        with suppress(FileNotFoundError):
            entry = (directory / name).lstat()
            if stat.S_ISREG(entry.st_mode):
                files["database"] += 1
                sizes["database"] += entry.st_size
    artifact_mentions = None
    if include_artifact_mentions:
        mentioned_bytes = sum(blobs[digest] for digest in mentioned)
        artifact_mentions = ArtifactMentions(
            mentioned=FileUsage(len(mentioned), mentioned_bytes),
            unmentioned=FileUsage(len(blobs) - len(mentioned), sum(blobs.values()) - mentioned_bytes),
        )
    return StateUsage(
        total=FileUsage(files.total(), sizes.total()),
        database=FileUsage(files["database"], sizes["database"]),
        sqlite_freelist_bytes=freelist_bytes,
        artifacts=FileUsage(files["artifacts"], sizes["artifacts"]),
        process_spool=FileUsage(files["process_spool"], sizes["process_spool"]),
        other=FileUsage(files["other"], sizes["other"]),
        artifact_mentions=artifact_mentions,
    )
