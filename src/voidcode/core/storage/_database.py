"""SQLite database-file identity, schema loading, and the shared connection base.

The store owns exactly one connection and one re-entrant lock. This module holds the
file-level checks that refuse foreign/empty/legacy files, the read-only inspection
helpers used outside a live store, and the `_ConnectionStore` base whose attributes the
domain mixins share so the package has one locking discipline instead of one per domain.
"""

from __future__ import annotations

import json
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ...sdk.json_values import json_wire_object

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..clock import Clock
    from ._values import (
        BackgroundAction,
        CheckpointBinding,
        CheckpointKind,
        ContinuationStatus,
        EventDraft,
        ObserverReceiptRecord,
        RootBudgetGrant,
        SessionRecord,
        SessionStatus,
        StagedBudgetUpdate,
        StagedCancellation,
        StagedConfirmation,
        StagedContinuationDraft,
        StagedStateUpdate,
        StoredEvent,
    )


# SQLite file-header identity. Foreign and legacy databases are refused before writes.
APPLICATION_ID = 0x564F4944  # b'VOID'
SCHEMA_VERSION = 14
DATABASE_FILENAME = "voidcode.db"


class StorageError(RuntimeError):
    """Base error for core storage failures."""


class ForeignDatabaseError(StorageError):
    """An existing database is foreign, empty, legacy, or corrupt."""


def _load_schema_sql() -> str:
    return files("voidcode.core.storage").joinpath("schema.sql").read_text(encoding="utf-8")


def _check_regular_nonempty(path: Path) -> None:
    """Refuse paths that are not a usable pre-existing database file."""
    try:
        entry = path.lstat()
    except FileNotFoundError as exc:
        raise ForeignDatabaseError(f"database does not exist: {path}") from exc
    if not stat.S_ISREG(entry.st_mode):
        raise ForeignDatabaseError(f"database path exists but is not a regular file: {path}")
    if entry.st_nlink != 1:
        raise ForeignDatabaseError(f"database file has multiple hard links: {path}")
    if entry.st_size == 0:
        raise ForeignDatabaseError(f"refusing pre-existing empty database file: {path}")


def _read_file_identity(connection: sqlite3.Connection, path: Path) -> tuple[int, int]:
    """Read the file-header identity of an open database without writing anything."""
    try:
        app_id = connection.execute("PRAGMA application_id").fetchone()
        user_version = connection.execute("PRAGMA user_version").fetchone()
    except sqlite3.Error as exc:
        raise ForeignDatabaseError(f"unsupported database file: {path}") from exc
    return (int(app_id[0]), int(user_version[0]))


def _check_identity(app_id: int, user_version: int, path: Path) -> None:
    """Refuse any database whose file-header identity is not this build's own."""
    if app_id != APPLICATION_ID or user_version != SCHEMA_VERSION:
        raise ForeignDatabaseError(
            f"database is not a valid voidcode database: unsupported identity in {path}: "
            f"expected ({APPLICATION_ID:#x}, {SCHEMA_VERSION}), got ({app_id:#x}, {user_version})"
        )


def open_read_only(database: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Open one core database for inspection, with writes refused by the connection itself.

    Uses a ``mode=ro`` URI plus ``PRAGMA query_only``, after the PRAGMA identity
    check a writer runs. Only use immutable mode for a stable, checkpointed
    database. It avoids creating sidecars and cannot see uncheckpointed writes.
    """
    _check_regular_nonempty(database)
    try:
        uri = f"{database.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri + ("&immutable=1" if immutable else ""), uri=True)
    except sqlite3.Error as exc:
        raise ForeignDatabaseError(f"unsupported database file: {database}") from exc
    try:
        app_id, user_version = _read_file_identity(connection, database)
        _check_identity(app_id, user_version, database)
    except Exception:
        connection.close()
        raise
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


class DatabaseChangedError(StorageError):
    """A writer appeared during a checkpointed, immutable inspection."""


@contextmanager
def inspect_database(database: Path) -> Generator[sqlite3.Connection]:
    """Read a settled DB without creating sidecars; use SQLite's normal WAL reads otherwise.

    SQLite may recreate WAL/SHM if the last writer closes after the live check.
    Never remove those files: another writer may have opened them in the meantime.
    """
    wal = database.with_name(f"{database.name}-wal")
    shm = database.with_name(f"{database.name}-shm")
    journal = database.with_name(f"{database.name}-journal")

    def nonempty(path: Path) -> bool:
        try:
            return path.stat().st_size > 0
        except FileNotFoundError:
            return False

    before = database.stat()
    live = wal.exists() and shm.exists()
    if not live and nonempty(wal):
        raise StorageError(f"Uncheckpointed WAL without its shared-memory index at {wal}; open the workspace to recover it.")
    if nonempty(journal):
        raise StorageError(f"Rollback journal present at {journal}; open the workspace to recover it.")
    with closing(open_read_only(database, immutable=not live)) as connection:
        yield connection
    if not live:
        after = database.stat()
        if (
            (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size)
            or nonempty(wal)
            or nonempty(journal)
        ):
            raise DatabaseChangedError(f"Database changed during inspection at {database}; retry the inspection.")


class SessionWorkspaceMismatch(ValueError):
    """An exact session ID is already owned by another workspace."""


@dataclass(frozen=True, slots=True)
class InitialSession:
    """Explicit exact-session intent for the workspace's startup admission."""

    session_id: str
    kind: Literal["existing", "new"]

    def __post_init__(self) -> None:
        from ...sdk._session_row import validated_session_id

        validated_session_id(self.session_id)


def check_initial_session(connection: sqlite3.Connection | None, workspace: str, initial: InitialSession) -> None:
    """Check the same exact-session intent before startup and inside adoption."""
    from ._values import SessionAlreadyExists, SessionArchived, UnknownSession

    sid = initial.session_id
    row = (
        None
        if connection is None
        else connection.execute("SELECT workspace, archived_at, root_session_id FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    )
    if initial.kind == "new":
        if row is not None:
            raise SessionAlreadyExists(f"session {sid!r} already exists")
        if connection is not None and connection.execute("SELECT 1 FROM pruned_sessions WHERE session_id = ?", (sid,)).fetchone():
            raise SessionAlreadyExists(f"session identifier {sid!r} was pruned")
        return
    if row is None:
        raise UnknownSession(f"unknown session: {sid!r}", sid)
    if row[0] != workspace:
        raise SessionWorkspaceMismatch("session belongs to another workspace")
    if row[1] is not None:
        raise SessionArchived(str(row[2]))


def inspect_existing_workspace(
    database: Path, workspace: str, *, initial_session: InitialSession | None = None
) -> tuple[str | None, Mapping[str, object] | None, int | None]:
    """Read one workspace's adopted revision without creating or changing anything.

    Returns ``(None, None, None)`` when there is no database, ``(None, None, schema)``
    when the workspace has no adopted revision, ``(revision_id, payload, schema)`` when
    it has one, and raises for a file that is not a core database. Never writes, never sets
    write pragmas. This build opens exactly its own schema; foreign files are refused.
    Any explicit initial-session intent is checked again by the adoption transaction.
    """
    if not database.exists():
        if initial_session is not None:
            check_initial_session(None, workspace, initial_session)
        return (None, None, None)
    with closing(open_read_only(database)) as probe:
        if initial_session is not None:
            check_initial_session(probe, workspace, initial_session)
        return read_workspace_revision(probe, workspace)


def read_workspace_revision(probe: sqlite3.Connection, workspace: str) -> tuple[str | None, Mapping[str, object] | None, int]:
    identity = probe.execute("PRAGMA user_version").fetchone()
    schema = int(identity[0])
    cursor = probe.execute("SELECT active_revision_id FROM workspace_state WHERE workspace = ?", (workspace,))
    row = cursor.fetchone()
    if row is None:
        return (None, None, schema)
    revision_id = str(row["active_revision_id"])
    payload_row = probe.execute("SELECT payload_json FROM revisions WHERE revision_id = ?", (revision_id,)).fetchone()
    if payload_row is None:
        raise ForeignDatabaseError(f"database points at missing revision {revision_id}")
    payload = json.loads(str(payload_row["payload_json"]))
    if not isinstance(payload, dict):
        raise ForeignDatabaseError("database stores a malformed revision payload")
    return (revision_id, json_wire_object(payload), schema)


@contextmanager
def atomic_transaction(connection: sqlite3.Connection, *, immediate: bool = True) -> Generator[None]:
    """Run the block in one transaction: commit on clean exit, roll back on failure.

    A failed BEGIN propagates without a rollback attempt (no transaction started
    to roll back); a failed COMMIT likewise rolls back only if still in one.
    This is the single BEGIN/COMMIT/ROLLBACK discipline for every storage
    write/read snapshot — callers never hand-roll it.
    """
    connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    try:
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


class _ConnectionStore:
    """Connection state and lifecycle shared by every domain mixin.

    One `SqliteStore` owns exactly one connection and one re-entrant lock; the mixins
    only ever touch them through these attributes, so the storage package has one
    locking discipline instead of one per domain.
    """

    _lock: threading.RLock
    _connection: sqlite3.Connection
    _clock: Clock
    _closed: bool
    _is_memory: bool
    _event_cache: OrderedDict[str, list[StoredEvent]]
    _event_cache_events: int
    _event_cache_data_version: int | None
    #: Optional in-process cancellation fence (set by DelegationManager).
    _cancel_fence_guard: Callable[[frozenset[str], str | None], str | None] | None

    if TYPE_CHECKING:
        # Static composition contract for the few calls one domain makes into a peer
        # mixin. `SqliteStore` supplies both at runtime; declaring them here keeps the
        # split modules independently type-checkable without runtime stubs or casts.
        def session(self, session_id: str) -> SessionRecord: ...

        def commit_staged(
            self,
            session_id: str,
            *,
            expected_sequence: int | None = None,
            expected_run_id: str | None = None,
            run_id: str,
            revision_id: str,
            events: tuple[EventDraft, ...] | Sequence[EventDraft],
            status: SessionStatus,
            checkpoint_kind: CheckpointKind | None = None,
            checkpoint_payload: Mapping[str, object] | None = None,
            background_action: BackgroundAction | None = None,
            staged_state: Sequence[StagedStateUpdate] = (),
            staged_continuations: Sequence[StagedContinuationDraft] = (),
            staged_cancellations: Sequence[StagedCancellation] = (),
            staged_budgets: Sequence[StagedBudgetUpdate] = (),
            staged_confirmations: Sequence[StagedConfirmation] = (),
            observer_receipts: Sequence[ObserverReceiptRecord] = (),
            completed_continuation_id: str | None = None,
            completed_continuation_status: ContinuationStatus = ContinuationStatus.COMPLETED,
            checkpoint_bindings: Sequence[CheckpointBinding] = (),
            root_budget_grant: RootBudgetGrant | None = None,
            root_reservation: tuple[str, int | None] | None = None,
            start_turn: bool = False,
            ask_answer_guard: str | None = None,
        ) -> SessionRecord: ...

    def _check_open(self) -> None:
        if self._closed:
            raise StorageError("store is closed")

    def _atomic(self, *, immediate: bool = True) -> AbstractContextManager[None]:
        """This store's one transaction scope; see :func:`atomic_transaction`."""
        return atomic_transaction(self._connection, immediate=immediate)
