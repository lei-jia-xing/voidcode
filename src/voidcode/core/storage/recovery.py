"""Settle abandoned runs under the workspace lease, preserving their durable cursors."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence

from ...sdk.hooks import ObservedFactKind
from ..events import EventType
from ._database import _ConnectionStore
from ._values import CheckpointKind, EventDraft, SessionRecord, SessionStatus, StoreConflict
from .session_queries import read_session
from .writes import (
    checkpoint_logical_turn_locked,
    event_stop_cause_locked,
    insert_session_event_locked,
    interrupted_terminal_status,
)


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


class _RecoveryMixin(_ConnectionStore):
    def recover_claimed_wakeup_runs(
        self,
        workspace: str,
        *,
        revision_id: str,
        fact_observers: Mapping[ObservedFactKind, Sequence[str]],
    ) -> tuple[tuple[str, str], ...]:
        """Settle abandoned wakeups. A parked run keeps its claim for resume."""
        recovered: list[tuple[str, str]] = []
        with self._lock:
            self._check_open()
            with self._atomic():
                now = self._clock.now_ms()
                rows = self._connection.execute(
                    "SELECT DISTINCT session_id FROM wakeups WHERE workspace = ? AND status = 'claimed' ORDER BY session_id",
                    (workspace,),
                ).fetchall()
                for (session_id,) in rows:
                    session = read_session(self._connection, session_id)
                    if session.workspace != workspace or session.active_revision_id != revision_id:
                        raise StoreConflict(f"claimed wakeup run of session {session_id!r} belongs to another workspace or revision")
                    if session.status is SessionStatus.WAITING:
                        continue
                    if session.status is SessionStatus.RUNNING:
                        outcome = recover_run_locked(self._connection, session, revision_id=revision_id, fact_observers=fact_observers, now=now)
                    elif session.status is SessionStatus.INTERRUPTED:
                        stopped = self._connection.execute(
                            """
                            SELECT sequence FROM session_events
                            WHERE session_id = ? AND event_type = ? AND run_id = ?
                            ORDER BY sequence DESC LIMIT 1
                            """,
                            (session_id, EventType.RUN_INTERRUPTED, session.run_id),
                        ).fetchone()
                        outcome = (
                            "cancelled"
                            if stopped is None
                            else interrupted_terminal_status(event_stop_cause_locked(self._connection, session_id, stopped[0]))
                        )
                    else:
                        outcome = "completed" if session.status is SessionStatus.COMPLETED else "failed"
                    self._connection.execute(
                        "UPDATE wakeups SET status = ?, updated_at = ? WHERE session_id = ? AND status = 'claimed'",
                        (outcome, now, session_id),
                    )
                    recovered.append((session_id, outcome))
        return tuple(recovered)
