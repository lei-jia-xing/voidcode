"""SQLite storage facade for the VoidCode core.

Composes the session/lineage, event-stream, commit, owner-state, activation, adoption,
continuation, follow-up, and background-action domains over one connection.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Self

from ..clock import SYSTEM_CLOCK, Clock
from . import _database
from ._continuation_claims import _ContinuationClaimsMixin
from ._database import (
    APPLICATION_ID,
    DATABASE_FILENAME,
    SCHEMA_VERSION,
    ForeignDatabaseError,
    SessionWorkspaceMismatch,
    StorageError,
    inspect_existing_workspace,
    open_read_only,
)
from ._values import (
    MAX_CHILD_LABEL_BYTES,
    MAX_COMMITTED_EVENT_BYTES,
    MAX_CONTINUATION_PAYLOAD_BYTES,
    ActionConfirmationRecord,
    AskAnswerConflict,
    BackgroundAction,
    BackgroundActionRecord,
    Checkpoint,
    CheckpointBinding,
    CheckpointKind,
    CheckpointSequenceField,
    ConfirmationStatus,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    FencedSubtree,
    ForkPreparedStateSpec,
    InvalidRevision,
    ObserverReceiptRecord,
    PendingFollowupRecord,
    PluginStateRow,
    ProviderUsageEventRow,
    RootBudgetExhausted,
    RootBudgetGrant,
    SequenceConflict,
    SessionAlreadyExists,
    SessionArchived,
    SessionOverlayRecord,
    SessionRecord,
    SessionStateSnapshotRow,
    SessionStatus,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedConfirmation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StaleRevision,
    StoreConflict,
    StoredEvent,
    StoredValueError,
    UnknownConfirmation,
    UnknownContinuation,
    UnknownSession,
    UnknownWorkspace,
    WaitingAskPark,
    WindowProjectionRecord,
)
from .background_actions import _BackgroundActionsMixin
from .commits import _CommitsMixin
from .continuations import _ContinuationsMixin
from .event_stream import _EventStreamMixin
from .followups import _FollowupsMixin
from .revisions import Adoption, Reload, _RevisionsMixin
from .session_queries import _SessionQueriesMixin
from .sessions import _SessionsMixin
from .state import _StateMixin
from .writes import StateVersionConflict

__all__ = [
    "Adoption",
    "Reload",
    "APPLICATION_ID",
    "ActionConfirmationRecord",
    "AskAnswerConflict",
    "BackgroundAction",
    "BackgroundActionRecord",
    "Checkpoint",
    "CheckpointBinding",
    "CheckpointKind",
    "CheckpointSequenceField",
    "ConfirmationStatus",
    "ContinuationRecord",
    "ContinuationStatus",
    "DATABASE_FILENAME",
    "EventDraft",
    "FencedSubtree",
    "ForeignDatabaseError",
    "ForkPreparedStateSpec",
    "InvalidRevision",
    "MAX_CHILD_LABEL_BYTES",
    "MAX_COMMITTED_EVENT_BYTES",
    "MAX_CONTINUATION_PAYLOAD_BYTES",
    "ObserverReceiptRecord",
    "PendingFollowupRecord",
    "PluginStateRow",
    "ProviderUsageEventRow",
    "RootBudgetExhausted",
    "RootBudgetGrant",
    "SCHEMA_VERSION",
    "SequenceConflict",
    "SessionAlreadyExists",
    "SessionArchived",
    "SessionOverlayRecord",
    "SessionRecord",
    "SessionStateSnapshotRow",
    "SessionStatus",
    "SessionWorkspaceMismatch",
    "StagedBudgetUpdate",
    "StagedCancellation",
    "StagedConfirmation",
    "StagedContinuationDraft",
    "StagedStateUpdate",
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
    "WindowProjectionRecord",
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
    _ContinuationClaimsMixin,
    _ContinuationsMixin,
    _FollowupsMixin,
    _BackgroundActionsMixin,
):
    """Concrete SQLite store for core sessions, revisions, events, and checkpoints."""

    _path: Path

    def admit_workspace_session(self, workspace: str, revision_id: str, session_id: str) -> None:
        """Adopt the workspace and claim an explicit initial session in one transaction.

        Different workspaces can share a state directory. Their workspace leases
        do not serialize each other's session IDs, so this exact ownership check
        and reservation must be part of the same write transaction as adoption.
        """
        with self._lock:
            self._check_open()
            with self._atomic():
                exists = _database.existing_session_for_workspace(self._connection, workspace, session_id)
                self.record_workspace_revision(workspace, revision_id)
                if not exists:
                    self.create_session(session_id, workspace, revision_id)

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
        self._is_memory = is_memory
        self._event_cache = OrderedDict()
        self._event_cache_events = 0
        self._event_cache_data_version = None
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
                self._event_cache.clear()
                self._event_cache_events = 0
                self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise StorageError("store is closed")

    def compact_pages(self) -> tuple[int, int, bool]:
        """Repack the database while the caller holds an exclusive maintenance lease."""
        with self._lock:
            self._check_open()
            page_size = self._connection.execute("PRAGMA page_size").fetchone()[0]
            before = page_size * self._connection.execute("PRAGMA page_count").fetchone()[0]
            self._connection.execute("VACUUM")
            self._event_cache.clear()
            self._event_cache_events = 0
            after = page_size * self._connection.execute("PRAGMA page_count").fetchone()[0]
            self._connection.execute("PRAGMA busy_timeout = 0")
            busy, _, _ = self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return int(before), int(after), busy == 0
