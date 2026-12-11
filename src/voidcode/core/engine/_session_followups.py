"""Queued follow-ups and ask-binding helpers."""

from __future__ import annotations

from ...sdk._client_run_models import (
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    QueuedFollowup,
)
from ...sdk.provider import ImageAttachment
from ..execution import _Cursor, _Execution
from ..storage.store import EventDraft, SessionRecord
from ._lifecycle import CoreLifecycle
from .followup import ClaimedFollowup, FollowupSubmission
from .interactive_ask import AskBinding, AskOutcome, is_ask_binding_expired
from .turn_execution import CoreResult


class CoreSessionFollowups(CoreLifecycle):
    """Follow-up queue operations and ask-binding helpers."""

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        """List pending user follow-ups for one session in FIFO order."""
        self.ensure_open()
        self.session(session_id)
        rows = self.store.pending_followups(session_id)
        return FollowupListReceipt(
            session_id=session_id,
            revision_id=self.revision_id,
            followups=tuple(
                QueuedFollowup(
                    continuation_id=row.continuation_id,
                    prompt=row.prompt,
                    revision_id=row.revision_id,
                    created_at=row.created_at,
                    max_steps=row.max_steps,
                    image_count=row.image_count,
                )
                for row in rows
            ),
        )

    def withdraw_followup(
        self,
        session_id: str,
        continuation_id: str,
        *,
        expected_revision: str,
    ) -> FollowupWithdrawReceipt:
        """Withdraw one pending user follow-up before claim, bound to the displayed revision."""
        self.ensure_open()
        self._check_expected_revision(expected_revision)
        if not isinstance(continuation_id, str) or not continuation_id.strip() or "\0" in continuation_id:
            raise ValueError("continuation_id must be nonempty text without NUL")
        self.session(session_id)
        record = self.store.withdraw_pending_followup(
            session_id,
            continuation_id,
            expected_revision=expected_revision,
            revision_id=self.revision_id,
        )
        self.notify_commit()
        self._delegation.notify_child_state_changed()
        return FollowupWithdrawReceipt(
            session_id=session_id,
            continuation_id=record.continuation_id,
            revision_id=self.revision_id,
            prompt=record.prompt,
            max_steps=record.max_steps,
            image_count=record.image_count,
            withdrawn=True,
        )

    def record_followup_event(
        self,
        session_id: str,
        event: EventDraft,
        *,
        run_id: str | None = None,
    ) -> None:
        self.store.append_session_event_at_tip(
            session_id,
            revision_id=self.revision_id,
            event=event,
            run_id=run_id,
        )
        self.notify_commit()

    def queue_followup(
        self,
        session: SessionRecord,
        prompt: str,
        max_steps: int | None,
        *,
        images: tuple[ImageAttachment, ...] = (),
    ) -> CoreResult:
        return self._followup.queue_followup(
            session,
            FollowupSubmission(prompt=prompt, max_steps=max_steps, images=images),
        )

    def execute_claimed_followup(self, session_id: str, claim: ClaimedFollowup) -> CoreResult:
        return self._followup.execute_claimed_followup(session_id, claim)

    def claim_pending_followup(self, session_id: str) -> ClaimedFollowup | None:
        return self._followup.claim_pending_followup(session_id)

    def ask_binding(self, execution: _Execution, cursor: _Cursor) -> AskBinding:
        return self._interactive_ask.resolve_ask_binding(execution, cursor)

    def ask_binding_expired(self, binding: AskBinding) -> bool:
        return is_ask_binding_expired(binding, now_ms=self.now_ms())

    def adopt_ask_terminal(self, execution: _Execution, binding: AskBinding, outcome: AskOutcome) -> None:
        self._interactive_ask.adopt_ask_terminal(execution, binding, outcome)
