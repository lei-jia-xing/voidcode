"""Abstract engine mixin contract declarations inherited by CoreLifecycle and Core mixins."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    pass

from ...sdk.client import BudgetExhaustion
from ...sdk.hooks import StopCause
from ...sdk.provider import ProviderAbortSignal
from ...sdk.services import (
    CancelSubtreeReceipt,
    ChildOutcome,
    ChildSendReceipt,
    DescendantNode,
    PluginBudget,
    SessionUsageReport,
    StructuredModelResult,
)
from ...sdk.tools import ToolCall
from ...sdk.trace import SessionTraceReport
from .._snapshot_contracts import ToolVisibilitySnapshot
from ..child_contracts import ChildRunStatus, ChildSpawnRequest
from ..execution import _Execution
from ..plugins import LeaseContext, PluginRuntime, PluginSource
from ..sandbox import SandboxBackend
from ..storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SessionRecord,
    SessionStatus,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedConfirmation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
)
from .commit_pipeline import CheckpointBinding, RootBudgetGrant


class _LifecycleContracts(ABC):
    """Abstract collaborator surface implemented across specialized Core engine mixins."""

    @abstractmethod
    def session(self, session_id: str) -> SessionRecord: ...

    @abstractmethod
    def _create_session_row(self, session_id: str) -> SessionRecord: ...

    @abstractmethod
    def _get_session_usage(
        self, session_id: str, since_sequence: int = 0, until_sequence: int | None = None, *, session: SessionRecord | None = None
    ) -> SessionUsageReport: ...

    @abstractmethod
    def _get_owner_budget(self, session_id: str, owner: str) -> PluginBudget | None: ...

    @abstractmethod
    def _spawn_child_callback(self, request: ChildSpawnRequest) -> str: ...

    @abstractmethod
    def join_child(self, parent_session_id: str, child_id: str, *, timeout_seconds: float = 300.0) -> ChildOutcome: ...

    @abstractmethod
    def send_child(
        self,
        parent_session_id: str,
        child_id: str,
        prompt: str,
        *,
        label: str = "",
        notify_on_completion: bool = True,
        admission_guard: Callable[[], bool] | None = None,
    ) -> ChildSendReceipt: ...

    @abstractmethod
    def cancel_child(self, parent_session_id: str, child_id: str, reason: str = "owner cancellation") -> bool: ...

    @abstractmethod
    def list_descendants(self, session_id: str) -> tuple[DescendantNode, ...]: ...

    @abstractmethod
    def cancel_descendant_subtree(
        self, bound_session_id: str, target_session_id: str, *, expected_run_id: str | None, reason: str = "owner cancellation"
    ) -> CancelSubtreeReceipt: ...

    @abstractmethod
    def notify_requested(self, child_session: SessionRecord, events: Sequence[StoredEvent]) -> bool: ...

    @abstractmethod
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

    @abstractmethod
    def deliver_child_notice(self, parent_session_id: str, notice_id: str) -> None: ...

    @abstractmethod
    def notify_child_state_changed(self) -> None: ...

    @abstractmethod
    def cancel_background_action(self, session_id: str, owner: str, action_id: str, reason: str = "owner cancellation") -> bool: ...

    @abstractmethod
    def drain_background_pending(self, session_id: str) -> None: ...

    @abstractmethod
    def drive_pending(self, session_id: str, *, limit: int = 32) -> None: ...

    @abstractmethod
    def _commit_tool_wait_events(
        self,
        session_id: str,
        expected_session: SessionRecord,
        events: Sequence[EventDraft],
        *,
        status: SessionStatus | str | None = None,
        checkpoint_kind: CheckpointKind | str | None = None,
        checkpoint_payload: Mapping[str, object] | None = None,
        run_id: str | None = None,
    ) -> None: ...

    @abstractmethod
    def governed_model_query(
        self,
        session_id: str,
        prompt: str,
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
        owner: str | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> str: ...

    @abstractmethod
    def governed_model_query_structured(
        self,
        session_id: str,
        prompt: str,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
        owner: str | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> StructuredModelResult: ...

    @abstractmethod
    def _report_progress(self, lease: LeaseContext, payload: Mapping[str, object]) -> None: ...

    @abstractmethod
    def commit_public_staged(
        self,
        session_id: str,
        *,
        events: Sequence[EventDraft],
        run_id: str | None = None,
        status: SessionStatus | None = None,
        revision_id: str | None = None,
        checkpoint_kind: CheckpointKind | None = None,
        checkpoint_payload: Mapping[str, object] | None = None,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        staged_confirmations: Sequence[StagedConfirmation] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord: ...

    @abstractmethod
    def _commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        start_turn: bool = False,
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
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]: ...

    @abstractmethod
    def _interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None: ...

    @staticmethod
    @abstractmethod
    def measured_run_elapsed_fields(execution: _Execution) -> dict[str, int]: ...

    @abstractmethod
    def visible_tool_names_for_session(self, session_id: str, snapshot: ToolVisibilitySnapshot) -> tuple[str, ...]: ...

    @abstractmethod
    def session_read_only(self, session_id: str) -> bool: ...

    @abstractmethod
    def _wakeup_loop(self) -> None: ...

    @abstractmethod
    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    @abstractmethod
    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    @abstractmethod
    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...

    @abstractmethod
    def show(self, session_id: str, *, events: bool = False) -> dict[str, object]: ...

    @abstractmethod
    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport: ...

    @abstractmethod
    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport: ...

    @abstractmethod
    def capture_root_authorization(self, session: SessionRecord) -> tuple[str, int | None]: ...

    @abstractmethod
    def _build_runtime(self, sources: tuple[PluginSource, ...], *, revision_id: str, sandbox_backend: SandboxBackend | None) -> PluginRuntime: ...

    @abstractmethod
    def _bound_target(self, execution: _Execution, call: ToolCall) -> str | None: ...

    @abstractmethod
    def activate(self, *, session_id: str, source: str, request_id: str = "", target_revision_id: str = "") -> dict[str, object]: ...
