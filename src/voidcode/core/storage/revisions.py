"""Atomic workspace revision changes for live reload and offline adoption."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ...sdk.hooks import ObservedFactKind
from ..events import EventType
from ._database import _ConnectionStore
from ._values import (
    Checkpoint,
    EventDraft,
    SequenceConflict,
    SessionRecord,
    SessionStatus,
    StagedStateUpdate,
    StoreConflict,
    canonical_json,
)
from .event_stream import read_checkpoint
from .recovery import recover_run_locked
from .session_queries import read_session
from .writes import apply_state_updates_locked, insert_session_event_locked, write_checkpoint_locked


@dataclass(frozen=True, slots=True)
class Reload:
    session: SessionRecord
    request_id: str
    source: str
    checkpoint: Checkpoint | None
    state_updates: tuple[StagedStateUpdate, ...]


@dataclass(frozen=True, slots=True)
class Adoption:
    session: SessionRecord | None
    fact_observers: Mapping[ObservedFactKind, Sequence[str]]


class _RevisionsMixin(_ConnectionStore):
    def commit_revision(
        self,
        change: Reload | Adoption,
        *,
        workspace: str,
        expected_revision_id: str,
        target_revision_id: str,
        target_payload: Mapping[str, object],
        deactivated_owners: tuple[str, ...],
    ) -> None:
        """Recheck the workspace, session and blockers before publishing a generation."""
        if target_revision_id == expected_revision_id:
            raise StoreConflict("the workspace already runs the target capability revision")
        target_text = canonical_json(target_payload)
        with self._lock:
            self._check_open()
            with self._atomic():
                now = self._clock.now_ms()
                self._check_session_locked(workspace, change.session, expected_revision_id)
                self._connection.execute(
                    "INSERT INTO revisions (revision_id, created_at, payload_json) VALUES (?, ?, ?)",
                    (target_revision_id, now, target_text),
                )
                pointer = self._connection.execute(
                    "UPDATE workspace_state SET active_revision_id = ?, updated_at = ? WHERE workspace = ? AND active_revision_id = ?",
                    (target_revision_id, now, workspace, expected_revision_id),
                )
                if not pointer.rowcount:
                    raise StoreConflict("workspace revision changed during activation")

                if isinstance(change, Reload):
                    blockers = self._activation_blockers_locked(workspace, change.session.session_id)
                    if blockers:
                        raise StoreConflict(f"activation blocked: {'; '.join(blockers)}")
                    apply_state_updates_locked(self._connection, change.state_updates, default_revision_id=target_revision_id, now=now)
                else:
                    self._adopt_locked(workspace, target_revision_id, change, now)
                self._publish_locked(workspace, target_revision_id, deactivated_owners, now)

                session = change.session
                if session is None or (isinstance(change, Adoption) and session.status is SessionStatus.RUNNING):
                    # An orphan's interruption is its only new fact.
                    return
                request_id = change.request_id if isinstance(change, Reload) else None
                run_id = session.run_id or request_id or target_revision_id
                sequence = session.last_event_sequence + 1
                insert_session_event_locked(
                    self._connection,
                    session.session_id,
                    sequence,
                    run_id=run_id,
                    revision_id=target_revision_id,
                    draft=EventDraft(
                        EventType.ACTIVATION_COMMITTED,
                        "core",
                        "core",
                        {
                            "request_id": request_id,
                            "source": change.source if isinstance(change, Reload) else "adoption",
                            "from_revision_id": expected_revision_id,
                            "to_revision_id": target_revision_id,
                            "deactivated_owners": list(deactivated_owners),
                        },
                    ),
                    now=now,
                )
                self._connection.execute(
                    "UPDATE sessions SET run_id = ?, last_event_sequence = ? WHERE session_id = ?",
                    (run_id, sequence, session.session_id),
                )
                checkpoint = change.checkpoint if isinstance(change, Reload) else read_checkpoint(self._connection, session.session_id)
                if checkpoint is not None:
                    write_checkpoint_locked(
                        self._connection,
                        session.session_id,
                        kind=checkpoint.kind,
                        revision_id=target_revision_id,
                        run_id=run_id,
                        sequence=sequence,
                        payload=checkpoint.payload,
                        now=now,
                    )

    def _check_session_locked(self, workspace: str, expected: SessionRecord | None, revision_id: str) -> None:
        if expected is None:
            if self._connection.execute("SELECT 1 FROM sessions WHERE workspace = ? LIMIT 1", (workspace,)).fetchone():
                raise StoreConflict("adoption without an acting session requires a workspace with no sessions")
            return
        session = read_session(self._connection, expected.session_id)
        session.require_unarchived()
        if session.workspace != workspace:
            raise StoreConflict(f"session {session.session_id!r} belongs to workspace {session.workspace!r}")
        if session.last_event_sequence != expected.last_event_sequence:
            raise SequenceConflict(
                f"sequence mismatch for session {session.session_id!r}: expected {expected.last_event_sequence}, got {session.last_event_sequence}"
            )
        if session.run_id != expected.run_id or session.status != expected.status:
            raise StoreConflict(f"run changed for session {session.session_id!r}")
        if session.active_revision_id != revision_id:
            raise StoreConflict(f"active revision mismatch for session {session.session_id!r}")

    def _adopt_locked(self, workspace: str, revision_id: str, change: Adoption, now: int) -> None:
        blockers = self._connection.execute(
            """
            SELECT session_id, 'approval_wait' FROM sessions WHERE workspace = ? AND status = 'waiting'
            UNION ALL
            SELECT c.session_id, 'pending_confirmation' FROM action_confirmations c JOIN sessions s USING(session_id)
            WHERE s.workspace = ? AND c.status = 'pending'
            UNION ALL
            SELECT c.session_id, 'claimed_continuation' FROM continuations c JOIN sessions s USING(session_id)
            WHERE s.workspace = ? AND c.status = 'claimed'
            ORDER BY session_id
            """,
            (workspace, workspace, workspace),
        ).fetchall()
        if blockers:
            joined = "; ".join(f"{sid} is blocked ({reason})" for sid, reason in blockers)
            raise StoreConflict(f"adoption blocked: {joined}")
        # Only offline adoption holds both leases and can prove every running session is abandoned.
        rows = self._connection.execute(
            "SELECT session_id FROM sessions WHERE workspace = ? AND status = 'running' ORDER BY session_id", (workspace,)
        ).fetchall()
        for (session_id,) in rows:
            recover_run_locked(
                self._connection,
                read_session(self._connection, session_id),
                revision_id=revision_id,
                fact_observers=change.fact_observers,
                now=now,
            )

    def _publish_locked(self, workspace: str, revision_id: str, removed: tuple[str, ...], now: int) -> None:
        self._connection.execute(
            "UPDATE sessions SET active_revision_id = ?, updated_at = ? WHERE workspace = ?",
            (revision_id, now, workspace),
        )
        sessions = "SELECT session_id FROM sessions WHERE workspace = ?"
        for owner in removed:
            for table in ("session_overlays", "window_projections", "session_budgets"):
                self._connection.execute(f"DELETE FROM {table} WHERE owner = ? AND session_id IN ({sessions})", (owner, workspace))
            # Claimed wakeups belong to a run and settle with that run.
            self._connection.execute(
                "UPDATE wakeups SET status = 'cancelled', updated_at = ? WHERE status = 'pending' AND owner = ? AND workspace = ?",
                (now, owner, workspace),
            )
        for table in ("continuations", "background_actions"):
            pending = f"status IN ('pending', 'claimed') AND session_id IN ({sessions})"
            for owner in removed:
                self._connection.execute(
                    f"UPDATE {table} SET status = 'cancelled', updated_at = ? WHERE owner = ? AND {pending}",
                    (now, owner, workspace),
                )
            self._connection.execute(
                f"UPDATE {table} SET revision_id = ?, updated_at = ? WHERE {pending}",
                (revision_id, now, workspace),
            )
        self._connection.execute(
            f"UPDATE checkpoints SET revision_id = ?, updated_at = ? WHERE kind <> 'terminal' AND session_id IN ({sessions})",
            (revision_id, now, workspace),
        )

    def _activation_blockers_locked(self, workspace: str, acting_session_id: str) -> list[str]:
        """Blockers that must stop a capability switch; callers hold the connection lock."""
        blockers: list[str] = []
        cursor = self._connection.execute(
            """
            SELECT session_id, status
            FROM sessions
            WHERE workspace = ? AND session_id <> ? AND status IN ('running', 'waiting')
            ORDER BY session_id ASC
            """,
            (workspace, acting_session_id),
        )
        blockers.extend(f"session {session_id} is {status}" for (session_id, status) in cursor.fetchall())
        cursor = self._connection.execute(
            """
            SELECT session_id, request_id
            FROM action_confirmations
            WHERE status = 'pending' AND session_id <> ?
              AND session_id IN (SELECT session_id FROM sessions WHERE workspace = ?)
            ORDER BY request_id ASC
            """,
            (acting_session_id, workspace),
        )
        blockers.extend(f"session {session_id} awaits the decision for confirmation {request_id}" for (session_id, request_id) in cursor.fetchall())
        for table, key in (("continuations", "continuation_id"), ("background_actions", "action_id")):
            rows = self._connection.execute(
                f"""
                SELECT session_id, {key}, owner, status
                FROM {table}
                WHERE status IN ('pending', 'claimed') AND session_id <> ?
                  AND session_id IN (SELECT session_id FROM sessions WHERE workspace = ?)
                ORDER BY {key}
                """,
                (acting_session_id, workspace),
            )
            blockers.extend(f"session {sid} has a {status} continuation {item} owned by {owner}" for sid, item, owner, status in rows)
        claimed = self._connection.execute(
            "SELECT count(*) FROM continuations WHERE session_id = ? AND status = 'claimed'",
            (acting_session_id,),
        ).fetchone()
        if claimed[0] > 1:
            blockers.append(f"session {acting_session_id} has multiple claimed continuations")
        return blockers

    def activation_blockers(self, workspace: str, acting_session_id: str) -> tuple[str, ...]:
        """Read-only view of everything that must be idle before a capability switch."""
        with self._lock:
            self._check_open()
            return tuple(self._activation_blockers_locked(workspace, acting_session_id))
