"""Claim and settle the background actions committed by tool suspension."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.sdk.json_values import canonical_json

from ._database import _ConnectionStore
from ._rows import _decode_background_action
from ._values import BackgroundActionRecord, ContinuationStatus, StoreConflict


class _BackgroundActionsMixin(_ConnectionStore):
    def claim_background_action(self, *, workspace: str, claim_identity: Mapping[str, object]) -> BackgroundActionRecord | None:
        """Claim ONE pending background action of this workspace; its driver runs it, not a model turn.

        The `claim_identity` records who holds the claim in the claim column; the
        action payload itself is never rewritten by the claim.
        """
        with self._lock:
            self._check_open()
            with self._atomic():
                row = self._connection.execute(
                    """
                    SELECT action_id, owner, session_id, revision_id, idempotency_key, root_id,
                           root_action_budget, status, payload_json, authority_json, claim_json, error,
                           created_at, updated_at
                    FROM background_actions
                    WHERE status = 'pending'
                      AND session_id IN (SELECT session_id FROM sessions WHERE workspace = ? AND archived_at IS NULL)
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (workspace,),
                ).fetchone()
                if row is None:
                    return None
                now = self._clock.now_ms()
                action = _decode_background_action(row, status=ContinuationStatus.CLAIMED)
                budget_row = self._connection.execute("SELECT budget FROM root_budgets WHERE root_id = ?", (action.root_id,)).fetchone()
                if action.root_action_budget is None:
                    if budget_row is not None:
                        raise StoreConflict(f"background action {action.action_id!r} captured an uncapped root with a finite budget row")
                elif budget_row is None or budget_row[0] < action.root_action_budget:
                    raise StoreConflict(f"background action {action.action_id!r} lost its captured finite root authorization")
                claimed = self._connection.execute(
                    """
                    UPDATE background_actions SET status = 'claimed', claim_json = ?, updated_at = ?
                    WHERE action_id = ? AND status = 'pending'
                    """,
                    (canonical_json(claim_identity), now, action.action_id),
                )
                if claimed.rowcount == 0:
                    raise StoreConflict(f"background action {action.action_id!r} was claimed concurrently")
                return action

    def complete_background_action(self, action_id: str, *, status: ContinuationStatus, error: str | None = None) -> None:
        """Settle a pending or claimed background action into its terminal state.

        A failed settle records the driver's error in the error column, leaving the
        owner's action payload byte-identical: business payloads are arbitrary JSON
        and must never be rewritten or misread as execution errors.
        """
        with self._lock:
            self._check_open()
            if status not in (ContinuationStatus.COMPLETED, ContinuationStatus.FAILED, ContinuationStatus.CANCELLED):
                raise ValueError(f"background action completion must be terminal, got {status.value!r}")
            cursor = self._connection.execute(
                """
                UPDATE background_actions SET status = ?, updated_at = ?, error = ?
                WHERE action_id = ? AND status IN ('pending', 'claimed')
                """,
                (status.value, self._clock.now_ms(), error if status is ContinuationStatus.FAILED else None, action_id),
            )
            if cursor.rowcount == 0:
                raise StoreConflict(f"background action {action_id!r} is not settleable")

    def background_action(self, action_id: str) -> BackgroundActionRecord | None:
        """One background action row by id, or None when absent."""
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                """
                SELECT action_id, owner, session_id, revision_id, idempotency_key, root_id,
                       root_action_budget, status, payload_json, authority_json, claim_json, error,
                       created_at, updated_at
                FROM background_actions
                WHERE action_id = ?
                """,
                (action_id,),
            ).fetchone()
            if row is None:
                return None
            return _decode_background_action(row)

    def pending_background_actions(self, session_id: str) -> tuple[BackgroundActionRecord, ...]:
        """Every pending or claimed background action of one session, oldest first."""
        with self._lock:
            self._check_open()
            rows = self._connection.execute(
                """
                SELECT action_id, owner, session_id, revision_id, idempotency_key, root_id,
                       root_action_budget, status, payload_json, authority_json, claim_json, error,
                       created_at, updated_at
                FROM background_actions
                WHERE session_id = ? AND status IN ('pending', 'claimed')
                ORDER BY created_at ASC
                LIMIT 64
                """,
                (session_id,),
            ).fetchall()
            return tuple(_decode_background_action(row) for row in rows)
