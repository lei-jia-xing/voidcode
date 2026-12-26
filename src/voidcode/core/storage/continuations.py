"""Model continuation storage domain.

Queued model messages: enqueue, terminal settlement, observer receipts, and root-action
budgets. Atomic claims and run starts live in `_continuation_claims`; user follow-ups live
in `followups`, and driver-run foreground composition workers live in `background_actions`.

"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass

from voidcode.sdk.json_values import canonical_json
from voidcode.sdk.services.common import SHA256_PATTERN, SQLITE_INT_MAX

from ..events import CHILD_MESSAGE_OWNER, EventType
from ._database import _ConnectionStore
from ._rows import (
    _continuation_kind,
    _decode_closed_enum,
    _decode_continuation,
    _RootBudgetColumns,
)
from ._values import (
    MAX_CONTINUATION_PAYLOAD_BYTES,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    FencedSubtree,
    ScheduledMessageRole,
    SessionRecord,
    StoreConflict,
    StoredEvent,
    UnknownContinuation,
)
from .session_queries import read_session
from .writes import insert_session_event_locked

_CHILD_EVENT_SOURCES: tuple[str, str] = ("core", f"plugin.{CHILD_MESSAGE_OWNER}")


@dataclass(frozen=True, slots=True)
class _ChildQuestion:
    child_session_id: str
    message_id: str
    parent_seq: int | None
    child_seq: int | None
    run_id: str | None


def _decode_string_list(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str):
        return ()
    decoded = json.loads(raw)
    if not isinstance(decoded, list):
        return ()
    return tuple(item for item in decoded if isinstance(item, str) and item)


def _read_child_questions_locked(connection: sqlite3.Connection, session_id: str) -> list[_ChildQuestion]:
    """Read committed and still-queued await_reply child questions on ``session_id``."""
    questions: list[_ChildQuestion] = []
    seen_ids: set[str] = set()
    event_rows = connection.execute(
        """
        SELECT
            sequence,
            json_extract(payload_json, '$.continuation_id'),
            json_extract(payload_json, '$.payload.child_session_id'),
            json_extract(payload_json, '$.payload.child_sequence')
        FROM session_events
        WHERE session_id = ?
          AND event_type = ?
          AND source IN (?, ?)
          AND json_extract(payload_json, '$.payload.kind') = 'child_parent_message'
          AND json_type(payload_json, '$.payload.await_reply') = 'true'
        ORDER BY sequence ASC
        """,
        (session_id, EventType.CONTINUATION_STARTED.value, *_CHILD_EVENT_SOURCES),
    ).fetchall()
    for parent_seq, message_id, child_session_id, child_seq in event_rows:
        if not isinstance(message_id, str) or not message_id:
            raise StoreConflict(f"committed child question at sequence {parent_seq} has no message identity")
        if not isinstance(child_session_id, str) or not child_session_id:
            raise StoreConflict(f"child question {message_id!r} has no child identity")
        if message_id in seen_ids:
            continue
        seen_ids.add(message_id)
        questions.append(
            _ChildQuestion(
                child_session_id=child_session_id,
                message_id=message_id,
                parent_seq=int(parent_seq),
                child_seq=int(child_seq) if type(child_seq) is int and child_seq >= 0 else None,
                run_id=None,
            )
        )

    pending_rows = connection.execute(
        """
        SELECT
            continuation_id,
            run_id,
            json_extract(payload_json, '$.child_session_id'),
            json_extract(payload_json, '$.child_sequence')
        FROM continuations
        WHERE session_id = ? AND owner = ? AND status IN ('pending', 'claimed')
          AND json_extract(payload_json, '$.kind') = 'child_parent_message'
          AND json_type(payload_json, '$.await_reply') = 'true'
        ORDER BY insertion_order ASC
        """,
        (session_id, CHILD_MESSAGE_OWNER),
    ).fetchall()
    for message_id, q_run_id, child_session_id, child_seq in pending_rows:
        if message_id in seen_ids:
            continue
        if not isinstance(child_session_id, str) or not child_session_id:
            raise StoreConflict(f"child question {message_id!r} has no child identity")
        seen_ids.add(message_id)
        questions.append(
            _ChildQuestion(
                child_session_id=child_session_id,
                message_id=str(message_id),
                parent_seq=None,
                child_seq=int(child_seq) if type(child_seq) is int and child_seq >= 0 else None,
                run_id=str(q_run_id) if isinstance(q_run_id, str) and q_run_id else None,
            )
        )
    return questions


def _read_child_resolutions_locked(connection: sqlite3.Connection, child_session_id: str) -> tuple[set[str], int, set[str]]:
    """Return ``(answered_message_ids, max_terminal_seq, terminal_run_ids)`` for one child."""
    answered: set[str] = set()
    for (raw_ids,) in connection.execute(
        """
        SELECT json_extract(payload_json, '$.payload.answered_question_ids')
        FROM session_events
        WHERE session_id = ?
          AND event_type = ?
          AND source IN (?, ?)
          AND json_extract(payload_json, '$.payload.kind') = 'child_followup'
          AND json_type(payload_json, '$.payload.answered_question_ids') = 'array'
        """,
        (child_session_id, EventType.CONTINUATION_STARTED.value, *_CHILD_EVENT_SOURCES),
    ).fetchall():
        answered.update(_decode_string_list(raw_ids))
    for (raw_ids,) in connection.execute(
        """
        SELECT json_extract(payload_json, '$.answered_question_ids')
        FROM continuations
        WHERE session_id = ? AND owner = ? AND status IN ('pending', 'claimed')
          AND json_extract(payload_json, '$.kind') = 'child_followup'
          AND json_type(payload_json, '$.answered_question_ids') = 'array'
        """,
        (child_session_id, CHILD_MESSAGE_OWNER),
    ).fetchall():
        answered.update(_decode_string_list(raw_ids))

    max_terminal_seq = 0
    terminal_runs: set[str] = set()
    for seq, run_id, ev_type, stop_cause in connection.execute(
        """
        SELECT sequence, run_id, event_type, json_extract(payload_json, '$.stop_cause')
        FROM session_events
        WHERE session_id = ? AND event_type IN (?, ?, ?)
        """,
        (
            child_session_id,
            EventType.CHILD_YIELDED.value,
            EventType.RUN_FAILED.value,
            EventType.RUN_INTERRUPTED.value,
        ),
    ).fetchall():
        if ev_type == EventType.RUN_INTERRUPTED.value and stop_cause not in ("owner_cancel", "user_stop"):
            continue
        seq_int = int(seq)
        if seq_int > max_terminal_seq:
            max_terminal_seq = seq_int
        if isinstance(run_id, str) and run_id:
            terminal_runs.add(run_id)
    return answered, max_terminal_seq, terminal_runs


def _read_parent_closed_child_seqs_locked(
    connection: sqlite3.Connection,
    session_id: str,
) -> dict[str, int]:
    """Latest parent sequence where each child finished with yield/failure/cancel (legacy fallback)."""
    closed_seq: dict[str, int] = {}
    for seq, child_session_id, status, accepted_yield in connection.execute(
        """
        SELECT
            sequence,
            json_extract(payload_json, '$.child_session_id'),
            json_extract(payload_json, '$.status'),
            json_type(payload_json, '$.accepted_yield')
        FROM session_events
        WHERE session_id = ? AND event_type = ?
        """,
        (session_id, EventType.CHILD_FINISHED.value),
    ).fetchall():
        if not isinstance(child_session_id, str) or not child_session_id:
            continue
        if accepted_yield == "true" or status in ("failed", "cancelled"):
            seq_int = int(seq)
            if seq_int > closed_seq.get(child_session_id, 0):
                closed_seq[child_session_id] = seq_int
    return closed_seq


class _ContinuationsMixin(_ConnectionStore):
    """Queued model continuations and root budgets."""

    def has_queued_child_followup(self, session_id: str) -> bool:
        """Whether one session holds a pending core child follow-up (never notices or claims)."""
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                """
                SELECT 1 FROM continuations
                WHERE session_id = ? AND status = 'pending' AND owner = ?
                  AND kind = 'child_followup'
                LIMIT 1
                """,
                (session_id, CHILD_MESSAGE_OWNER),
            ).fetchone()
            return row is not None

    def child_message_ids(self, session_id: str) -> tuple[str, ...]:
        """Capture exact pending or claimed core child-message identities."""
        with self._lock:
            self._check_open()
            rows = self._connection.execute(
                """
                SELECT continuation_id FROM continuations
                WHERE session_id = ? AND status IN ('pending', 'claimed') AND owner = ?
                ORDER BY insertion_order ASC
                """,
                (session_id, CHILD_MESSAGE_OWNER),
            ).fetchall()
            return tuple(continuation_id for (continuation_id,) in rows)

    def unanswered_child_questions(self, session_id: str) -> tuple[tuple[str, str], ...]:
        """Compute unanswered ``(child_session_id, message_id)`` pairs for direct children of ``session_id``."""
        with self._lock:
            self._check_open()
            with self._atomic(immediate=False):
                questions = _read_child_questions_locked(self._connection, session_id)
                if not questions:
                    return ()
                # Copied events in a rewound fork still mention pre-rewind children owned by the
                # source branch; ignore any child whose parent_session_id is not this session.
                owned_children = {
                    str(child_id)
                    for (child_id,) in self._connection.execute(
                        "SELECT session_id FROM sessions WHERE parent_session_id = ?",
                        (session_id,),
                    ).fetchall()
                }
                owned_questions = [q for q in questions if q.child_session_id in owned_children]
                if not owned_questions:
                    return ()
                resolutions = {
                    child_id: _read_child_resolutions_locked(self._connection, child_id) for child_id in {q.child_session_id for q in owned_questions}
                }
                parent_closed = (
                    _read_parent_closed_child_seqs_locked(self._connection, session_id)
                    if any(q.child_seq is None and q.parent_seq is not None for q in owned_questions)
                    else {}
                )
                unresolved: list[tuple[str, str]] = []
                for question in owned_questions:
                    child_id = question.child_session_id
                    answered_ids, max_terminal_seq, terminal_runs = resolutions[child_id]
                    if question.message_id in answered_ids:
                        continue
                    if question.child_seq is not None:
                        if max_terminal_seq > question.child_seq:
                            continue
                    else:
                        if question.run_id is not None and question.run_id in terminal_runs:
                            continue
                        if question.parent_seq is not None and parent_closed.get(child_id, 0) > question.parent_seq:
                            continue
                    unresolved.append((child_id, question.message_id))
                return tuple(unresolved)

    def child_wait_registrations(self, child_session_ids: Sequence[str]) -> tuple[tuple[SessionRecord, tuple[str, ...]], ...]:
        """Snapshot current child runs and their registered child messages atomically."""
        with self._lock:
            self._check_open()
            with self._atomic(immediate=False):
                snapshots = tuple(
                    (read_session(self._connection, child_session_id), self.child_message_ids(child_session_id))
                    for child_session_id in child_session_ids
                )
                return snapshots

    def enqueue_continuation(
        self,
        continuation_id: str,
        owner: str,
        session_id: str,
        source: str,
        run_id: str,
        revision_id: str,
        payload: Mapping[str, object],
        *,
        idempotency_key: str | None = None,
        root_id: str | None = None,
        root_budget: int | None = None,
        role: ScheduledMessageRole = "system",
        caller_chain: frozenset[str] | None = None,
        admission_guard: Callable[[], bool] | None = None,
    ) -> str:
        """Queue a continuation with its stable action-chain identity."""
        if role not in ("system", "user"):
            raise ValueError("continuation role must be 'system' or 'user'")
        if not isinstance(root_id, str) or not root_id:
            raise StoreConflict("continuation requires a captured root action identity")
        payload_json = canonical_json(payload)
        with self._lock:
            self._check_open()
            guard = self._cancel_fence_guard
            if guard is not None and owner == CHILD_MESSAGE_OWNER and payload.get("kind") in ("child_followup", "child_parent_message"):
                chain = caller_chain
                if chain is None:
                    ancestors = self._connection.execute(
                        """
                        WITH RECURSIVE ancestors(session_id, parent_session_id) AS (
                            SELECT session_id, parent_session_id FROM sessions WHERE session_id = ?
                            UNION
                            SELECT s.session_id, s.parent_session_id FROM sessions s
                            JOIN ancestors a ON s.session_id = a.parent_session_id
                        )
                        SELECT session_id FROM ancestors
                        """,
                        (session_id,),
                    ).fetchall()
                    chain = frozenset(session_ancestor for (session_ancestor,) in ancestors)
                fenced = guard(chain, session_id)
                if fenced is not None:
                    raise FencedSubtree(fenced, session_id)
            if admission_guard is not None and not admission_guard():
                raise PermissionError("calling invocation is no longer active")
            now = self._clock.now_ms()
            if idempotency_key is not None:
                cursor = self._connection.execute(
                    """
                    SELECT continuation_id, root_id, payload_json FROM continuations
                    WHERE session_id = ? AND owner = ? AND idempotency_key = ?
                    """,
                    (session_id, owner, idempotency_key),
                )
                row = cursor.fetchone()
                if row is not None:
                    existing_id, existing_root_id, existing_payload_json = row
                    if existing_root_id != root_id or existing_payload_json != payload_json:
                        raise StoreConflict("continuation idempotency key was already used with a different authorization or payload")
                    return existing_id
            continuation_size = len(payload_json.encode("utf-8"))
            if continuation_size > MAX_CONTINUATION_PAYLOAD_BYTES:
                raise StoreConflict(
                    f"continuation {continuation_id!r} payload is {continuation_size} bytes, "
                    f"exceeding the {MAX_CONTINUATION_PAYLOAD_BYTES}-byte continuation-payload bound"
                )
            if root_budget is not None:
                if type(root_budget) is not int or not 0 <= root_budget <= SQLITE_INT_MAX:
                    raise ValueError("root_budget must fit a non-negative SQLite INTEGER")
                self._connection.execute(
                    """
                    INSERT OR IGNORE INTO root_budgets (root_id, budget, reserved, created_at, updated_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (root_id, root_budget, now, now),
                )
            try:
                self._connection.execute(
                    """
                    INSERT INTO continuations (
                        continuation_id, owner, session_id, source, kind, run_id, revision_id,
                        idempotency_key, root_id, role, status, payload_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        continuation_id,
                        owner,
                        session_id,
                        source,
                        _continuation_kind(payload),
                        run_id,
                        revision_id,
                        idempotency_key,
                        root_id,
                        role,
                        payload_json,
                        now,
                        now,
                    ),
                )
                return continuation_id
            except sqlite3.IntegrityError as exc:
                raise StoreConflict(f"continuation {continuation_id!r} already exists") from exc

    def enqueue_user_followup(
        self,
        continuation_id: str,
        session_id: str,
        run_id: str,
        revision_id: str,
        payload: Mapping[str, object],
        *,
        root_id: str,
    ) -> StoredEvent:
        """Commit the queued continuation and its visible event together."""
        prompt = payload.get("prompt")
        if not isinstance(prompt, str):
            raise ValueError("queued follow-up requires a prompt")
        raw_images = payload.get("images")
        queued_payload: dict[str, object] = {
            "continuation_id": continuation_id,
            "prompt": prompt,
            "image_count": len(raw_images) if isinstance(raw_images, (list, tuple)) else 0,
        }
        if "max_steps" in payload:
            queued_payload["max_steps"] = payload["max_steps"]
        if "output_schema" in payload:
            queued_payload["output_schema"] = payload["output_schema"]
        with self._lock:
            self._check_open()
            with self._atomic():
                self.enqueue_continuation(
                    continuation_id, "core", session_id, "user_message", run_id, revision_id, payload, root_id=root_id, role="user"
                )
                return self._append_event_at_tip_locked(
                    session_id,
                    revision_id=revision_id,
                    run_id=run_id or continuation_id,
                    event=EventDraft(EventType.FOLLOWUP_QUEUED, "core", "user", queued_payload),
                )

    def ensure_root_budget(self, root_id: str, budget: int | None) -> None:
        """Record a finite root action authorization once; `None` means no action cap."""
        if budget is None:
            return
        if type(budget) is not int or not 0 <= budget <= SQLITE_INT_MAX:
            raise ValueError("root_action_budget must fit a non-negative SQLite INTEGER")
        with self._lock:
            self._check_open()
            now = self._clock.now_ms()
            self._connection.execute(
                """
                INSERT OR IGNORE INTO root_budgets (root_id, budget, reserved, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (root_id, budget, now, now),
            )

    def root_budget_state(self, root_id: str) -> tuple[int, int] | None:
        """Return (budget, reserved) for a root action chain, or None when unknown."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                "SELECT budget, reserved FROM root_budgets WHERE root_id = ?",
                (root_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            counters = _RootBudgetColumns(*row)
            return (counters.budget, counters.reserved)

    def continuation_id_for_idempotency(self, session_id: str, owner: str, idempotency_key: str) -> str | None:
        """Return the durable model-continuation id already recorded for an idempotency key.

        Background actions live in their own table with their own namespace: the same
        owner/session/key may name one model message AND one background action, and
        neither lookup may swallow the other (ordinary keys are arbitrary strings).
        """
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                """
                SELECT continuation_id FROM continuations
                WHERE session_id = ? AND owner = ? AND idempotency_key = ?
                """,
                (session_id, owner, idempotency_key),
            )
            row = cursor.fetchone()
            return None if row is None else row[0]

    def continuation_status(self, continuation_id: str) -> ContinuationStatus | None:
        """Return the durable status of one continuation row, or None when absent."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                "SELECT status FROM continuations WHERE continuation_id = ?",
                (continuation_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return _decode_closed_enum(ContinuationStatus, row[0], field="status", record=f"continuation {continuation_id!r}")

    def continuation_owner(self, continuation_id: str) -> str | None:
        """Return the owning plugin of one continuation row, or None when absent."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                "SELECT owner FROM continuations WHERE continuation_id = ?",
                (continuation_id,),
            )
            row = cursor.fetchone()
            return None if row is None else row[0]

    def pending_continuations(
        self,
        session_id: str,
        limit: int = 1,
    ) -> tuple[ContinuationRecord, ...]:
        """Fetch pending model continuations in order of creation (never background actions)."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                """
                SELECT continuation_id, owner, session_id, source, run_id, revision_id,
                       idempotency_key, root_id, status, payload_json, created_at, updated_at, role
                FROM continuations
                WHERE session_id = ? AND status = 'pending'
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (session_id, max(1, limit)),
            )
            return tuple(_decode_continuation(row) for row in cursor.fetchall())

    def claimed_continuations(
        self,
        session_id: str,
        limit: int = 100,
    ) -> tuple[ContinuationRecord, ...]:
        """Fetch previously claimed model continuations for recovery (never background actions)."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                """
                SELECT continuation_id, owner, session_id, source, run_id, revision_id,
                       idempotency_key, root_id, status, payload_json, created_at, updated_at, role
                FROM continuations
                WHERE session_id = ? AND status = 'claimed'
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (session_id, max(1, limit)),
            )
            return tuple(_decode_continuation(row) for row in cursor.fetchall())

    def complete_continuation(self, continuation_id: str, status: ContinuationStatus = ContinuationStatus.COMPLETED) -> None:
        """Mark a claimed continuation as completed, failed, or cancelled."""
        if status not in (ContinuationStatus.COMPLETED, ContinuationStatus.FAILED, ContinuationStatus.CANCELLED):
            raise ValueError(f"continuation completion must be terminal, got {status.value!r}")
        with self._lock:
            self._check_open()
            now = self._clock.now_ms()
            cursor = self._connection.execute(
                """
                UPDATE continuations
                SET status = ?, updated_at = ?
                WHERE continuation_id = ?
                """,
                (status.value, now, continuation_id),
            )
            if cursor.rowcount == 0:
                raise UnknownContinuation(f"continuation {continuation_id!r} does not exist", continuation_id)

    def has_observer_receipt(self, session_id: str, event_sequence: int, owner: str) -> bool:
        """Whether this (source fact event, owner) pair was already delivered exactly once."""
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                """
                SELECT 1 FROM observer_receipts
                WHERE session_id = ? AND event_sequence = ? AND owner = ?
                """,
                (session_id, event_sequence, owner),
            )
            return cursor.fetchone() is not None

    def observer_receipts_for_session(self, session_id: str) -> set[tuple[int, str]]:
        """All committed ``(event_sequence, owner)`` observer receipts for one session."""
        with self._lock:
            self._check_open()
            rows = self._connection.execute(
                """
                SELECT event_sequence, owner
                FROM observer_receipts
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchall()
            return {(int(sequence), str(owner)) for sequence, owner in rows}

    def continuation_started(self, session_id: str, continuation_id: str) -> bool:
        """Whether the exact continuation input was committed into this session's event transcript."""
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                """
                SELECT 1 FROM continuation_starts
                WHERE session_id = ? AND continuation_id = ?
                LIMIT 1
                """,
                (session_id, continuation_id),
            ).fetchone()
            return row is not None

    def cancel_pending_continuations(
        self, session_id: str, owner: str, *, continuation_id: str | None = None, expected_session: SessionRecord | None = None
    ) -> int:
        """Cancel pending owned work, optionally pinned to the session's observed run."""
        with self._lock:
            self._check_open()
            now = self._clock.now_ms()
            sql = """
                UPDATE continuations
                SET status = 'cancelled', updated_at = ?
                WHERE session_id = ? AND owner = ? AND status = 'pending'
                  AND (? IS NULL OR continuation_id = ?)
                  AND (? OR EXISTS (
                      SELECT 1 FROM sessions s WHERE s.session_id = ? AND s.run_id IS ?
                  ))
                """
            parameters = (
                now,
                session_id,
                owner,
                continuation_id,
                continuation_id,
                expected_session is None,
                session_id,
                expected_session.run_id if expected_session is not None else None,
            )
            if owner != "core":
                return self._connection.execute(sql, parameters).rowcount
            # Core-owned follow-ups are submitted user input. Record exactly
            # which still-pending rows were cancelled in the same transaction;
            # claimed, consumed and manually withdrawn rows are not matched.
            # A process signal may re-enter this store while its current
            # thread already owns a transaction. Join that transaction just
            # as the old single UPDATE did, rather than issuing a nested BEGIN.
            with nullcontext() if self._connection.in_transaction else self._atomic():
                rows = self._connection.execute(
                    sql + " RETURNING insertion_order, continuation_id, source, run_id, revision_id, payload_json",
                    parameters,
                ).fetchall()
                for row in sorted(rows, key=lambda item: int(item[0])):
                    if row[2] != "user_message":
                        continue
                    raw = json.loads(str(row[5]))
                    payload = raw if isinstance(raw, dict) else {}
                    prompt = payload.get("prompt")
                    images = payload.get("images")
                    original_images = images if isinstance(images, list) else []
                    retained_images: list[dict[str, object]] = []
                    for image in original_images:
                        if not isinstance(image, Mapping):
                            continue
                        media_type, sha, size = image.get("media_type"), image.get("sha256"), image.get("bytes")
                        if isinstance(media_type, str) and isinstance(sha, str) and SHA256_PATTERN.fullmatch(sha) and type(size) is int and size >= 0:
                            retained_images.append({"media_type": media_type, "sha256": sha, "bytes": size})
                    cancelled_payload: dict[str, object] = {
                        "continuation_id": str(row[1]),
                        "prompt": prompt if isinstance(prompt, str) else "",
                        "image_count": len(original_images),
                        "images": retained_images,
                    }
                    if type(payload.get("max_steps")) is int:
                        cancelled_payload["max_steps"] = payload["max_steps"]
                    if payload.get("output_schema") is not None:
                        cancelled_payload["has_output_schema"] = True
                    self._append_event_at_tip_locked(
                        session_id,
                        revision_id=str(row[4]),
                        run_id=str(row[3]) or str(row[1]),
                        event=EventDraft(EventType.FOLLOWUP_CANCELLED, "core", "core", cancelled_payload),
                    )
                return len(rows)

    def _append_event_at_tip_locked(self, session_id: str, *, revision_id: str, event: EventDraft, run_id: str | None = None) -> StoredEvent:
        session_row = read_session(self._connection, session_id)
        now = self._clock.now_ms()
        resolved_run_id = run_id if run_id is not None else (session_row.run_id or "")
        stored = insert_session_event_locked(
            self._connection,
            session_id,
            session_row.last_event_sequence + 1,
            run_id=resolved_run_id,
            revision_id=revision_id,
            draft=event,
            now=now,
        )
        self._connection.execute(
            "UPDATE sessions SET updated_at = ?, last_event_sequence = ? WHERE session_id = ?",
            (now, stored.sequence, session_id),
        )
        return stored

    def append_session_event_at_tip(
        self,
        session_id: str,
        *,
        revision_id: str,
        event: EventDraft,
        run_id: str | None = None,
    ) -> StoredEvent:
        """Atomically append one event at the session's current durable tip."""
        with self._lock:
            self._check_open()
            with self._atomic():
                return self._append_event_at_tip_locked(session_id, revision_id=revision_id, event=event, run_id=run_id)
