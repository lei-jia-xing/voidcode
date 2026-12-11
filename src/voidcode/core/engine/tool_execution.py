"""Tool execution orchestration and facade over reporting & suspension sub-modules."""

from __future__ import annotations

import concurrent.futures
import time
from contextvars import Context, copy_context
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from ...sdk.codec import encode_tool_call
from ...sdk.invocation import ToolContext
from ...sdk.json_values import json_wire_object
from ...sdk.services import BudgetExhaustion, PluginBudget
from ...sdk.tools import Change, TextOutput, ToolCall, ToolFailure, ToolResult, ToolSuccess
from ..activation_coordinator import ActivationFenced
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import RewriteStep, _Execution, committed_event, pending_tool_call, wire_object
from ..log_context import bind_log_context
from ..plugins import EffectiveTool, ToolInvocationOutcome, ToolSuspension
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    ObserverReceiptRecord,
    SessionStatus,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
)
from ._arguments import ReloadToolArgs
from ._tool_contracts import (
    MAX_MERGED_OBSERVATIONS,
    AskParkDecision,
    AskParkState,
    CancelledToolDecision,
    ToolExecutionHost,
    ToolExecutionSnapshot,
    cancels_claimed,
    decide_ask_park,
    decide_cancelled_tool_result,
    effective_workspace,
    merge_result_changes,
)
from ._tool_reporting import interrupt_tool_batch, report_tool_result
from ._tool_suspension import park_suspended_tool

if TYPE_CHECKING:
    from .turn_execution import CoreResult

_merge_result_changes = merge_result_changes

__all__ = [
    "MAX_MERGED_OBSERVATIONS",
    "AskParkDecision",
    "AskParkState",
    "CancelledToolDecision",
    "ToolExecutionHost",
    "ToolExecutionManager",
    "ToolExecutionSnapshot",
    "cancels_claimed",
    "decide_ask_park",
    "decide_cancelled_tool_result",
]


class ToolExecutionManager:
    """Manages tool execution, suspensions, result reporting, and batch interruption."""

    def __init__(self, host: ToolExecutionHost) -> None:
        self._host = host

    def _effective_workspace(self, execution: _Execution) -> tuple[Path, Path | None]:
        return effective_workspace(execution, self._host.workspace)

    def _commit_tool_intent(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        invocation_id: str,
        *,
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> None:
        """Persist the core tool-intent record before invoking or reporting a tool.

        ``call`` is the effective call that will run; the durable ``call`` stays the
        original request every batch validator matches, with ``effective_call`` and the
        rewrite chain recorded alongside when a gate rewrote the arguments.
        """
        cursor = execution.cursor
        reported = original_call if original_call is not None else call
        payload: dict[str, object] = {
            "invocation_id": invocation_id,
            "batch_sequence": cursor.deferred_sequence or cursor.batch_sequence,
            "call": encode_tool_call(reported),
            "owner": effective.owner,
            "effects": sorted(effect.value for effect in effective.definition.effects),
            "semantics": [],
            "replay_policy": effective.definition.effective_replay_policy,
            "icon": {"glyph": effective.definition.icon.glyph} if effective.definition.icon is not None else None,
            "definition_digest": effective.digest,
            "target_id": effective.target_id,
            "logical_turn": execution.cursor.logical_turn,
            "depth": cursor.deferred_depth,
        }
        if reported != call or rewrites:
            payload["effective_call"] = encode_tool_call(call)
        if rewrites:
            payload["rewrites"] = [step.as_payload() for step in rewrites]
        self._host.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            EventDraft(
                EventType.TOOL_INTENT,
                "core",
                "plugin" if cursor.deferred_sequence is not None else "model",
                payload,
            ),
            checkpoint_bindings=(("intent_sequence", EventType.TOOL_INTENT),),
        )

    def invoke(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        *,
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> CoreResult | None:
        """Invoke one pinned tool binding inside a snapshot dispatch.

        ``call`` is the effective call (after any gate rewrite); ``original_call`` and
        ``rewrites`` are the durable audit trail threaded into the intent and result
        events. On an intent-resume the intent already carries both, so callers may
        pass the pinned effective call with no original.
        """
        with self._host.dispatch(f"tool:{call.tool_name}") as snapshot:
            cursor = execution.cursor
            session_abort = self._host.active_abort(execution.session.session_id)
            effective_abort = session_abort or self._host.default_abort
            if effective_abort.cancelled:
                reason = effective_abort.reason or "cancelled"
                return self._host.stop(execution, reason, stop_cause=effective_abort.stop_cause or "user_stop")
            if cursor.intent_sequence is None:
                invocation_id = uuid4().hex
                self._commit_tool_intent(execution, call, effective, invocation_id, original_call=original_call, rewrites=rewrites)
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
                    original_call=original_call,
                    rewrites=rewrites,
                )
                return None
            current_readonly = self._host.session_read_only(execution.session.session_id)
            origin_readonly = current_readonly or cursor.deferred_origin_readonly is True
            origin_visible_tools = tuple(tool.name for tool in self._host.visible_tools(execution, snapshot))
            workspace_path, workspace_override = self._effective_workspace(execution)
            context = ToolContext(
                workspace=workspace_path,
                session_id=execution.session.session_id,
                run_id=execution.run_id,
                invocation_id=invocation_id,
                revision_id=snapshot.revision_id,
                actor="plugin" if cursor.deferred_sequence is not None else "model",
                logical_turn=execution.cursor.logical_turn,
                abort_signal=effective_abort,
                invocation_depth=cursor.deferred_depth,
                interactive=execution.interaction != "unattended",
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
                    original_call=original_call,
                    rewrites=rewrites,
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
                    execution.cursor.stop_cause = stop_cause
                    result = merge_result_changes(result, staged_observations)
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
                        original_call=original_call,
                        rewrites=rewrites,
                    )
                return self._host.stop(execution, "tool invocation was cancelled", stop_cause=stop_cause)

            result = merge_result_changes(result, staged_observations)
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
                original_call=original_call,
                rewrites=rewrites,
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
            workspace_path, workspace_override = self._effective_workspace(execution)

            prepared: list[tuple[ToolCall, EffectiveTool, str, ToolContext]] = []
            for call, effective in zip(calls, bindings, strict=True):
                invocation_id = uuid4().hex
                context = ToolContext(
                    workspace=workspace_path,
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    invocation_id=invocation_id,
                    revision_id=snapshot.revision_id,
                    actor="plugin" if cursor.deferred_sequence is not None else "model",
                    logical_turn=execution.cursor.logical_turn,
                    abort_signal=effective_abort,
                    invocation_depth=cursor.deferred_depth,
                    interactive=execution.interaction != "unattended",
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

                result = merge_result_changes(result, staged_observations)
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
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> CoreResult | None:
        return park_suspended_tool(
            self._host,
            execution,
            call,
            effective,
            suspension,
            effective_abort,
            origin_visible_tools=origin_visible_tools,
            origin_readonly=origin_readonly,
            original_call=original_call,
            rewrites=rewrites,
        )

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
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> None:
        report_tool_result(
            self._host,
            execution,
            call,
            result,
            interrupted=interrupted,
            staged_state=staged_state,
            staged_events=staged_events,
            staged_conts=staged_conts,
            staged_cancels=staged_cancels,
            staged_budget=staged_budget,
            staged_receipts=staged_receipts,
            staged_wakeups=staged_wakeups,
            staged_wakeup_cancels=staged_wakeup_cancels,
            budget_exhaustion=budget_exhaustion,
            staged_observations=staged_observations,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            prefix_events=prefix_events,
            ask_answer_guard=ask_answer_guard,
            elapsed_ms=elapsed_ms,
            original_call=original_call,
            rewrites=rewrites,
        )

    def interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None:
        interrupt_tool_batch(
            self._host,
            execution,
            budget_exhaustion=budget_exhaustion,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
        )
