"""Atomic claims and run starts for model continuations."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import replace

from ...sdk.json_values import own_json_object
from ..events import CHILD_MESSAGE_OWNER, EventType
from ._database import _ConnectionStore
from ._rows import (
    _checkpoint_index_values,
    _CheckpointGuardColumns,
    _ChildClaimGuardColumns,
    _ContinuationColumns,
    _decode_closed_enum,
    _decode_continuation,
    _decode_tool_allowlist,
    _SessionColumns,
)
from ._values import (
    CheckpointKind,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    FencedSubtree,
    SessionArchived,
    SessionRecord,
    SessionStatus,
    StoreConflict,
    StoredEvent,
    UnknownSession,
    canonical_json,
)
from .writes import insert_session_event_locked


class _ContinuationClaimsMixin(_ConnectionStore):
    """Transactionally claim child messages and start continuations."""

    def claim_child_messages(
        self,
        session_id: str,
        run_id: str,
        *,
        revision_id: str,
        limit: int = 8,
    ) -> tuple[StoredEvent, ...]:
        """Claim pending core child messages into the CURRENT running run.

        This is the steering boundary: the caller has just committed the whole native batch and
        is about to assemble the next provider request, so the message is appended to the same
        run and rendered by the next context assembly. Eligibility is checked in the same
        transaction as the claim: a session that is waiting, interrupted, terminal, on another
        revision, or driven by another run cannot consume the message here.
        """
        with self._lock:
            self._check_open()
            in_transaction = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                in_transaction = True
                row = self._connection.execute(
                    """
                    SELECT status, active_revision_id, run_id, last_event_sequence
                    FROM sessions WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise UnknownSession(f"session {session_id!r} does not exist", session_id)
                guard_row = _ChildClaimGuardColumns(*row)
                sequence = guard_row.last_event_sequence
                guard_status = _decode_closed_enum(SessionStatus, guard_row.status, field="status", record=f"session {session_id!r}")
                if guard_status is not SessionStatus.RUNNING or guard_row.run_id != run_id or guard_row.active_revision_id != revision_id:
                    self._connection.execute("COMMIT")
                    in_transaction = False
                    return ()
                rows = self._connection.execute(
                    """
                    SELECT continuation_id, source, payload_json, role
                    FROM continuations
                    WHERE session_id = ? AND status = 'pending' AND owner = ?
                      AND kind IN ('child_followup', 'child_finished', 'child_parent_message')
                    ORDER BY created_at ASC, insertion_order ASC
                    LIMIT ?
                    """,
                    (session_id, CHILD_MESSAGE_OWNER, max(1, limit)),
                ).fetchall()
                if not rows:
                    self._connection.execute("COMMIT")
                    in_transaction = False
                    return ()
                now = int(time.time() * 1000)
                claimed: list[StoredEvent] = []
                for continuation_id, source, payload_json, role in rows:
                    # The appended event IS the delivery: the message now belongs to this run's
                    # committed prefix, so completing the row prevents any later drain from
                    # starting it again. A crash before the next dispatch resumes from the
                    # checkpoint with the event already in context.
                    self._connection.execute(
                        """
                        UPDATE continuations
                        SET status = 'completed', run_id = ?, updated_at = ?
                        WHERE continuation_id = ? AND status = 'pending'
                        """,
                        (run_id, now, continuation_id),
                    )
                    sequence += 1
                    payload = own_json_object(json.loads(payload_json))
                    claimed.append(
                        insert_session_event_locked(
                            self._connection,
                            session_id,
                            sequence,
                            run_id=run_id,
                            revision_id=revision_id,
                            draft=EventDraft(
                                EventType.CONTINUATION_STARTED,
                                source,
                                "plugin",
                                {"continuation_id": continuation_id, "payload": payload, "role": str(role)},
                            ),
                            now=now,
                        )
                    )
                self._connection.execute(
                    "UPDATE sessions SET last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
                    (sequence, now, session_id),
                )
                # The appended messages are part of the resumable prefix: a crash before the next
                # provider request must render them, not reject them as intervening events.
                self._connection.execute(
                    "UPDATE checkpoints SET last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
                    (sequence, now, session_id),
                )
                self._connection.execute("COMMIT")
                in_transaction = False
                return tuple(claimed)
            except Exception:
                if in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    def claim_and_start_continuation(
        self,
        session_id: str,
        run_id: str,
        logical_turn: str,
        *,
        revision_id: str,
        caller_chain: frozenset[str],
        initial_root_budget: int | None = None,
        max_steps: int | None = None,
        continuation_id: str | None = None,
        automatic: bool = False,
    ) -> tuple[ContinuationRecord, SessionRecord]:
        """Atomically claim ONE continuation, emit continuation_started, advance session, and commit ready CP.

        With `continuation_id`, only that exact row is eligible: a caller that reserved an
        identity before enqueuing never starts somebody else's older message.
        """
        with self._lock:
            self._check_open()
            in_transaction = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                in_transaction = True

                cursor = self._connection.execute(
                    """
                    SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
                           parent_session_id, root_session_id, depth, tool_allowlist_json, archived_at
                    FROM sessions
                    WHERE session_id = ?
                    """,
                    (session_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise UnknownSession(f"session {session_id!r} does not exist", session_id)
                session_row = _SessionColumns(*row)
                if session_row.archived_at is not None:
                    raise SessionArchived(session_row.root_session_id)
                session_status = _decode_closed_enum(SessionStatus, session_row.status, field="status", record=f"session {session_id!r}")
                if session_row.active_revision_id != revision_id:
                    raise StoreConflict(
                        f"active revision mismatch for session {session_id!r}: active is {session_row.active_revision_id!r}, got {revision_id!r}"
                    )

                checkpoint_query_row = self._connection.execute(
                    "SELECT kind, run_id, payload_json FROM checkpoints WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                checkpoint_guard = None if checkpoint_query_row is None else _CheckpointGuardColumns(*checkpoint_query_row)
                guard_kind = (
                    None
                    if checkpoint_guard is None
                    else _decode_closed_enum(CheckpointKind, checkpoint_guard.kind, field="kind", record=f"checkpoint of session {session_id!r}")
                )
                now = int(time.time() * 1000)

                c_cursor = self._connection.execute(
                    """
                    SELECT continuation_id, owner, session_id, source, run_id, revision_id,
                           idempotency_key, root_id, status, payload_json, created_at, updated_at, role
                    FROM continuations
                    WHERE session_id = ? AND status = 'pending'
                      AND owner <> 'core'
                      AND (? IS NULL OR continuation_id = ?)
                      AND NOT (? AND owner = ? AND COALESCE(kind, '') IN ('child_finished', 'child_parent_message'))
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (session_id, continuation_id, continuation_id, automatic and session_status is SessionStatus.INTERRUPTED, CHILD_MESSAGE_OWNER),
                )
                pending_row = c_cursor.fetchone()
                cont_row = None if pending_row is None else _ContinuationColumns(*pending_row)
                guard = self._cancel_fence_guard
                if guard is not None and cont_row is not None and cont_row.owner == CHILD_MESSAGE_OWNER:
                    fenced = guard(caller_chain, session_id)
                    if fenced is not None:
                        raise FencedSubtree(fenced, session_id)
                if cont_row is None:
                    c_cursor2 = self._connection.execute(
                        """
                        SELECT continuation_id, owner, session_id, source, run_id, revision_id,
                               idempotency_key, root_id, status, payload_json, created_at, updated_at, role
                        FROM continuations
                        WHERE session_id = ? AND status = 'claimed'
                          AND owner <> 'core'
                          AND (? IS NULL OR continuation_id = ?)
                        ORDER BY created_at ASC
                        LIMIT 1
                        """,
                        (session_id, continuation_id, continuation_id),
                    )
                    claimed_row = c_cursor2.fetchone()
                    if claimed_row is None:
                        raise StoreConflict(f"no pending or claimed continuations for session {session_id!r}")
                    cont_row = _ContinuationColumns(*claimed_row)
                    if checkpoint_guard is None:
                        raise StoreConflict(f"claimed continuation {cont_row.continuation_id!r} has no resumable checkpoint")
                    if guard_kind is CheckpointKind.TERMINAL:
                        raise StoreConflict(f"claimed continuation {cont_row.continuation_id!r} has a terminal checkpoint")
                    try:
                        cp_payload = json.loads(checkpoint_guard.payload_json)
                    except (TypeError, ValueError) as exc:
                        raise StoreConflict(f"claimed continuation {cont_row.continuation_id!r} has a malformed checkpoint") from exc
                    if not isinstance(cp_payload, Mapping):
                        raise StoreConflict(f"claimed continuation {cont_row.continuation_id!r} has a malformed checkpoint")
                    if (
                        checkpoint_guard.run_id != cont_row.run_id
                        or cp_payload.get("continuation_id") != cont_row.continuation_id
                        or not cont_row.root_id
                        or cp_payload.get("root_id") != cont_row.root_id
                    ):
                        raise StoreConflict(f"claimed continuation {cont_row.continuation_id!r} does not own its checkpoint/root action identity")
                    claimed_record = _decode_continuation(claimed_row)
                    self._connection.execute("COMMIT")
                    in_transaction = False
                    return claimed_record, SessionRecord(
                        session_id=session_id,
                        workspace=session_row.workspace,
                        status=session_status,
                        active_revision_id=session_row.active_revision_id,
                        run_id=session_row.run_id,
                        turn=session_row.turn,
                        last_event_sequence=session_row.last_event_sequence,
                        root_session_id=session_row.root_session_id,
                        parent_session_id=session_row.parent_session_id,
                        depth=session_row.depth,
                        tool_allowlist=_decode_tool_allowlist(session_row.tool_allowlist_json),
                    )

                if not cont_row.root_id:
                    raise StoreConflict(f"continuation {cont_row.continuation_id!r} has no captured root action identity")
                if session_status not in (
                    SessionStatus.IDLE,
                    SessionStatus.COMPLETED,
                    SessionStatus.FAILED,
                    SessionStatus.INTERRUPTED,
                ):
                    raise StoreConflict(f"session {session_id!r} already holds active work ({session_status.value})")
                if session_status is SessionStatus.IDLE and session_row.parent_session_id is not None:
                    # A spawned child is idle only before its first run commits; its first
                    # boundary merges the queued follow-up instead of racing a second start.
                    raise StoreConflict(f"child session {session_id!r} has not committed its spawn run")
                if guard_kind is not None and guard_kind is not CheckpointKind.TERMINAL:
                    raise StoreConflict(f"session {session_id!r} holds a resumable/parked checkpoint ({guard_kind.value})")
                claimed_other = self._connection.execute(
                    "SELECT 1 FROM continuations WHERE session_id = ? AND status = 'claimed' LIMIT 1",
                    (session_id,),
                ).fetchone()
                if claimed_other is not None:
                    raise StoreConflict(f"session {session_id!r} already has claimed work")
                cid = cont_row.continuation_id
                self._connection.execute(
                    """
                    UPDATE continuations
                    SET status = 'claimed', run_id = ?, updated_at = ?
                    WHERE continuation_id = ?
                    """,
                    (run_id, now, cid),
                )

                assert pending_row is not None
                cont_record = replace(
                    _decode_continuation(pending_row),
                    run_id=run_id,
                    revision_id=revision_id,
                    status=ContinuationStatus.CLAIMED,
                    updated_at=now,
                )

                new_seq = session_row.last_event_sequence + 1
                insert_session_event_locked(
                    self._connection,
                    session_id,
                    new_seq,
                    run_id=run_id,
                    revision_id=revision_id,
                    draft=EventDraft(
                        EventType.CONTINUATION_STARTED,
                        f"plugin.{cont_record.owner}",
                        "plugin",
                        {"continuation_id": cont_record.continuation_id, "payload": cont_record.payload, "role": cont_record.role},
                    ),
                    now=now,
                )

                new_turn = session_row.turn + 1
                self._connection.execute(
                    """
                    UPDATE sessions
                    SET status = 'running',
                        run_id = ?,
                        turn = ?,
                        updated_at = ?,
                        last_event_sequence = ?
                    WHERE session_id = ?
                    """,
                    (run_id, new_turn, now, new_seq, session_id),
                )

                payload_max_steps = cont_record.payload.get("max_steps")
                if payload_max_steps is not None and (type(payload_max_steps) is not int or payload_max_steps < 1):
                    raise StoreConflict(f"continuation {cont_record.continuation_id!r} has an invalid max_steps cap")
                if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
                    raise ValueError("max_steps must be a positive integer or null")
                effective_steps = payload_max_steps
                if max_steps is not None:
                    effective_steps = max_steps if effective_steps is None else min(effective_steps, max_steps)
                checkpoint_payload = {
                    "step": 0,
                    "continuation_id": cont_record.continuation_id,
                    "root_id": cont_record.root_id,
                    "logical_turn": logical_turn,
                    "initial_root_budget": initial_root_budget,
                    "max_steps": effective_steps,
                }
                checkpoint_json = canonical_json(checkpoint_payload)
                checkpoint_root_id, checkpoint_approval, checkpoint_ask_seq, checkpoint_ask_req = _checkpoint_index_values(checkpoint_payload)
                self._connection.execute(
                    """
                    INSERT INTO checkpoints (
                        session_id, kind, revision_id, run_id, last_event_sequence, payload_json,
                        root_id, approval_sequence, ask_sequence, ask_request_id, updated_at
                    ) VALUES (?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (session_id) DO UPDATE SET
                        kind = excluded.kind,
                        revision_id = excluded.revision_id,
                        run_id = excluded.run_id,
                        last_event_sequence = excluded.last_event_sequence,
                        payload_json = excluded.payload_json,
                        root_id = excluded.root_id,
                        approval_sequence = excluded.approval_sequence,
                        ask_sequence = excluded.ask_sequence,
                        ask_request_id = excluded.ask_request_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        session_id,
                        revision_id,
                        run_id,
                        new_seq,
                        checkpoint_json,
                        checkpoint_root_id,
                        checkpoint_approval,
                        checkpoint_ask_seq,
                        checkpoint_ask_req,
                        now,
                    ),
                )

                self._connection.execute("COMMIT")
                in_transaction = False
                return cont_record, SessionRecord(
                    session_id=session_id,
                    workspace=session_row.workspace,
                    status=SessionStatus.RUNNING,
                    active_revision_id=revision_id,
                    run_id=run_id,
                    root_session_id=session_row.root_session_id,
                    parent_session_id=session_row.parent_session_id,
                    depth=session_row.depth,
                    tool_allowlist=_decode_tool_allowlist(session_row.tool_allowlist_json),
                    turn=new_turn,
                    last_event_sequence=new_seq,
                )
            except Exception:
                if in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
