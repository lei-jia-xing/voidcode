"""Pure decisions, host/snapshot protocols, and shared staged helpers for tool execution."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from jsonschema.protocols import Validator

from ...sdk.hooks import StopCause
from ...sdk.observed_effects import MAX_OBSERVED_CHANGES
from ...sdk.services import PluginBudget
from ...sdk.tools import Change, ToolCall, ToolDefinition, ToolFailure, ToolResult
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import _Execution
from ..plugins import EffectiveTool, PluginRuntime
from ..plugins._contracts import FrozenStaged
from ..storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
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

if TYPE_CHECKING:
    from .turn_execution import CoreResult

MAX_MERGED_OBSERVATIONS = MAX_OBSERVED_CHANGES


def cancels_claimed(cancellation: StagedCancellation, claimed_id: str | None, claimed_owner: str | None) -> bool:
    """Whether one staged cancellation targets this claim under the claim's OWN owner."""
    if claimed_id is None or claimed_owner is None:
        return False
    return cancellation.owner == claimed_owner and (cancellation.continuation_id is None or cancellation.continuation_id == claimed_id)


class AskParkDecision(Enum):
    """Whether a new ask suspension may park in the current run."""

    PARK = "park"
    ALREADY_PARKED = "already_parked"
    UNATTENDED = "unattended"


@dataclass(frozen=True, slots=True)
class AskParkState:
    """Current ask binding and interaction mode relevant to a suspension."""

    ask_sequence: int | None
    ask_request_id: str | None
    interaction: Literal["interactive", "unattended"] | None


def decide_ask_park(state: AskParkState) -> AskParkDecision:
    """Decide whether this ask can park, preserving existing-park precedence."""
    if state.ask_sequence is not None or state.ask_request_id is not None:
        return AskParkDecision.ALREADY_PARKED
    if state.interaction == "unattended":
        return AskParkDecision.UNATTENDED
    return AskParkDecision.PARK


class CancelledToolDecision(Enum):
    """Whether a cancelled tool result is reported before the run stops."""

    REPORT_FAILURE_BEFORE_STOP = "report_failure_before_stop"
    STOP_WITHOUT_REPORT = "stop_without_report"


def decide_cancelled_tool_result(result: ToolResult) -> CancelledToolDecision:
    """Preserve only a tool failure carrying its own execution-stop observation."""
    if isinstance(result, ToolFailure) and result.execution is not None:
        return CancelledToolDecision.REPORT_FAILURE_BEFORE_STOP
    return CancelledToolDecision.STOP_WITHOUT_REPORT


class ToolExecutionSnapshot(Protocol):
    """Snapshot capability surface needed during tool dispatch and invocation."""

    @property
    def revision_id(self) -> str: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...

    @property
    def native_tools(self) -> Mapping[str, ToolDefinition]: ...

    @property
    def tools(self) -> tuple[ToolDefinition, ...]: ...

    def definition_of(self, name: str) -> ToolDefinition | None: ...

    def validator_of(self, name: str) -> Validator | None: ...

    def owner_of(self, tool_name: str) -> str: ...


class ToolExecutionHost(Protocol):
    """Host requirements for invoking tools, reporting results, and settling batches."""

    @property
    def workspace(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def store(self) -> SqliteStore: ...

    @property
    def default_abort(self) -> Cancellation: ...

    def dispatch(self, description: str) -> AbstractContextManager[ToolExecutionSnapshot]: ...

    def active_abort(self, session_id: str) -> Cancellation | None: ...

    def session_read_only(self, session_id: str) -> bool: ...

    def catalog_tool(self, execution: _Execution, snapshot: ToolExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def effective_tool(self, execution: _Execution, snapshot: ToolExecutionSnapshot, name: str) -> EffectiveTool | None: ...
    def visible_tools(self, execution: _Execution, snapshot: ToolExecutionSnapshot) -> Sequence[ToolDefinition]: ...

    def post_tool_hooks(
        self,
        execution: _Execution,
        snapshot: ToolExecutionSnapshot,
        call: ToolCall,
        result: ToolResult,
    ) -> ToolResult: ...

    def bound_target(self, execution: _Execution, call: ToolCall) -> str | None: ...

    def prepare_report(self, result: ToolResult) -> tuple[ToolResult, int, bool]: ...

    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind,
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

    def stop(
        self,
        execution: _Execution,
        reason: str,
        *,
        stop_cause: StopCause,
    ) -> CoreResult: ...

    def result(
        self,
        execution: _Execution,
        *,
        pending_composition: Mapping[str, object] | None = None,
        pending_ask: Mapping[str, object] | None = None,
    ) -> CoreResult: ...


def merge_result_changes(result: ToolResult, staged_observations: tuple[Change, ...]) -> ToolResult:
    """Merge runtime-observed host changes into ``result.changes`` idempotently."""
    if not staged_observations:
        return result
    seen = {(item.path, item.operation, item.old_path) for item in result.changes}
    extra: list[Change] = []
    for observed in staged_observations:
        key = (observed.path, observed.operation, observed.old_path)
        if key in seen:
            continue
        seen.add(key)
        extra.append(Change(path=observed.path, operation=observed.operation, old_path=observed.old_path))
        if len(extra) >= MAX_MERGED_OBSERVATIONS:
            break
    if not extra:
        return result
    return replace(result, changes=(*result.changes, *extra))


def staged_budget_updates(
    staged_budget: PluginBudget | None | Literal["clear"],
    *,
    default_owner: str,
) -> tuple[StagedBudgetUpdate, ...]:
    """Translate staged clear/set budget mutations into durable update drafts."""
    if staged_budget == "clear":
        return (StagedBudgetUpdate(owner=default_owner, action="clear"),)
    if isinstance(staged_budget, PluginBudget):
        return (StagedBudgetUpdate(owner=staged_budget.owner, action="set", budget=staged_budget),)
    return ()


def effective_workspace(execution: _Execution, host_workspace: Path) -> tuple[Path, Path | None]:
    """Resolve an isolated child's workspace override when recorded at birth."""
    if execution.events and execution.events[0].event_type == EventType.CHILD_RESERVED:
        override = execution.events[0].payload.get("workspace_override")
        if isinstance(override, str) and override:
            path = Path(override)
            return path, path
    return host_workspace, None


def staged_failure_kwargs(staged: FrozenStaged) -> dict[str, object]:
    """Shared unpacked staged side effects when a suspended tool terminates in failure."""
    return {
        "staged_state": staged.staged_state,
        "staged_events": staged.staged_events,
        "staged_conts": staged.staged_continuations,
        "staged_cancels": staged.staged_cancellations,
        "staged_budget": staged.staged_budget,
        "staged_receipts": staged.staged_observer_receipts,
        "staged_wakeups": staged.staged_wakeups,
        "staged_wakeup_cancels": staged.staged_wakeup_cancels,
        "staged_observations": staged.staged_observations,
    }
