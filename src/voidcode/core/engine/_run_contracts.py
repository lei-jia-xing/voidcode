"""Contracts and pure decision helpers for the session run coordinator."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol

from ...sdk.hooks import StopCause, ToolPolicyDecision, ToolPolicyPhase
from ...sdk.observed_effects import Change
from ...sdk.provider import ImageAttachment, ProviderMessage
from ...sdk.services import BudgetExhaustion, ContinuationResult, PluginBudget
from ...sdk.tools import ToolCall, ToolDefinition, ToolResult
from ..cancellation import Cancellation
from ..child_contracts import ChildRunStatus
from ..events import EventType
from ..execution import ApprovalRequestPayload, RewriteStep, _Cursor, _Execution
from ..plugins import EffectiveTool
from ..storage.store import (
    CheckpointKind,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
)
from .commit_pipeline import CheckpointBinding, RootBudgetGrant
from .followup import ClaimedFollowup
from .governance import GateOutcome
from .interactive_ask import AskBinding, AskOutcome
from .turn_execution import CoreResult, TurnExecutionSnapshot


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


class RunCoordinatorHost(Protocol):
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

    @property
    def store(self) -> SqliteStore: ...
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
    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...
    def background_drain_pending(self, session_id: str) -> None: ...
    def background_abort_event(self, action_id: str) -> threading.Event | None: ...
    def background_stop_cause(self, action_id: str) -> StopCause | None: ...
    def background_reconcile_lost(self, session_id: str) -> None: ...

    def captured_child_root_id(self, session_id: str) -> str: ...
    def raw_birth_record(self, session_id: str) -> Mapping[str, object] | None: ...
    def notify_child_state_changed(self) -> None: ...
    def notify_requested(self, child_session: SessionRecord, events: Sequence[StoredEvent]) -> bool: ...
    def publish_child_terminal(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        run_id: str,
        status: ChildRunStatus,
        output: str | None,
        error: str | None,
        stop_cause: StopCause | None,
        label: str,
        notify: bool,
        deliver: bool,
        budget_exhaustion: BudgetExhaustion | None,
    ) -> None: ...
    def deliver_child_notice(self, parent_session_id: str, notice_id: str) -> None: ...
    def recover_unstarted_child_drivers(self) -> list[tuple[str, str]]: ...
    def recover_child_publications(self) -> list[tuple[str, str]]: ...
    def first_child_message(self, session_id: str) -> ContinuationRecord | None: ...

    def project_messages(
        self,
        execution: _Execution,
        *,
        model: str = "",
        tool_schema_characters: int = 0,
        allow_pending: bool = False,
    ) -> tuple[ProviderMessage, ...]: ...

    def report(
        self,
        execution: _Execution,
        call: ToolCall,
        result: ToolResult,
        *,
        interrupted: bool = False,
        staged_state: tuple[StagedStateUpdate, ...] = (),
        staged_events: tuple[EventDraft, ...] = (),
        staged_conts: tuple[StagedContinuationDraft, ...] = (),
        staged_cancels: tuple[StagedCancellation, ...] = (),
        staged_budget: PluginBudget | None | Literal["clear"] = None,
        staged_receipts: tuple[ObserverReceiptRecord, ...] = (),
        staged_wakeups: tuple[StagedWakeup, ...] = (),
        staged_wakeup_cancels: tuple[StagedWakeupCancel, ...] = (),
        budget_exhaustion: BudgetExhaustion | None = None,
        staged_observations: tuple[Change, ...] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        prefix_events: tuple[EventDraft, ...] = (),
        ask_answer_guard: str | None = None,
    ) -> None: ...
    def invoke(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        *,
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> CoreResult | None: ...
    def invoke_readonly_batch(
        self,
        execution: _Execution,
        calls: tuple[ToolCall, ...],
        bindings: tuple[EffectiveTool, ...],
    ) -> CoreResult | None: ...
    def interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None: ...
    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        completed_continuation_id: str | None = None,
        completed_continuation_status: ContinuationStatus = ContinuationStatus.COMPLETED,
        reserve_root: bool = False,
        root_budget_grant: RootBudgetGrant | tuple[str, int, str] | None = None,
        start_turn: bool = False,
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]: ...
    def drive(self, execution: _Execution) -> CoreResult: ...

    def ask_binding(self, execution: _Execution, cursor: _Cursor) -> AskBinding: ...
    def ask_binding_expired(self, binding: AskBinding) -> bool: ...
    def adopt_ask_terminal(self, execution: _Execution, binding: AskBinding, outcome: AskOutcome) -> None: ...

    def catalog_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def effective_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def session_read_only(self, session_id: str) -> bool: ...
    def visible_tools(self, execution: _Execution, snapshot: TurnExecutionSnapshot) -> tuple[ToolDefinition, ...]: ...
    def denial(self, call: ToolCall, definition: ToolDefinition, *, read_only: bool) -> str | None: ...
    def gate_denial(self, execution: _Execution, snapshot: TurnExecutionSnapshot, call: ToolCall, *, readonly: bool) -> str | None: ...
    def tool_policy_decision(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        definition: ToolDefinition,
        effective: EffectiveTool,
        *,
        restrictive: bool,
        phase: ToolPolicyPhase,
    ) -> tuple[str, ToolPolicyDecision] | None: ...
    def gate_decision(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        allow_rewrite: bool,
    ) -> GateOutcome: ...
