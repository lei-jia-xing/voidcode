"""Turn execution contracts: results, host protocols, and shared driver state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

from jsonschema.protocols import Validator

from ...sdk.hooks import StopCause, ToolPolicyDecision, ToolPolicyPhase
from ...sdk.json_values import json_wire_object
from ...sdk.observed_effects import Change
from ...sdk.provider import ProviderMessage
from ...sdk.services import BudgetExhaustion, PluginBudget, SessionUsageReport
from ...sdk.tools import ToolCall, ToolDefinition, ToolResult
from ..activation import Admission, ExecutionConfig
from ..cancellation import Cancellation
from ..execution import RewriteStep, _Execution
from ..plugins import EffectiveTool, PluginRuntime
from ..storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SessionOverlayRecord,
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
from .governance import GateOutcome

MODEL_CONFIGURATION_GUIDANCE = "no model configured or registered"

type CoreRunStatus = SessionStatus | Literal["queued"]


@dataclass(frozen=True, slots=True)
class CoreResult:
    session_id: str
    run_id: str
    revision_id: str
    status: CoreRunStatus
    output: str | None = None
    error: str | None = None
    pending_approval: Mapping[str, object] | None = None
    pending_composition: Mapping[str, object] | None = None
    pending_ask: Mapping[str, object] | None = None
    stop_cause: StopCause | None = None
    budget_exhaustion: BudgetExhaustion | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "revision_id": self.revision_id,
            "status": self.status.value if isinstance(self.status, SessionStatus) else self.status,
            "output": self.output,
            "error": self.error,
            "pending_approval": None if self.pending_approval is None else json_wire_object(self.pending_approval),
        }
        if self.pending_composition is not None:
            payload["pending_composition"] = json_wire_object(self.pending_composition)
        if self.pending_ask is not None:
            payload["pending_ask"] = json_wire_object(self.pending_ask)
        if self.stop_cause is not None:
            payload["stop_cause"] = self.stop_cause
        if self.budget_exhaustion is not None:
            payload["budget_exhaustion"] = asdict(self.budget_exhaustion)
        return payload


class TurnExecutionSnapshot(Protocol):
    @property
    def revision_id(self) -> str: ...
    @property
    def config(self) -> ExecutionConfig: ...
    @property
    def admission(self) -> Admission | None: ...
    @property
    def plugin_runtime(self) -> PluginRuntime: ...
    @property
    def native_tools(self) -> Mapping[str, ToolDefinition]: ...
    @property
    def tools(self) -> tuple[ToolDefinition, ...]: ...
    def definition_of(self, name: str) -> ToolDefinition | None: ...
    def validator_of(self, name: str) -> Validator | None: ...
    def owner_of(self, tool_name: str) -> str: ...


class TurnExecutionHost(Protocol):
    @property
    def revision_id(self) -> str: ...
    @property
    def default_abort(self) -> Cancellation: ...
    def active_abort(self, session_id: str) -> Cancellation | None: ...
    @property
    def snapshot(self) -> TurnExecutionSnapshot: ...
    def now_ms(self) -> int: ...

    def dispatch(self, description: str) -> AbstractContextManager[TurnExecutionSnapshot]: ...
    def validate_model_target(self, model: str, *, snapshot: TurnExecutionSnapshot | None = None) -> tuple[str, str]: ...
    def session_overlay_records(self, session_id: str) -> tuple[SessionOverlayRecord, ...]: ...
    def session_read_only(self, session_id: str) -> bool: ...
    def catalog_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def effective_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def visible_tools(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        *,
        refresh: bool = False,
    ) -> tuple[ToolDefinition, ...]: ...
    def denial(self, call: ToolCall, definition: ToolDefinition, *, read_only: bool) -> str | None: ...
    def gate_denial(self, execution: _Execution, snapshot: TurnExecutionSnapshot, call: ToolCall, *, readonly: bool) -> str | None: ...
    def gate_decision(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        allow_rewrite: bool,
    ) -> GateOutcome: ...
    def needs_approval(self, definition: ToolDefinition) -> bool: ...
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
    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool: ...
    def prepare_activation_target(self) -> tuple[str, Admission]: ...
    def pending_activation_request(self, execution: _Execution) -> Mapping[str, object] | None: ...
    def stage_queued_activation_requests(self, execution: _Execution) -> None: ...
    def activate(self, *, session_id: str, source: str, request_id: str, target_revision_id: str) -> Mapping[str, object]: ...
    def session_budgets(self, session_id: str) -> Sequence[PluginBudget]: ...
    def get_session_usage(
        self,
        session_id: str,
        *,
        since_sequence: int | None = None,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport: ...
    def cancel_pending_continuations(self, session_id: str, reason: str) -> None: ...
    def merge_child_messages(self, execution: _Execution) -> None: ...
    def unresolved_parent_awaits(self, parent_session_id: str) -> tuple[tuple[str, str, str], ...]: ...
    def lifecycle_events(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        kind: Literal["session_start", "session_end"],
        *,
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
    ) -> tuple[EventDraft, ...]: ...
    def project_messages(
        self,
        execution: _Execution,
        *,
        model: str,
        tool_schema_characters: int,
        allow_pending: bool = False,
    ) -> tuple[ProviderMessage, ...]: ...
    def settle_unsettled_dispatches(self, execution: _Execution) -> None: ...
    def report_provider_progress(
        self,
        session_id: str,
        *,
        run_id: str,
        dispatch_id: str,
        dispatch_sequence: int,
        channel: str,
        text_delta: str | None,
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
    def measured_run_elapsed_fields(self, execution: _Execution, *, now_ms: int) -> dict[str, int]: ...
    @property
    def store(self) -> SqliteStore: ...
