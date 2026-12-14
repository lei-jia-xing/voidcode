"""SQLite storage facade for the VoidCode core.

Composes the session/lineage, event-stream, commit, owner-state, activation, adoption,
continuation, follow-up, wakeup, and background-action domains over one connection.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from ..clock import SYSTEM_CLOCK, Clock
from ..state_lock import state_directory_lease
from . import _database
from ._continuation_claims import _ContinuationClaimsMixin
from ._database import (
    APPLICATION_ID,
    DATABASE_FILENAME,
    SCHEMA_VERSION,
    ForeignDatabaseError,
    StorageError,
    inspect_existing_workspace,
    open_read_only,
)
from ._values import (
    BACKGROUND_ACTION_SOURCE,
    MAX_CHILD_LABEL_BYTES,
    MAX_COMMITTED_EVENT_BYTES,
    MAX_CONTINUATION_PAYLOAD_BYTES,
    MAX_WAKEUP_PAYLOAD_BYTES,
    ActionConfirmationRecord,
    AskAnswerConflict,
    Checkpoint,
    CheckpointBinding,
    CheckpointKind,
    CheckpointSequenceField,
    ConfirmationStatus,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    FencedSubtree,
    ForkChildSpec,
    ForkPreparedStateSpec,
    InvalidRevision,
    ObserverReceiptRecord,
    PendingFollowupRecord,
    PluginStateRow,
    ProviderUsageEventRow,
    RootBudgetExhausted,
    RootBudgetGrant,
    SequenceConflict,
    SessionArchived,
    SessionChildBinding,
    SessionOverlayRecord,
    SessionRecord,
    SessionStateSnapshotRow,
    SessionStatus,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedConfirmation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StaleRevision,
    StoreConflict,
    StoredEvent,
    StoredValueError,
    UnknownConfirmation,
    UnknownContinuation,
    UnknownSession,
    UnknownWorkspace,
    WaitingAskPark,
    WakeupRecord,
    WakeupSkip,
    WindowProjectionRecord,
    canonical_json,
)
from .background_actions import _BackgroundActionsMixin
from .commits import _CommitsMixin
from .continuations import _ContinuationsMixin
from .event_stream import _EventStreamMixin
from .followups import _FollowupsMixin
from .pruning import PruneReceipt, prune_branch
from .recovery import _RecoveryMixin
from .revisions import Adoption, Reload, _RevisionsMixin
from .session_queries import _SessionQueriesMixin
from .sessions import _SessionsMixin
from .state import _StateMixin
from .wakeups import _WakeupsMixin
from .writes import StateVersionConflict

__all__ = [
    "Adoption",
    "Reload",
    "APPLICATION_ID",
    "ActionConfirmationRecord",
    "AskAnswerConflict",
    "BACKGROUND_ACTION_SOURCE",
    "Checkpoint",
    "CheckpointBinding",
    "CheckpointKind",
    "CheckpointSequenceField",
    "ConfirmationStatus",
    "ContinuationRecord",
    "ContinuationStatus",
    "DATABASE_FILENAME",
    "DatabaseCompaction",
    "EventDraft",
    "FencedSubtree",
    "ForeignDatabaseError",
    "ForkChildSpec",
    "ForkPreparedStateSpec",
    "InvalidRevision",
    "MAX_CHILD_LABEL_BYTES",
    "MAX_COMMITTED_EVENT_BYTES",
    "MAX_CONTINUATION_PAYLOAD_BYTES",
    "MAX_WAKEUP_PAYLOAD_BYTES",
    "ObserverReceiptRecord",
    "PendingFollowupRecord",
    "PluginStateRow",
    "ProviderUsageEventRow",
    "RootBudgetExhausted",
    "RootBudgetGrant",
    "SCHEMA_VERSION",
    "SequenceConflict",
    "SessionArchived",
    "SessionChildBinding",
    "SessionOverlayRecord",
    "SessionRecord",
    "SessionStateSnapshotRow",
    "SessionStatus",
    "StagedBudgetUpdate",
    "StagedCancellation",
    "StagedConfirmation",
    "StagedContinuationDraft",
    "StagedStateUpdate",
    "StagedWakeup",
    "StagedWakeupCancel",
    "StaleRevision",
    "StateVersionConflict",
    "StorageError",
    "StoreConflict",
    "StoredEvent",
    "StoredValueError",
    "UnknownConfirmation",
    "UnknownContinuation",
    "UnknownSession",
    "UnknownWorkspace",
    "WaitingAskPark",
    "WakeupRecord",
    "WakeupSkip",
    "WindowProjectionRecord",
    "canonical_json",
    "compact_state_database",
    "prune_state_branch",
    "inspect_existing_workspace",
    "open_read_only",
]


class SqliteStore(
    _SessionsMixin,
    _SessionQueriesMixin,
    _EventStreamMixin,
    _CommitsMixin,
    _StateMixin,
    _RevisionsMixin,
    _RecoveryMixin,
    _ContinuationClaimsMixin,
    _ContinuationsMixin,
    _FollowupsMixin,
    _WakeupsMixin,
    _BackgroundActionsMixin,
):
    """Concrete SQLite store for core sessions, revisions, events, and checkpoints."""

    _path: Path

    def __init__(self, path: Path | str, *, create: bool = True, clock: Clock | None = None) -> None:
        self._clock = clock if clock is not None else SYSTEM_CLOCK
        self._lock = threading.RLock()
        #: Optional in-process cancellation fence consulted inside store
        #: transactions (set by DelegationManager). The guard takes a
        #: caller-captured ancestor chain plus an optional child id, reads only
        #: in-memory fence state under its own lock, and never calls back into
        #: the store, so lock order stays lifecycle -> store and never inverts.
        self._cancel_fence_guard: Callable[[frozenset[str], str | None], str | None] | None = None
        self._closed = False
        if isinstance(path, str):
            path = Path(path)
        self._path = path

        is_memory = str(path) == ":memory:"
        is_new = False
        resolved_path: Path | None = None

        if not is_memory:
            if path.is_symlink():
                raise ForeignDatabaseError(f"database path must not be a symlink: {path}")
            resolved_path = path.resolve()
            if not create:
                _database._check_regular_nonempty(resolved_path)
            else:
                resolved_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    descriptor = os.open(resolved_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    _database._check_regular_nonempty(resolved_path)
                else:
                    os.close(descriptor)
                    is_new = True
        else:
            if not create:
                raise ValueError("an in-memory store requires creation")
            is_new = True

        uri = resolved_path is not None and not create
        database = f"{resolved_path.as_uri()}?mode=rw" if resolved_path is not None and uri else str(resolved_path or ":memory:")
        self._connection = sqlite3.connect(
            database,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
            uri=uri,
        )
        try:
            if not is_new:
                assert resolved_path is not None
                app_id, user_version = _database._read_file_identity(self._connection, resolved_path)
                _database._check_identity(app_id, user_version, resolved_path)
            self._connection.execute("PRAGMA busy_timeout = 5000")
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA synchronous = NORMAL")
            self._connection.execute("PRAGMA foreign_keys = ON")
            if is_new:
                self._connection.executescript(_database._load_schema_sql())
                self._connection.execute("PRAGMA foreign_keys = ON")
                self._connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                self._connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except Exception:
            self._connection.close()
            self._closed = True
            if is_new and resolved_path is not None:
                resolved_path.unlink(missing_ok=True)
            raise

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise StorageError("store is closed")

    def _compact(self) -> DatabaseCompaction:
        """Repack the database while the caller holds the maintenance lease."""
        with self._lock:
            self._check_open()
            page_size = self._connection.execute("PRAGMA page_size").fetchone()[0]
            before = page_size * self._connection.execute("PRAGMA page_count").fetchone()[0]
            self._connection.execute("VACUUM")
            after = page_size * self._connection.execute("PRAGMA page_count").fetchone()[0]
            self._connection.execute("PRAGMA busy_timeout = 0")
            busy, _, _ = self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return DatabaseCompaction(before, after, busy == 0)


@dataclass(frozen=True, slots=True)
class DatabaseCompaction:
    sqlite_bytes_before: int
    sqlite_bytes_after: int
    wal_checkpointed: bool


def compact_state_database(directory: Path) -> DatabaseCompaction:
    """Reclaim SQLite pages while the state directory is offline."""
    directory = directory.resolve()
    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(directory, exclusive=True), SqliteStore(database, create=False) as store:
        return store._compact()


def prune_state_branch(directory: Path, *, workspace: str, session_id: str) -> PruneReceipt:
    """Remove a single archived branch while the state directory is offline."""
    directory = directory.resolve()
    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(directory, exclusive=True), SqliteStore(database, create=False) as store:
        return prune_branch(store._connection, directory=directory, workspace=workspace, session_id=session_id)
