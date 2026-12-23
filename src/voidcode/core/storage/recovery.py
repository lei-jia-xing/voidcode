"""Settle abandoned runs under the workspace lease, preserving their durable cursors."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ...sdk.hooks import ObservedFactKind
from ..events import EventType
from ._values import CheckpointKind, EventDraft, SessionRecord, SessionStatus, StoreConflict
from .session_queries import read_session
from .writes import (
    checkpoint_logical_turn_locked,
    event_stop_cause_locked,
    insert_session_event_locked,
    interrupted_terminal_status,
)

if TYPE_CHECKING:
    from .store import SqliteStore


def recover_run_locked(
    connection: sqlite3.Connection,
    session: SessionRecord,
    *,
    revision_id: str,
    fact_observers: Mapping[ObservedFactKind, Sequence[str]],
    now: int,
) -> str:
    """Finish a running orphan exactly once, even if the last event already finished its run."""
    session_id, run_id, sequence = session.session_id, session.run_id, session.last_event_sequence
    if not run_id:
        raise StoreConflict(f"running session {session_id!r} has no durable run identity")
    latest = connection.execute(
        "SELECT event_type FROM session_events WHERE session_id = ? AND sequence = ? AND run_id = ?",
        (session_id, sequence, run_id),
    ).fetchone()
    event_type = latest[0] if latest else None
    kind = CheckpointKind.TERMINAL
    if event_type == EventType.RUN_COMPLETED:
        status, outcome = SessionStatus.COMPLETED, "completed"
    elif event_type == EventType.RUN_FAILED:
        status, outcome = SessionStatus.FAILED, "failed"
    elif event_type == EventType.RUN_INTERRUPTED:
        status = SessionStatus.INTERRUPTED
        outcome = interrupted_terminal_status(event_stop_cause_locked(connection, session_id, sequence))
        if outcome == "failed":
            kind = CheckpointKind.INTERRUPTED
    else:
        status, outcome = SessionStatus.INTERRUPTED, "failed"
        kind = CheckpointKind.INTERRUPTED
        sequence += 1
        insert_session_event_locked(
            connection,
            session_id,
            sequence,
            run_id=run_id,
            revision_id=revision_id,
            draft=EventDraft(
                EventType.RUN_INTERRUPTED,
                "core",
                "core",
                {
                    "reason": "The owning process exited. The run was recovered at its last committed boundary.",
                    "stop_cause": "shutdown",
                    "logical_turn": checkpoint_logical_turn_locked(connection, session_id),
                    "eligible_owners": list(fact_observers.get("run_finished", ())),
                },
            ),
            now=now,
        )
    connection.execute(
        "UPDATE sessions SET status = ?, last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
        (status.value, sequence, now, session_id),
    )
    connection.execute(
        "UPDATE checkpoints SET kind = ?, revision_id = ?, last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
        (kind.value, revision_id, sequence, now, session_id),
    )
    return outcome


def recover_running_sessions(
    store: SqliteStore,
    *,
    workspace: str,
    revision_id: str,
    fact_observers: Mapping[ObservedFactKind, Sequence[str]],
) -> tuple[str, ...]:
    """Settle orphaned running sessions for one workspace and revision under the workspace lease."""
    recovered: list[str] = []
    with store._lock:
        store._check_open()
        with store._atomic():
            now = store._clock.now_ms()
            rows = store._connection.execute(
                "SELECT session_id FROM sessions WHERE workspace = ? AND active_revision_id = ? AND status = 'running' ORDER BY session_id",
                (workspace, revision_id),
            ).fetchall()
            for (session_id,) in rows:
                recover_run_locked(
                    store._connection,
                    read_session(store._connection, session_id),
                    revision_id=revision_id,
                    fact_observers=fact_observers,
                    now=now,
                )
                recovered.append(str(session_id))
    return tuple(recovered)
