"""Contracts and pure decision helpers for the session run coordinator."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from ...sdk.hooks import StopCause
from ...sdk.provider import ImageAttachment
from ...sdk.services import ContinuationResult
from ..cancellation import Cancellation
from ..commit_pipeline import CommitPipeline
from ..events import EventType
from ..execution import ApprovalRequestPayload, _Cursor, _Execution
from ..plugins import EffectiveTool
from ..storage.store import (
    ContinuationRecord,
    SessionRecord,
    StoredEvent,
)
from ._resume_settlement import ResumeSettlementHost
from .followup import ClaimedFollowup
from .interactive_ask import AskBinding, AskOutcome
from .turn_execution import CoreResult, TurnExecutionSnapshot

if TYPE_CHECKING:
    from ..context_projection import ContextProjector
    from .governance import ToolGovernance
    from .tool_execution import ToolExecutionManager
    from .turn_execution import TurnDriver


def _reserved_cancelled(events: list[StoredEvent]) -> bool:
    """Whether a cancel claimed this child before its first run ever started.

    A reserved child that never ran holds an owner-cancel interruption and no user
    message at all. Any user message proves a real run began, so a late driver must
    not mistake ordinary history for a pre-run cancellation.
    """
    cancelled = False
    for event in events:
        if event.event_type == EventType.USER_MESSAGE:
            return False
        if event.event_type == EventType.RUN_INTERRUPTED and event.payload.get("stop_cause") == "owner_cancel":
            cancelled = True
    return cancelled


def _resume_interrupts_batch(cursor: _Cursor, replay_policy_never: bool) -> bool:
    return cursor.abandon_batch or (cursor.intent_sequence is not None and replay_policy_never)


class ResumedApprovalOutcomeKind(Enum):
    """Execution action chosen for a resumed approval gate."""

    FAILURE = "failure"
    INVOKE = "invoke"


@dataclass(frozen=True, slots=True)
class ResumedApprovalDecision:
    """Pure decision outcome for resuming an approval-parked tool call."""

    kind: ResumedApprovalOutcomeKind
    failure_message: str | None = None


def approval_binding_changed(approval: ApprovalRequestPayload, effective: EffectiveTool) -> bool:
    """Whether the active tool definition or target differs from what was approved."""
    return bool(
        (approval.definition_digest and approval.definition_digest != effective.digest)
        or (approval.target_id and approval.target_id != effective.target_id)
    )


def decide_resumed_approval(
    *,
    decision: Literal["allow", "deny"],
    reason: str | None,
    binding_changed: bool,
    in_visible_scope: bool,
    static_denial: str | None,
    gate_denial: str | None,
) -> ResumedApprovalDecision:
    """Select the post-approval action without performing I/O or governance side effects."""
    if decision == "deny":
        message = f"user denied this invocation: {reason}" if reason else "user denied this invocation"
        return ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, message)
    if binding_changed:
        return ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "approved tool binding changed before dispatch")
    if not in_visible_scope:
        return ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "tool is outside the current or captured origin scope")
    denial = static_denial or gate_denial
    if denial:
        return ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, denial)
    return ResumedApprovalDecision(ResumedApprovalOutcomeKind.INVOKE)


class RunCoordinatorHost(ResumeSettlementHost, Protocol):
    @property
    def context_projection(self) -> ContextProjector: ...

    @property
    def governance(self) -> ToolGovernance: ...

    @property
    def tool_execution(self) -> ToolExecutionManager: ...

    @property
    def turn_driver(self) -> TurnDriver: ...

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def revision_id(self) -> str: ...
    @property
    def auto_drain(self) -> bool: ...
    @property
    def workspace(self) -> Path: ...
    @property
    def closed(self) -> bool: ...
    @property
    def snapshot(self) -> TurnExecutionSnapshot: ...

    def ensure_open(self) -> None: ...
    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...
    @property
    def default_abort(self) -> Cancellation: ...
    def register_run(self, session_id: str, run_id: str, abort: Cancellation) -> None: ...
    def unregister_run(self, session_id: str) -> None: ...
    def has_abort(self, session_id: str) -> bool: ...

    def create_session_row(self, session_id: str) -> SessionRecord: ...

    def admits_fresh_work(self, session: SessionRecord) -> bool: ...
    def check_session(self, session: SessionRecord) -> None: ...
    def queue_followup(
        self,
        session: SessionRecord,
        prompt: str,
        max_steps: int | None,
        *,
        images: tuple[ImageAttachment, ...] = (),
    ) -> CoreResult: ...
    def execute_claimed_followup(self, session_id: str, claim: ClaimedFollowup) -> CoreResult: ...
    def claim_pending_followup(self, session_id: str) -> ClaimedFollowup | None: ...
    def drain_continuations(
        self,
        session_id: str,
        *,
        limit: int = 32,
        continuation_id: str | None = None,
        _automatic: bool = False,
    ) -> tuple[ContinuationResult, ...]: ...
    def background_abort_event(self, action_id: str) -> threading.Event | None: ...
    def background_stop_cause(self, action_id: str) -> StopCause | None: ...
    def background_reconcile_lost(self, session_id: str, *, events: Sequence[StoredEvent] | None = None) -> bool: ...

    def captured_child_root_id(self, session_id: str) -> str: ...
    def raw_birth_record(self, session_id: str) -> Mapping[str, object] | None: ...
    def recover_unstarted_child_drivers(self) -> list[tuple[str, str]]: ...
    def recover_child_publications(self) -> list[tuple[str, str]]: ...
    def first_child_message(self, session_id: str) -> ContinuationRecord | None: ...

    def ask_binding(self, execution: _Execution, cursor: _Cursor) -> AskBinding: ...
    def ask_binding_expired(self, binding: AskBinding) -> bool: ...
    def adopt_ask_terminal(self, execution: _Execution, binding: AskBinding, outcome: AskOutcome) -> None: ...

    def session_read_only(self, session_id: str) -> bool: ...
