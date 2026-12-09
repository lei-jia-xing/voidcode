"""Read-only inventory of a state directory and artifact mentions in SQLite."""

from __future__ import annotations

import re
import stat
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .artifacts import SHA256_PATTERN
from .storage import DATABASE_FILENAME, open_read_only
from .storage._database import ForeignDatabaseError

if TYPE_CHECKING:
    import sqlite3

type _Category = Literal["database", "artifacts", "process_spool", "other"]

_DATABASE_FILES = frozenset({DATABASE_FILENAME, f"{DATABASE_FILENAME}-wal", f"{DATABASE_FILENAME}-shm", f"{DATABASE_FILENAME}-journal"})
_DIGEST_IN_TEXT = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{64}(?![0-9a-fA-F])")

# Scan persisted content across all workspaces sharing the database. Historic
# state can carry artifact references after its current projection has changed.
_ARTIFACT_MENTION_TEXT = """
    SELECT term.key, term.atom
    FROM (
        SELECT payload_json AS document FROM revisions
        UNION ALL SELECT payload_json FROM session_events
        UNION ALL SELECT payload_json FROM checkpoints
        UNION ALL SELECT payload_json FROM plugin_state
        UNION ALL SELECT payload_json FROM session_state_history
        UNION ALL SELECT arguments_json FROM action_confirmations
        UNION ALL SELECT ui_data_json FROM action_confirmations
        UNION ALL SELECT payload_json FROM continuations
        UNION ALL SELECT payload_json FROM background_actions
        UNION ALL SELECT authority_json FROM background_actions
        UNION ALL SELECT claim_json FROM background_actions
        UNION ALL SELECT json_quote(error) FROM background_actions
        UNION ALL SELECT payload_json FROM wakeups
        UNION ALL SELECT json_quote(replacement) FROM window_projections
    ) AS documents, json_tree(documents.document) AS term
    WHERE (typeof(term.key) = 'text' AND length(term.key) >= 64)
       OR (term.type = 'text' AND length(term.atom) >= 64)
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


def _regular_files(directory: Path) -> Iterator[tuple[Path, int]]:
    for parent, directories, files in directory.walk(on_error=_raise_walk_error):
        directories[:] = [name for name in directories if not (parent / name).is_junction()]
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


def _mentioned_digests(connection: sqlite3.Connection, blobs: Mapping[str, int]) -> set[str]:
    mentioned: set[str] = set()
    if blobs:
        for key, value in connection.execute(_ARTIFACT_MENTION_TEXT):
            for item in (key, value):
                if isinstance(item, str):
                    mentioned.update(match[0] for match in _DIGEST_IN_TEXT.finditer(item) if match[0] in blobs)
            if len(mentioned) == len(blobs):
                break
    return mentioned


def _inspect_database(database: Path, blobs: Mapping[str, int]) -> tuple[int | None, set[str]]:
    try:
        entry = database.lstat()
    except FileNotFoundError:
        return None, set()
    if not stat.S_ISREG(entry.st_mode):
        raise ForeignDatabaseError(f"state usage requires a regular database file: {database}")
    with closing(open_read_only(database)) as connection:
        connection.execute("BEGIN")
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        free_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        return page_size * free_pages, _mentioned_digests(connection, blobs)


def inspect_state_usage(directory: Path, *, include_artifact_mentions: bool = False) -> StateUsage:
    """Measure regular files and optionally compare CAS filenames with persisted text."""
    files: Counter[_Category] = Counter()
    sizes: Counter[_Category] = Counter()
    blobs: dict[str, int] = {}
    for path, size in _regular_files(directory):
        category = _category(path)
        files[category] += 1
        sizes[category] += size
        if include_artifact_mentions and path.parent == Path("artifacts") and SHA256_PATTERN.fullmatch(path.name):
            blobs[path.name] = size

    freelist_bytes, mentioned = _inspect_database(directory / DATABASE_FILENAME, blobs)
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
