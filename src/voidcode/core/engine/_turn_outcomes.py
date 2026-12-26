"""Terminal stop decisions, approval gate policy, and result assembly for turn execution."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Literal

from ...sdk.codec import encode_tool_result
from ...sdk.hooks import StopCause
from ...sdk.result_schema import parse_structured_output
from ...sdk.services import BudgetExhaustion
from ...sdk.services.model_query import StructuredQueryParseError
from ...sdk.tools import ToolFailure
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import (
    DeferredToolRequest,
    _Cursor,
    _Execution,
    committed_event,
    deferred_cancellation_draft,
)
from ..storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    SessionStatus,
    StoreConflict,
)
from ._turn_contracts import CoreResult, TurnExecutionHost, TurnExecutionSnapshot


@dataclass(frozen=True, slots=True)
class TerminalStopDecision:
    """Pure decision outcome for stopping a run before executing transaction commits."""

    deliberate: bool
    interrupt_foreground_batch: bool
    interrupt_active_batch: bool
    checkpoint_kind: CheckpointKind
    deferred_terminal_status: Literal["cancelled", "interrupted", "budget_exhausted"]


def decide_terminal_stop(
    *,
    stop_cause: StopCause,
    budget_exhaustion: BudgetExhaustion | None,
    foreground_has_pending_batch: bool,
    active_has_pending_batch: bool,
    active_composition_id: str | None,
    bridge_action_key: Literal["foreground_composition_id"] | None,
) -> TerminalStopDecision:
    """Classify batch interruption, checkpoint finality, and deferred cancellation status."""
    deliberate = stop_cause in ("user_stop", "owner_cancel")
    interrupt_active_batch = (deliberate or bridge_action_key is not None or active_composition_id is not None) and active_has_pending_batch
    deferred_terminal_status: Literal["cancelled", "interrupted", "budget_exhausted"] = (
        "budget_exhausted" if budget_exhaustion is not None and stop_cause == "limit_reached" else "cancelled" if deliberate else "interrupted"
    )
    return TerminalStopDecision(
        deliberate=deliberate,
        interrupt_foreground_batch=foreground_has_pending_batch,
        interrupt_active_batch=interrupt_active_batch,
        checkpoint_kind=CheckpointKind.TERMINAL if deliberate else CheckpointKind.INTERRUPTED,
        deferred_terminal_status=deferred_terminal_status,
    )


def _deferred_stop_bridge(
    execution: _Execution,
    bridge_cursor: _Cursor,
) -> tuple[
    DeferredToolRequest | None,
    Literal["foreground_composition_id"] | None,
    str | None,
    str | None,
]:
    if bridge_cursor.deferred_sequence is None:
        return None, None, None, None
    req = DeferredToolRequest.from_event(committed_event(execution, bridge_cursor.deferred_sequence, EventType.TOOL_DEFERRED))
    if req.foreground_composition_id is None:
        return None, None, None, None
    if bridge_cursor.composition_id != req.foreground_composition_id:
        raise StoreConflict("deferred foreground request identity changed before stop")
    if req.request_id is None:
        raise StoreConflict("deferred request has no stable request id")
    return req, "foreground_composition_id", req.foreground_composition_id, req.request_id


class ToolApprovalAction(Enum):
    """Action selected by the tool approval gate."""

    INVOKE = "invoke"
    REQUEST = "request"
    REFUSE_UNATTENDED = "refuse_unattended"


@dataclass(frozen=True, slots=True)
class ToolApprovalState:
    """Typed facts needed to decide whether a tool may be invoked."""

    approval_required: bool
    policy_satisfied: bool
    interaction: Literal["interactive", "unattended"] | None


def decide_tool_approval(state: ToolApprovalState) -> ToolApprovalAction:
    """Select invoke, request, or unattended refusal without performing governance I/O."""
    if not state.approval_required or state.policy_satisfied:
        return ToolApprovalAction.INVOKE
    if state.interaction == "unattended":
        return ToolApprovalAction.REFUSE_UNATTENDED
    return ToolApprovalAction.REQUEST


def _pending_composition(execution: _Execution) -> Mapping[str, object] | None:
    cursor = execution.cursor
    composition_id = cursor.composition_id
    composition_sequence = cursor.composition_sequence
    if composition_sequence is None and isinstance(cursor.foreground_resume_payload, Mapping):
        composition_id = cursor.foreground_resume_payload.get("composition_id")
        composition_sequence = cursor.foreground_resume_payload.get("composition_sequence")
    if not isinstance(composition_id, str) or type(composition_sequence) is not int:
        return None
    event = next(
        (item for item in execution.events if item.sequence == composition_sequence and item.event_type == EventType.COMPOSITION_REQUESTED),
        None,
    )
    if event is None or event.payload.get("composition_id") != composition_id:
        return None
    return dict(event.payload)


def build_turn_result(
    host: TurnExecutionHost,
    execution: _Execution,
    *,
    output: str | None = None,
    error: str | None = None,
    pending_approval: Mapping[str, object] | None = None,
    pending_composition: Mapping[str, object] | None = None,
    pending_ask: Mapping[str, object] | None = None,
    stop_cause: StopCause | None = None,
    budget_exhaustion: BudgetExhaustion | None = None,
    output_data: Mapping[str, object] | None = None,
    output_parse_error: StructuredQueryParseError | None = None,
) -> CoreResult:
    """Build one ``CoreResult`` snapshot from the current execution state."""
    if pending_composition is None:
        pending_composition = _pending_composition(execution)
    return CoreResult(
        execution.session.session_id,
        execution.run_id,
        host.revision_id,
        execution.session.status,
        output=output,
        error=error,
        pending_approval=pending_approval,
        pending_composition=pending_composition,
        pending_ask=pending_ask,
        stop_cause=stop_cause,
        budget_exhaustion=budget_exhaustion,
        settled_sequence=execution.session.last_event_sequence,
        output_data=output_data,
        output_parse_error=output_parse_error,
    )


# The RPC message and single event are bounded at 4 MiB. Raw and decoded
# output travel together in a result; keep successful structured payloads
# inside the existing 1 MiB continuation-sized envelope.
TERMINAL_OUTPUT_MAX_BYTES = 1024 * 1024


def settle_model_terminal(
    host: TurnExecutionHost,
    execution: _Execution,
    snapshot: TurnExecutionSnapshot,
    output: str | None,
    *,
    model_turn: EventDraft | None = None,
    accepted_yield: bool = False,
    result_fn: Callable[..., CoreResult],
) -> CoreResult:
    """Commit one actual model terminal outcome, with optional strict output data."""
    terminal: dict[str, object] = {"logical_turn": execution.cursor.logical_turn}
    if accepted_yield:
        terminal.update({"output": output, "accepted_yield": True})
    output_data: dict[str, object] | None = None
    parse_error: StructuredQueryParseError | None = None
    schema = execution.cursor.output_schema
    if schema is not None:
        raw = output or ""
        if len(json.dumps(raw, separators=(",", ":"))) > TERMINAL_OUTPUT_MAX_BYTES:
            parsed = StructuredQueryParseError(kind="schema_violation", message="structured output exceeds the 1 MiB result envelope")
        else:
            parsed = parse_structured_output(schema, raw, source="model reply")
            if isinstance(parsed, dict) and len(json.dumps(parsed, allow_nan=False, separators=(",", ":"))) > TERMINAL_OUTPUT_MAX_BYTES:
                parsed = StructuredQueryParseError(kind="schema_violation", message="decoded structured output exceeds the 1 MiB result envelope")
        if isinstance(parsed, StructuredQueryParseError):
            parse_error = StructuredQueryParseError(
                kind=parsed.kind, message=parsed.message[:2048], path=None if parsed.path is None else parsed.path[:2048]
            )
            terminal["output_parse_error"] = parse_error.as_payload()
        else:
            output_data = parsed
            terminal["output_data"] = output_data
    failed = parse_error is not None
    status = SessionStatus.FAILED if failed else SessionStatus.COMPLETED
    error = None if parse_error is None else f"structured terminal output rejected: {parse_error.message}"
    if failed:
        execution.cursor.stop_cause = "error"
        terminal["error"] = error
    terminal.update(host.measured_run_elapsed_fields(execution, now_ms=host.now_ms()))
    host.commit_pipeline.commit(
        execution,
        status,
        CheckpointKind.TERMINAL,
        *((model_turn,) if model_turn is not None else ()),
        EventDraft(EventType.RUN_FAILED if failed else EventType.RUN_COMPLETED, "core", "core", terminal),
        *host.governance.lifecycle_events(execution, snapshot, "session_end", status="failed" if failed else "completed", error=error),
        completed_continuation_id=execution.cursor.continuation_id,
        completed_continuation_status=ContinuationStatus.FAILED if failed else ContinuationStatus.COMPLETED,
    )
    return result_fn(
        execution, output=output, error=error, stop_cause="error" if failed else "completed", output_data=output_data, output_parse_error=parse_error
    )


def stop_turn_execution(
    host: TurnExecutionHost,
    execution: _Execution,
    message: str,
    *events: EventDraft,
    stop_cause: StopCause = "user_stop",
    budget_exhaustion: BudgetExhaustion | None = None,
    result_fn: Callable[..., CoreResult],
) -> CoreResult:
    """Stop a run without replaying an abandoned native batch."""
    cursor = execution.cursor
    bridge_cursor = cursor
    _bridge_request, bridge_action_key, bridge_action_id, bridge_request_id = _deferred_stop_bridge(execution, bridge_cursor)
    foreground_resume = cursor.foreground_resume_payload
    foreground_has_pending_batch = foreground_resume is not None and (cursor.batch_sequence is not None or cursor.deferred_sequence is not None)
    final_cursor = _Cursor.model_validate(foreground_resume) if foreground_resume is not None else cursor
    decision = decide_terminal_stop(
        stop_cause=stop_cause,
        budget_exhaustion=budget_exhaustion,
        foreground_has_pending_batch=foreground_has_pending_batch,
        active_has_pending_batch=(final_cursor.batch_sequence is not None or final_cursor.deferred_sequence is not None),
        active_composition_id=final_cursor.composition_id,
        bridge_action_key=bridge_action_key,
    )
    if foreground_resume is not None:
        cursor.stop_cause = stop_cause
        if decision.interrupt_foreground_batch:
            host.tool_execution.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
        cursor = final_cursor
        execution.cursor = cursor
    cursor.stop_cause = stop_cause
    if decision.interrupt_active_batch:
        host.tool_execution.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
    active_abort = host.active_abort(execution.session.session_id)
    if active_abort is None or not active_abort.cancelled or active_abort.cancel_followups or host.default_abort.cancelled:
        host.cancel_pending_continuations(execution.session.session_id, "core")
    stop_payload: dict[str, object] = {
        "reason": message,
        "stop_cause": stop_cause,
        "logical_turn": cursor.logical_turn,
        **({"budget_exhaustion": asdict(budget_exhaustion)} if budget_exhaustion is not None else {}),
        **host.measured_run_elapsed_fields(execution, now_ms=host.now_ms()),
    }
    if bridge_request_id is not None and bridge_action_id is not None and bridge_action_key is not None:
        stop_payload["deferred_request_id"] = bridge_request_id
        stop_payload[bridge_action_key] = bridge_action_id
    if cursor.composition_id is not None:
        stop_payload["foreground_composition_id"] = cursor.composition_id
    stop_event = EventDraft(EventType.RUN_INTERRUPTED, "core", "core", stop_payload)
    terminal_events = list(events)
    if cursor.composition_id is not None:
        terminal_ids = {
            event.payload.get("request_id")
            for event in execution.events
            if event.event_type == EventType.TOOL_DEFERRED_CANCELLED
            or (event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED} and event.payload.get("deferred") is True)
        }
        terminal_ids.update(event.payload.get("request_id") for event in terminal_events if event.event_type == EventType.TOOL_DEFERRED_CANCELLED)
        for request in execution.events:
            if request.event_type != EventType.TOOL_DEFERRED:
                continue
            req = DeferredToolRequest.from_event(request)
            if (
                req.foreground_composition_id != cursor.composition_id
                or req.result_delivery != "requester"
                or req.request_id is None
                or req.request_id in terminal_ids
            ):
                continue
            intent_exists = any(
                event.event_type == EventType.TOOL_INTENT and event.payload.get("batch_sequence") == request.sequence for event in execution.events
            )
            terminal_events.append(
                deferred_cancellation_draft(
                    req,
                    action_key="foreground_composition_id",
                    action_id=cursor.composition_id,
                    request_id=req.request_id,
                    status=decision.deferred_terminal_status,
                    reason=message,
                    stop_cause=stop_cause,
                    budget_exhaustion=budget_exhaustion,
                    dispatched_without_completion=intent_exists,
                )
            )
            terminal_ids.add(req.request_id)
        if cursor.composition_sequence is not None and not any(
            event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == cursor.composition_id
            for event in execution.events
        ):
            composition_request = committed_event(execution, cursor.composition_sequence, EventType.COMPOSITION_REQUESTED)
            tool_name = composition_request.payload.get("tool_name")
            if not isinstance(tool_name, str) or not tool_name:
                raise StoreConflict("foreground composition has no tool identity at stop")
            terminal_events.append(
                EventDraft(
                    EventType.COMPOSITION_SETTLED,
                    "core",
                    "core",
                    {
                        "composition_id": cursor.composition_id,
                        "owner": composition_request.payload.get("owner", ""),
                        "revision_id": composition_request.payload.get("revision_id", ""),
                        "tool_name": tool_name,
                        "status": "cancelled" if decision.deliberate else "interrupted",
                        "result": encode_tool_result(ToolFailure(tool_name, message)),
                    },
                )
            )
    terminal_events.append(stop_event)
    # A stop is this run's terminal event too: the hook outcome rides the same atomic
    # commit as RUN_INTERRUPTED, and the durable per-run guard prevents a duplicate
    # end when this session is later resumed under a new run identity.
    terminal_events.extend(
        host.governance.lifecycle_events(
            execution,
            host.snapshot,
            "session_end",
            status="interrupted",
            error=message,
        )
    )
    if decision.deliberate and cursor.continuation_id is not None:
        host.commit_pipeline.commit(
            execution,
            SessionStatus.INTERRUPTED,
            decision.checkpoint_kind,
            *terminal_events,
            completed_continuation_id=cursor.continuation_id,
            completed_continuation_status=ContinuationStatus.CANCELLED,
        )
    else:
        host.commit_pipeline.commit(execution, SessionStatus.INTERRUPTED, decision.checkpoint_kind, *terminal_events)
    return result_fn(
        execution,
        error=message,
        stop_cause=stop_cause,
        budget_exhaustion=budget_exhaustion,
    )


def fail_turn_execution(
    host: TurnExecutionHost,
    execution: _Execution,
    message: str,
    *events: EventDraft,
    result_fn: Callable[..., CoreResult],
) -> CoreResult:
    """Commit terminal ``RUN_FAILED`` and ``session_end`` events."""
    execution.cursor.stop_cause = "error"
    host.commit_pipeline.commit(
        execution,
        SessionStatus.FAILED,
        CheckpointKind.TERMINAL,
        *events,
        EventDraft(
            EventType.RUN_FAILED,
            "core",
            "core",
            {
                "error": message,
                "logical_turn": execution.cursor.logical_turn,
                **host.measured_run_elapsed_fields(execution, now_ms=host.now_ms()),
            },
        ),
        *host.governance.lifecycle_events(execution, host.snapshot, "session_end", status="failed", error=message),
        completed_continuation_id=execution.cursor.continuation_id,
        completed_continuation_status=ContinuationStatus.FAILED,
    )
    return result_fn(execution, error=message, stop_cause="error")


def check_budget_admission(
    host: TurnExecutionHost,
    execution: _Execution,
    *,
    fail_fn: Callable[..., CoreResult],
    stop_fn: Callable[..., CoreResult],
) -> CoreResult | None:
    """Check whether session budgets permit another provider turn."""
    block = host.reports.budget_block(execution.session)
    if block is None:
        return None
    if block.unknown or block.exhaustion is None:
        return fail_fn(execution, block.message)
    return stop_fn(execution, block.message, stop_cause="limit_reached", budget_exhaustion=block.exhaustion)


def check_abort_stop(
    host: TurnExecutionHost,
    execution: _Execution,
    session_abort: Cancellation | None,
    *,
    stop_fn: Callable[..., CoreResult],
) -> CoreResult | None:
    """Stop the run when the core or its session was cancelled."""
    if session_abort is not None and session_abort.cancelled:
        return stop_fn(execution, session_abort.reason or "cancelled", stop_cause=session_abort.stop_cause or "user_stop")
    default_abort = host.default_abort
    if default_abort.cancelled:
        return stop_fn(execution, default_abort.reason or "cancelled", stop_cause=default_abort.stop_cause or "shutdown")
    return None
