"""Model continuation storage domain.

Queued model messages: enqueue, terminal settlement, observer receipts, and root-action
budgets. Atomic claims and run starts live in `_continuation_claims`; user follow-ups live
in `followups`, wakeups live in `wakeups`, and driver-run background actions live in `background_actions`.

"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence

from voidcode.sdk.services.common import SQLITE_INT_MAX

from ..events import CHILD_MESSAGE_OWNER
from ._database import _ConnectionStore
from ._rows import (
    _continuation_kind,
    _decode_closed_enum,
    _decode_continuation,
    _RootBudgetColumns,
)
from ._values import (
    BACKGROUND_ACTION_SOURCE,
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
    canonical_json,
)
from .session_queries import read_session
from .writes import insert_session_event_locked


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

    def pending_child_questions(self, session_id: str) -> tuple[tuple[str, str], ...]:
        """Read logical child and message IDs without loading unrelated continuations."""
        with self._lock:
            self._check_open()
            rows = self._connection.execute(
                """
                SELECT json_extract(payload_json, '$.child_session_id'), continuation_id
                FROM continuations
                WHERE session_id = ? AND owner = ? AND status = 'pending'
                  AND json_extract(payload_json, '$.kind') = 'child_parent_message'
                  AND json_type(payload_json, '$.await_reply') = 'true'
                ORDER BY insertion_order
                """,
                (session_id, CHILD_MESSAGE_OWNER),
            )
            questions: list[tuple[str, str]] = []
            for child_id, message_id in rows:
                if not isinstance(child_id, str) or not child_id:
                    raise StoreConflict(f"child question {message_id!r} has no child identity")
                questions.append((child_id, message_id))
            return tuple(questions)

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
        if source == BACKGROUND_ACTION_SOURCE:
            raise ValueError("enqueue_continuation is model-only; queue background actions with enqueue_background_action")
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
            cursor = self._connection.execute(
                """
                UPDATE continuations
                SET status = 'cancelled', updated_at = ?
                WHERE session_id = ? AND owner = ? AND status = 'pending'
                  AND (? IS NULL OR continuation_id = ?)
                  AND (? OR EXISTS (
                      SELECT 1 FROM sessions s WHERE s.session_id = ? AND s.run_id IS ?
                  ))
                """,
                (
                    now,
                    session_id,
                    owner,
                    continuation_id,
                    continuation_id,
                    expected_session is None,
                    session_id,
                    expected_session.run_id if expected_session is not None else None,
                ),
            )
            return cursor.rowcount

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
