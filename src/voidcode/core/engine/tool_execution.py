"""Tool execution and suspension domain.

Houses:
- Invoking tools through plugin runtime leases and snapshot dispatch
- Native tool interception (e.g. core reload activation requests)
- Handling tool suspensions (interactive ask parks)
- Building observation and coverage metadata into tool completion reports
- Batch interruption settlement with unconfirmed stop markers
"""

from __future__ import annotations

import concurrent.futures
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from contextvars import Context, copy_context
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from jsonschema.protocols import Validator

from ...sdk.ask import AskRequest, AskRequestDraft
from ...sdk.codec import decode_provider_result, encode_tool_call, encode_tool_result
from ...sdk.foreground import CompositionDraft
from ...sdk.hooks import StopCause
from ...sdk.invocation import ToolContext
from ...sdk.json_values import json_wire_object
from ...sdk.observed_effects import MAX_OBSERVED_CHANGES
from ...sdk.services import BudgetExhaustion, PluginBudget
from ...sdk.suspend import SuspendPark
from ...sdk.tools import (
    Change,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    UnconfirmedStop,
)
from ..activation_coordinator import ActivationFenced
from ..cancellation import Cancellation
from ..coverage import _target_paths, canonical_path
from ..events import EventType
from ..execution import _Execution, committed_event, pending_tool_call, wire_object
from ..log_context import bind_log_context
from ..plugins import EffectiveTool, PluginRuntime, ToolInvocationOutcome, ToolSuspension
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
    canonical_json,
)
from ._arguments import ReloadToolArgs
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


def _merge_result_changes(result: ToolResult, staged_observations: tuple[Change, ...]) -> ToolResult:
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


class ToolExecutionManager:
    """Manages tool execution, suspensions, result reporting, and batch interruption."""

    def __init__(self, host: ToolExecutionHost) -> None:
        self._host = host

    def _effective_workspace(self, execution: _Execution) -> tuple[Path, Path | None]:
        """Resolve an isolated child's workspace override when recorded at birth."""
        if execution.events and execution.events[0].event_type == EventType.CHILD_RESERVED:
            override = execution.events[0].payload.get("workspace_override")
            if isinstance(override, str) and override:
                path = Path(override)
                return path, path
        return self._host.workspace, None

    def _commit_tool_intent(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        invocation_id: str,
    ) -> None:
        """Persist the core tool-intent record before invoking or reporting a tool."""
        cursor = execution.cursor
        self._host.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            EventDraft(
                EventType.TOOL_INTENT,
                "core",
                "plugin" if cursor.deferred_sequence is not None else "model",
                {
                    "invocation_id": invocation_id,
                    "batch_sequence": cursor.deferred_sequence or cursor.batch_sequence,
                    "call": encode_tool_call(call),
                    "owner": effective.owner,
                    "effects": sorted(effect.value for effect in effective.definition.effects),
                    "semantics": [],
                    "replay_policy": effective.definition.effective_replay_policy,
                    "icon": {"glyph": effective.definition.icon.glyph} if effective.definition.icon is not None else None,
                    "definition_digest": effective.digest,
                    "target_id": effective.target_id,
                    "logical_turn": execution.cursor.logical_turn,
                    "depth": cursor.deferred_depth,
                },
            ),
            checkpoint_bindings=(("intent_sequence", EventType.TOOL_INTENT),),
        )

    def invoke(self, execution: _Execution, call: ToolCall, effective: EffectiveTool) -> CoreResult | None:
        """Invoke one pinned tool binding inside a snapshot dispatch."""
        with self._host.dispatch(f"tool:{call.tool_name}") as snapshot:
            cursor = execution.cursor
            session_abort = self._host.active_abort(execution.session.session_id)
            effective_abort = session_abort or self._host.default_abort
            if effective_abort.cancelled:
                reason = effective_abort.reason or "cancelled"
                return self._host.stop(execution, reason, stop_cause=effective_abort.stop_cause or "user_stop")
            if cursor.intent_sequence is None:
                invocation_id = uuid4().hex
                self._commit_tool_intent(execution, call, effective, invocation_id)
            else:
                intent = committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT)
                invocation_id = str(intent.payload["invocation_id"])

            if call.tool_name in snapshot.native_tools:
                args = ReloadToolArgs.model_validate(wire_object(call.arguments, "tool arguments"))
                request_id = uuid4().hex
                target = str(self._host.bound_target(execution, call) or "")
                result: ToolResult = ToolSuccess(
                    call.tool_name,
                    TextOutput("activation request recorded; it is applied after this tool batch finishes"),
                )
                self.report(
                    execution,
                    call,
                    result,
                    staged_events=(
                        EventDraft(
                            EventType.ACTIVATION_REQUESTED,
                            "core",
                            "model",
                            {
                                "request_id": request_id,
                                "source": "model",
                                "run_id": execution.run_id,
                                "logical_turn": execution.cursor.logical_turn,
                                "reason": args.reason or "",
                                "target_revision_id": target,
                            },
                        ),
                    ),
                )
                return None
            current_readonly = self._host.session_read_only(execution.session.session_id)
            origin_readonly = current_readonly or cursor.deferred_origin_readonly is True
            origin_visible_tools = tuple(tool.name for tool in self._host.visible_tools(execution, snapshot))
            effective_workspace, workspace_override = self._effective_workspace(execution)
            context = ToolContext(
                workspace=effective_workspace,
                session_id=execution.session.session_id,
                run_id=execution.run_id,
                invocation_id=invocation_id,
                revision_id=snapshot.revision_id,
                actor="plugin" if cursor.deferred_sequence is not None else "model",
                logical_turn=execution.cursor.logical_turn,
                abort_signal=effective_abort,
                invocation_depth=cursor.deferred_depth,
                root_action_id=cursor.root_id or None,
                initial_root_budget=cursor.initial_root_budget,
                origin_visible_tools=origin_visible_tools,
                origin_readonly=origin_readonly,
                background_action_id=cursor.deferred_action_id,
            )
            t0 = time.monotonic()
            try:
                if effective.tool is None:
                    raise ValueError("effective tool has no plugin runtime binding")
                with bind_log_context(
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    revision_id=snapshot.revision_id,
                    invocation_id=invocation_id,
                ):
                    outcome = snapshot.plugin_runtime.invoke_resolved(
                        call,
                        tool=effective.tool,
                        owner=effective.owner,
                        definition=effective.definition,
                        context=context,
                        readonly=origin_readonly,
                        workspace_override=workspace_override,
                    )
                elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
                result = outcome.result
                staged_state = outcome.staged_state
                staged_events = outcome.staged_events
                staged_conts = outcome.staged_continuations
                staged_cancels = outcome.staged_cancellations
                staged_receipts = outcome.staged_observer_receipts
                staged_budget = outcome.staged_budget
                staged_wakeups = outcome.staged_wakeups
                staged_wakeup_cancels = outcome.staged_wakeup_cancels
                staged_observations = outcome.staged_observations
                child_pub = None if isinstance(result, ToolFailure) else outcome.child_publication
            except ToolSuspension as suspension:
                return self.park_suspended_tool(
                    execution,
                    call,
                    effective,
                    suspension,
                    effective_abort,
                    origin_visible_tools=origin_visible_tools,
                    origin_readonly=origin_readonly,
                )
            except ActivationFenced as exc:
                if effective_abort.cancelled:
                    return self._host.stop(execution, str(exc), stop_cause=effective_abort.stop_cause or "user_stop")
                return self._host.stop(execution, str(exc), stop_cause="error")
            except Exception as exc:
                elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
                result = ToolFailure(call.tool_name, f"tool failed: {type(exc).__name__}: {exc}")
                staged_state = ()
                staged_events = ()
                staged_conts = ()
                staged_cancels = ()
                staged_budget = None
                staged_receipts = ()
                staged_wakeups = ()
                staged_wakeup_cancels = ()
                staged_observations = ()
                child_pub = None

            if result.tool_name != call.tool_name:
                return self._host.stop(execution, "tool result identity differs from the dispatched native call", stop_cause="error")

            if effective_abort.cancelled:
                stop_cause = effective_abort.stop_cause or "user_stop"
                if decide_cancelled_tool_result(result) is CancelledToolDecision.REPORT_FAILURE_BEFORE_STOP:
                    # The tool observed its own stop (for example after the request may have
                    # reached an external system): preserve that verdict and its staged work
                    # instead of discarding both and fabricating a generic cancellation.
                    execution.cursor.stop_cause = stop_cause
                    result = _merge_result_changes(result, staged_observations)
                    self.report(
                        execution,
                        call,
                        result,
                        interrupted=True,
                        staged_state=staged_state,
                        staged_events=staged_events,
                        staged_conts=staged_conts,
                        staged_cancels=staged_cancels,
                        staged_budget=staged_budget,
                        staged_receipts=staged_receipts,
                        staged_wakeups=staged_wakeups,
                        staged_wakeup_cancels=staged_wakeup_cancels,
                        elapsed_ms=elapsed_ms,
                    )
                return self._host.stop(execution, "tool invocation was cancelled", stop_cause=stop_cause)

            result = _merge_result_changes(result, staged_observations)
            result = self._host.post_tool_hooks(execution, snapshot, call, result)

            if child_pub is not None and not isinstance(result, ToolFailure):
                pub_payload: dict[str, object] = {
                    "output": child_pub.output,
                    "finish_run": child_pub.finish_run,
                }
                if child_pub.data is not None:
                    pub_payload["data"] = json_wire_object(child_pub.data)
                staged_events = (*staged_events, EventDraft(EventType.CHILD_YIELDED, "plugin", "plugin", pub_payload))

            self.report(
                execution,
                call,
                result,
                staged_state=staged_state,
                staged_events=staged_events,
                staged_conts=staged_conts,
                staged_cancels=staged_cancels,
                staged_budget=staged_budget,
                staged_receipts=staged_receipts,
                staged_wakeups=staged_wakeups,
                staged_wakeup_cancels=staged_wakeup_cancels,
                elapsed_ms=elapsed_ms,
            )
            if child_pub is not None and child_pub.finish_run and not isinstance(result, ToolFailure):
                execution.cursor.abandon_batch = True
                while execution.cursor.batch_sequence is not None and execution.cursor.deferred_sequence is None:
                    _, rem_call = pending_tool_call(execution)
                    rem_effective = self._host.catalog_tool(execution, snapshot, rem_call.tool_name)
                    if rem_effective is not None:
                        self._commit_tool_intent(execution, rem_call, rem_effective, uuid4().hex)
                    self.report(
                        execution,
                        rem_call,
                        ToolFailure(rem_call.tool_name, "not executed: child run completed by accepted publication"),
                    )
                execution.accepted_yield_output = child_pub.output
                return None
            claim_id = execution.cursor.continuation_id
            claim_owner = self._host.store.continuation_owner(claim_id) if claim_id is not None else None
            if any(cancels_claimed(cancellation, claim_id, claim_owner) for cancellation in staged_cancels):
                return self._host.stop(execution, "tool cancelled its own durable work", stop_cause="owner_cancel")
            return None

    def invoke_readonly_batch(
        self,
        execution: _Execution,
        calls: tuple[ToolCall, ...],
        bindings: tuple[EffectiveTool, ...],
    ) -> CoreResult | None:
        """Invoke a batch of read-only tools concurrently, reporting in strictly ordered commits."""
        session_abort = self._host.active_abort(execution.session.session_id)
        effective_abort = session_abort or self._host.default_abort
        if effective_abort.cancelled:
            reason = effective_abort.reason or "cancelled"
            return self._host.stop(execution, reason, stop_cause=effective_abort.stop_cause or "user_stop")

        cursor = execution.cursor
        current_readonly = self._host.session_read_only(execution.session.session_id)
        origin_readonly = current_readonly or cursor.deferred_origin_readonly is True

        with self._host.dispatch("tools:readonly_batch") as snapshot:
            origin_visible_tools = tuple(tool.name for tool in self._host.visible_tools(execution, snapshot))
            effective_workspace, workspace_override = self._effective_workspace(execution)

            prepared: list[tuple[ToolCall, EffectiveTool, str, ToolContext]] = []
            for call, effective in zip(calls, bindings, strict=True):
                invocation_id = uuid4().hex
                context = ToolContext(
                    workspace=effective_workspace,
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    invocation_id=invocation_id,
                    revision_id=snapshot.revision_id,
                    actor="plugin" if cursor.deferred_sequence is not None else "model",
                    logical_turn=execution.cursor.logical_turn,
                    abort_signal=effective_abort,
                    invocation_depth=cursor.deferred_depth,
                    root_action_id=cursor.root_id or None,
                    initial_root_budget=cursor.initial_root_budget,
                    origin_visible_tools=origin_visible_tools,
                    origin_readonly=origin_readonly,
                    background_action_id=cursor.deferred_action_id,
                )
                prepared.append((call, effective, invocation_id, context))

            def _run_worker(
                c: ToolCall,
                binding: EffectiveTool,
                ctx: ToolContext,
            ) -> tuple[ToolInvocationOutcome | ToolSuspension | Exception, int]:
                started = time.monotonic()
                try:
                    if binding.tool is None:
                        raise ValueError("effective tool has no plugin runtime binding")
                    with bind_log_context(
                        session_id=ctx.session_id,
                        run_id=ctx.run_id,
                        revision_id=ctx.revision_id,
                        invocation_id=ctx.invocation_id,
                    ):
                        result_val = snapshot.plugin_runtime.invoke_resolved(
                            c,
                            tool=binding.tool,
                            owner=binding.owner,
                            definition=binding.definition,
                            context=ctx,
                            readonly=True,
                            workspace_override=workspace_override,
                        )
                    return result_val, max(0, int((time.monotonic() - started) * 1000))
                except (ToolSuspension, Exception) as exc:
                    return exc, max(0, int((time.monotonic() - started) * 1000))

            def _run_in_context(
                context_copy: Context,
                c: ToolCall,
                binding: EffectiveTool,
                ctx: ToolContext,
            ) -> tuple[ToolInvocationOutcome | ToolSuspension | Exception, int]:
                return context_copy.run(_run_worker, c, binding, ctx)

            max_workers = min(len(prepared), 8)
            with (
                bind_log_context(
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    revision_id=snapshot.revision_id,
                ),
                concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor,
            ):
                futures = [executor.submit(_run_in_context, copy_context(), c, binding, ctx) for c, binding, _, ctx in prepared]
                outcomes = [f.result() for f in futures]

            for (call, effective, invocation_id, _context), (outcome, worker_elapsed_ms) in zip(prepared, outcomes, strict=True):
                if effective_abort.cancelled:
                    return self._host.stop(execution, "tool invocation was cancelled", stop_cause=effective_abort.stop_cause or "user_stop")

                if isinstance(outcome, ActivationFenced):
                    return self._host.stop(execution, str(outcome), stop_cause="error")

                if isinstance(outcome, ToolSuspension):
                    self._commit_tool_intent(execution, call, effective, invocation_id)
                    parked = self.park_suspended_tool(
                        execution,
                        call,
                        effective,
                        outcome,
                        effective_abort,
                        origin_visible_tools=origin_visible_tools,
                        origin_readonly=origin_readonly,
                    )
                    if parked is not None:
                        return parked
                    continue

                if isinstance(outcome, ToolInvocationOutcome):
                    result = outcome.result
                    staged_state = outcome.staged_state
                    staged_events = outcome.staged_events
                    staged_conts = outcome.staged_continuations
                    staged_cancels = outcome.staged_cancellations
                    staged_receipts = outcome.staged_observer_receipts
                    staged_budget = outcome.staged_budget
                    staged_wakeups = outcome.staged_wakeups
                    staged_wakeup_cancels = outcome.staged_wakeup_cancels
                    staged_observations = outcome.staged_observations
                else:
                    result = ToolFailure(call.tool_name, f"tool failed: {type(outcome).__name__}: {outcome}")
                    staged_state = ()
                    staged_events = ()
                    staged_conts = ()
                    staged_cancels = ()
                    staged_budget = None
                    staged_receipts = ()
                    staged_wakeups = ()
                    staged_wakeup_cancels = ()
                    staged_observations = ()

                if result.tool_name != call.tool_name:
                    return self._host.stop(execution, "tool result identity differs from the dispatched native call", stop_cause="error")

                self._commit_tool_intent(execution, call, effective, invocation_id)

                result = _merge_result_changes(result, staged_observations)
                result = self._host.post_tool_hooks(execution, snapshot, call, result)

                self.report(
                    execution,
                    call,
                    result,
                    staged_state=staged_state,
                    staged_events=staged_events,
                    staged_conts=staged_conts,
                    staged_cancels=staged_cancels,
                    staged_budget=staged_budget,
                    staged_receipts=staged_receipts,
                    staged_wakeups=staged_wakeups,
                    staged_wakeup_cancels=staged_wakeup_cancels,
                    elapsed_ms=worker_elapsed_ms,
                )

                claim_id = execution.cursor.continuation_id
                claim_owner = self._host.store.continuation_owner(claim_id) if claim_id is not None else None
                if any(cancels_claimed(cancellation, claim_id, claim_owner) for cancellation in staged_cancels):
                    return self._host.stop(execution, "tool cancelled its own durable work", stop_cause="owner_cancel")

            return None

    def park_suspended_tool(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        suspension: ToolSuspension,
        effective_abort: Cancellation,
        *,
        origin_visible_tools: tuple[str, ...],
        origin_readonly: bool,
    ) -> CoreResult | None:
        """Commit one suspended tool's park (event + binding + waiting), or refuse it visibly."""
        cursor = execution.cursor
        staged = suspension.staged
        if effective_abort.cancelled:
            return self._host.stop(execution, "tool invocation was cancelled", stop_cause=effective_abort.stop_cause or "user_stop")
        park = suspension.park
        if park.park_kind == "composition":
            return self._park_foreground_composition(
                execution,
                call,
                effective,
                park,
                staged,
                origin_visible_tools=origin_visible_tools,
                origin_readonly=origin_readonly,
            )
        rejection: str | None = None
        if park.park_kind != "ask":
            rejection = f"unsupported suspension kind {park.park_kind!r}"
        else:
            decision = decide_ask_park(
                AskParkState(
                    ask_sequence=cursor.ask_sequence,
                    ask_request_id=cursor.ask_request_id,
                    interaction=execution.interaction,
                )
            )
            if decision is AskParkDecision.ALREADY_PARKED:
                live = cursor.ask_request_id if cursor.ask_request_id is not None else "unknown"
                rejection = f"AskAlreadyParked: session {execution.session.session_id!r} already holds live ask {live!r}; refusing a second suspend"
            elif decision is AskParkDecision.UNATTENDED:
                rejection = f"ask is unsupported while unattended; {call.tool_name} was not parked"
        if rejection is not None:
            self.report(
                execution,
                call,
                ToolFailure(call.tool_name, rejection),
                staged_state=staged.staged_state,
                staged_events=staged.staged_events,
                staged_conts=staged.staged_continuations,
                staged_cancels=staged.staged_cancellations,
                staged_budget=staged.staged_budget,
                staged_receipts=staged.staged_observer_receipts,
                staged_wakeups=staged.staged_wakeups,
                staged_wakeup_cancels=staged.staged_wakeup_cancels,
                staged_observations=staged.staged_observations,
            )
            return None
        draft = AskRequestDraft.from_payload(wire_object(park.intent.get("draft"), "suspend ask draft"))
        raw_key = park.intent.get("idempotency_key")
        idempotency_key = raw_key if isinstance(raw_key, str) and raw_key else None
        request_id = uuid4().hex
        request = AskRequest(
            request_id=request_id,
            session_id=execution.session.session_id,
            revision_id=self._host.revision_id,
            owner=effective.owner,
            title=draft.title,
            questions=draft.questions,
            context=draft.context,
            media=draft.media,
            timeout_ms=draft.timeout_ms,
        )
        envelope: dict[str, object] = {"request": request.as_payload(), "parked_at_ms": int(time.time() * 1000)}
        if idempotency_key is not None:
            envelope["idempotency_key"] = idempotency_key
        staged_budget_updates: list[StagedBudgetUpdate] = []
        if staged.staged_budget == "clear":
            staged_budget_updates.append(StagedBudgetUpdate(owner=effective.owner, action="clear"))
        elif isinstance(staged.staged_budget, PluginBudget):
            staged_budget_updates.append(StagedBudgetUpdate(owner=staged.staged_budget.owner, action="set", budget=staged.staged_budget))
        cursor.ask_request_id = request_id
        self._host.commit(
            execution,
            SessionStatus.WAITING,
            CheckpointKind.READY,
            EventDraft(EventType.ASK_REQUESTED, "core", "plugin" if cursor.deferred_sequence is not None else "model", envelope),
            *staged.staged_events,
            staged_state=staged.staged_state,
            staged_continuations=staged.staged_continuations,
            staged_cancellations=staged.staged_cancellations,
            staged_wakeups=staged.staged_wakeups,
            staged_wakeup_cancels=staged.staged_wakeup_cancels,
            staged_budgets=tuple(staged_budget_updates),
            observer_receipts=staged.staged_observer_receipts,
            checkpoint_bindings=(("ask_sequence", EventType.ASK_REQUESTED),),
        )
        return self._host.result(execution, pending_ask=envelope)

    def _park_foreground_composition(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        park: SuspendPark,
        staged: FrozenStaged,
        *,
        origin_visible_tools: tuple[str, ...],
        origin_readonly: bool,
    ) -> CoreResult | None:
        from hashlib import sha256

        from ...sdk.foreground import CompositionNestedRefused
        from ..storage.store import BACKGROUND_ACTION_SOURCE, MAX_CONTINUATION_PAYLOAD_BYTES

        cursor = execution.cursor
        if cursor.composition_sequence is not None or cursor.composition_id is not None:
            rejection = str(CompositionNestedRefused("session already holds a foreground composition"))
            self.report(
                execution,
                call,
                ToolFailure(call.tool_name, rejection),
                staged_state=staged.staged_state,
                staged_events=staged.staged_events,
                staged_conts=staged.staged_continuations,
                staged_cancels=staged.staged_cancellations,
                staged_budget=staged.staged_budget,
                staged_receipts=staged.staged_observer_receipts,
                staged_wakeups=staged.staged_wakeups,
                staged_wakeup_cancels=staged.staged_wakeup_cancels,
                staged_observations=staged.staged_observations,
            )
            return None
        if execution.interaction == "unattended":
            self.report(
                execution,
                call,
                ToolFailure(call.tool_name, "foreground composition is unsupported while unattended"),
                staged_state=staged.staged_state,
                staged_events=staged.staged_events,
                staged_conts=staged.staged_continuations,
                staged_cancels=staged.staged_cancellations,
                staged_budget=staged.staged_budget,
                staged_receipts=staged.staged_observer_receipts,
                staged_wakeups=staged.staged_wakeups,
                staged_wakeup_cancels=staged.staged_wakeup_cancels,
                staged_observations=staged.staged_observations,
            )
            return None
        draft = CompositionDraft.from_payload(wire_object(park.intent.get("draft"), "suspend foreground composition draft"))
        raw_key = park.intent.get("idempotency_key")
        idempotency_key = raw_key if isinstance(raw_key, str) and raw_key else None
        composition_id = (
            uuid4().hex
            if idempotency_key is None
            else sha256("\0".join((execution.session.session_id, effective.owner, idempotency_key)).encode("utf-8")).hexdigest()
        )
        revision_id = self._host.revision_id
        envelope: dict[str, object] = {
            "composition_id": composition_id,
            "tool_name": call.tool_name,
            "owner": effective.owner,
            "revision_id": revision_id,
            "draft": draft.as_payload(),
            "parked_at_ms": int(time.time() * 1000),
        }
        if idempotency_key is not None:
            envelope["idempotency_key"] = idempotency_key
        action = {
            "kind": "foreground_composition",
            "composition_id": composition_id,
            "draft": draft.as_payload(),
            "call": encode_tool_call(call),
            "tool_name": call.tool_name,
            "intent_sequence": cursor.intent_sequence,
            "run_id": execution.run_id,
            "revision_id": revision_id,
            "owner": effective.owner,
            "root_action_id": cursor.root_id,
        }
        staged_payload = {
            "action": action,
            "root_action_budget": cursor.initial_root_budget,
            "tool_wait_authority": {
                "visible_tools": list(origin_visible_tools),
                "readonly": origin_readonly,
                "revision_id": revision_id,
            },
        }
        if len(canonical_json(staged_payload).encode("utf-8")) > MAX_CONTINUATION_PAYLOAD_BYTES:
            self.report(
                execution,
                call,
                ToolFailure(call.tool_name, f"foreground composition payload exceeds the {MAX_CONTINUATION_PAYLOAD_BYTES}-byte durable limit"),
            )
            return None
        ordinal = max((item.ordinal for item in staged.staged_continuations), default=0) + 1
        composition_action = StagedContinuationDraft(
            continuation_id=composition_id,
            owner=effective.owner,
            source=BACKGROUND_ACTION_SOURCE,
            payload=staged_payload,
            idempotency_key=idempotency_key,
            ordinal=ordinal,
            root_id=cursor.root_id,
        )
        staged_budget_updates: list[StagedBudgetUpdate] = []
        if staged.staged_budget == "clear":
            staged_budget_updates.append(StagedBudgetUpdate(owner=effective.owner, action="clear"))
        elif isinstance(staged.staged_budget, PluginBudget):
            staged_budget_updates.append(StagedBudgetUpdate(owner=staged.staged_budget.owner, action="set", budget=staged.staged_budget))
        cursor.composition_id = composition_id
        cursor.composition_owner = effective.owner
        self._host.commit(
            execution,
            SessionStatus.WAITING,
            CheckpointKind.READY,
            EventDraft(
                EventType.COMPOSITION_REQUESTED,
                "core",
                "plugin" if cursor.deferred_sequence is not None else "model",
                envelope,
            ),
            *staged.staged_events,
            staged_state=staged.staged_state,
            staged_continuations=(*staged.staged_continuations, composition_action),
            staged_cancellations=staged.staged_cancellations,
            staged_wakeups=staged.staged_wakeups,
            staged_wakeup_cancels=staged.staged_wakeup_cancels,
            staged_budgets=tuple(staged_budget_updates),
            observer_receipts=staged.staged_observer_receipts,
            checkpoint_bindings=(("composition_sequence", EventType.COMPOSITION_REQUESTED),),
        )
        return self._host.result(execution, pending_composition=envelope)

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
        elapsed_ms: int | None = None,
    ) -> None:
        """Report tool completion, observation merges, projection, and commit."""
        result = _merge_result_changes(result, staged_observations)
        if result.steering_context:
            execution.ephemeral_steering.append(result.steering_context)
        cursor = execution.cursor
        deferred = cursor.deferred_sequence is not None
        batch_sequence = cursor.deferred_sequence or cursor.batch_sequence
        request = committed_event(execution, batch_sequence or 0, EventType.TOOL_DEFERRED) if deferred else None
        requester_only = request is not None and request.payload.get("result_delivery") == "requester"
        invocation_id: str | None = None
        intent: StoredEvent | None = None
        if cursor.intent_sequence is not None:
            intent = committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT)
            raw_invocation = intent.payload.get("invocation_id")
            invocation_id = raw_invocation if isinstance(raw_invocation, str) else None
        cursor.intent_sequence = None
        cursor.approval_sequence = None
        cursor.ask_sequence = None
        cursor.ask_request_id = None
        if not deferred or cursor.foreground_resume_payload is None:
            cursor.composition_sequence = None
            cursor.composition_id = None
            cursor.composition_owner = None
            cursor.foreground_resume_payload = None
            cursor.foreground_resume_run_id = None
        with self._host.dispatch(f"tool_definition:{call.tool_name}") as snapshot:
            effective = self._host.catalog_tool(execution, snapshot, call.tool_name) if execution.catalog_tools is not None else None
            definition = effective.definition if effective is not None else snapshot.definition_of(call.tool_name)
            snapshot_owner = effective.owner if effective is not None else snapshot.owner_of(call.tool_name) if definition else ""
        declaration = intent.payload if intent is not None else {}
        diagnostic = result.diagnostics if isinstance(result, ToolFailure) else None
        committed_result, result_bytes, projection_content_clipped = self._host.prepare_report(result)
        model_event = next(
            (event for event in reversed(execution.events) if event.sequence == batch_sequence and event.event_type == EventType.MODEL_TURN), None
        )
        metadata: dict[str, object] = {
            "semantics": declaration.get("semantics", []) if intent is not None else [],
            "model": model_event.payload.get("model") if model_event is not None else None,
            "argument_bytes": len(canonical_json(dict(call.arguments)).encode("utf-8")),
            "result_bytes": result_bytes,
            "truncated": result.output.bounds.truncated or (projection_content_clipped and not requester_only),
            "partial": result.output.bounds.partial,
            "error_kind": diagnostic.kind if diagnostic else None,
            "has_retry_guidance": bool(diagnostic and diagnostic.guidance),
            "reads": [],
            "changes": [],
            "owner": declaration.get("owner", snapshot_owner) if intent is not None else snapshot_owner,
            "effects": declaration.get("effects") or (sorted(item.value for item in definition.effects) if definition else []),
        }
        effective_workspace, _ = self._effective_workspace(execution)
        paths = [item.path for item in result.coverage] if isinstance(result, ToolSuccess) else []
        paths.extend(item.path for item in result.changes)
        paths.extend(item.old_path for item in result.changes if item.old_path is not None)
        if definition is not None:
            paths.extend(_target_paths(effective_workspace, call.arguments, definition.path_argument_keys))
        if isinstance(result, ToolSuccess):
            metadata["reads"] = [
                {
                    **item.as_payload(),
                    "path": canonical_path(effective_workspace, item.path),
                    "clipped": item.clipped or (projection_content_clipped and not requester_only),
                }
                for item in result.coverage
            ]
        metadata["changes"] = [
            {
                **item.as_payload(),
                "path": canonical_path(effective_workspace, item.path),
                "old_path": canonical_path(effective_workspace, item.old_path) if item.old_path is not None else None,
            }
            for item in result.changes
        ]
        metadata["resource_paths"] = sorted({str((effective_workspace / path).resolve()) for path in paths if "://" not in path})
        if deferred:
            cursor.deferred_sequence = None
            cursor.deferred_depth = 0
            cursor.abandon_batch = False
        else:
            cursor.next_call += 1
            turn = decode_provider_result(
                wire_object(committed_event(execution, batch_sequence or 0, EventType.MODEL_TURN).payload["result"], "model turn")
            )
            if cursor.next_call == len(turn.tool_calls):
                cursor.batch_sequence = None
                cursor.next_call = 0
                cursor.abandon_batch = False
        payload: dict[str, object] = {
            "batch_sequence": batch_sequence,
            "call": encode_tool_call(call),
            "result": encode_tool_result(committed_result),
            "fact_metadata": metadata,
            "icon": declaration.get("icon") if intent is not None else ({"glyph": definition.icon.glyph} if definition and definition.icon else None),
            "logical_turn": execution.cursor.logical_turn,
        }
        if deferred:
            assert request is not None
            payload["deferred"] = True
            payload["request_id"] = request.payload["request_id"]
            payload["depth"] = request.payload["depth"]
            if isinstance(request.payload.get("background_action_id"), str):
                payload["background_action_id"] = request.payload["background_action_id"]
            if isinstance(request.payload.get("foreground_composition_id"), str):
                payload["foreground_composition_id"] = request.payload["foreground_composition_id"]
            if requester_only:
                payload["result_delivery"] = "requester"
            if interrupted and requester_only:
                payload["stop_cause"] = execution.cursor.stop_cause or "error"
                if budget_exhaustion is not None:
                    payload["budget_exhaustion"] = asdict(budget_exhaustion)
        if invocation_id is not None:
            payload["invocation_id"] = invocation_id
        if elapsed_ms is not None:
            payload["elapsed_ms"] = elapsed_ms
        report_event = EventDraft(
            EventType.TOOL_INTERRUPTED if interrupted else EventType.TOOL_COMPLETED,
            "core" if interrupted else "tool",
            "plugin" if deferred else "model",
            payload,
        )
        all_events = prefix_events + (report_event,) + staged_events

        staged_budget_updates: list[StagedBudgetUpdate] = []
        if staged_budget == "clear":
            owner = snapshot_owner
            staged_budget_updates.append(StagedBudgetUpdate(owner=owner, action="clear"))
        elif isinstance(staged_budget, PluginBudget):
            staged_budget_updates.append(StagedBudgetUpdate(owner=staged_budget.owner, action="set", budget=staged_budget))

        self._host.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            *all_events,
            staged_state=staged_state,
            staged_continuations=staged_conts,
            staged_cancellations=staged_cancels,
            staged_wakeups=staged_wakeups,
            staged_wakeup_cancels=staged_wakeup_cancels,
            staged_budgets=tuple(staged_budget_updates),
            observer_receipts=staged_receipts,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            ask_answer_guard=ask_answer_guard,
        )

    def interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None:
        """Settle remaining tools in the active batch with unconfirmed stop failure."""
        first = execution.cursor.intent_sequence is not None
        bridge_request = (
            execution.cursor.deferred_action_id is not None or execution.cursor.composition_id is not None
        ) and execution.cursor.deferred_sequence is not None
        execution.cursor.abandon_batch = True
        while execution.cursor.batch_sequence is not None or execution.cursor.deferred_sequence is not None:
            _, call = pending_tool_call(execution)
            message = (
                "execution was interrupted; external effects are unknown; not replayed"
                if first
                else "not executed: prior batch member was interrupted"
            )
            result = (
                ToolFailure(
                    call.tool_name,
                    message,
                    execution=UnconfirmedStop(cancellation_signalled=execution.cursor.stop_cause in ("user_stop", "owner_cancel", "shutdown")),
                )
                if bridge_request and first
                else ToolFailure(call.tool_name, message)
            )
            self.report(
                execution,
                call,
                result,
                interrupted=True,
                budget_exhaustion=budget_exhaustion if bridge_request and first else None,
                pinned_run_id=pinned_run_id,
                enforce_pin=enforce_pin,
            )
            first = False
