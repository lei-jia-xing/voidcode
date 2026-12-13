"""Deferred tool-request reconciliation, draining, and outcome hydration."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import Literal

from ..sdk.codec import decode_tool_call, decode_tool_result
from ..sdk.hooks import StopCause, is_stop_cause
from ..sdk.services import BudgetExhaustion, ToolAwaitResult, ToolInvocationReceipt
from ..sdk.tools import ToolFailure
from ._background_contexts import _ForegroundCompositionContext
from ._background_contracts import (
    BackgroundExecutionHost,
    BackgroundToolContext,
    CancellationStatus,
    execution_from_payload,
    is_cancellation_status,
)
from .background_actions import BackgroundActionRegistry
from .coverage import read_artifact_content
from .events import EventType
from .execution import wire_object
from .storage.store import ContinuationStatus, StoreConflict, StoredEvent


def terminal_request_ids(events: Sequence[StoredEvent]) -> set[str]:
    """Return all deferred tool request IDs that have reached a terminal event."""
    stop_keys = {
        (event.payload.get("background_action_id") or event.payload.get("foreground_composition_id"), event.payload.get("deferred_request_id"))
        for event in events
        if event.event_type == EventType.RUN_INTERRUPTED
    }
    stop_causes = {"completed", "error", "user_stop", "owner_cancel", "limit_reached", "shutdown"}
    terminal: set[str] = set()
    for event in events:
        request_id = event.payload.get("request_id")
        if not isinstance(request_id, str):
            continue
        if event.event_type == EventType.TOOL_DEFERRED_CANCELLED:
            terminal.add(request_id)
        elif event.event_type == EventType.TOOL_COMPLETED and event.payload.get("deferred") is True:
            terminal.add(request_id)
        elif (
            event.event_type == EventType.TOOL_INTERRUPTED
            and event.payload.get("deferred") is True
            and (
                event.payload.get("stop_cause") in stop_causes
                or (event.payload.get("background_action_id") or event.payload.get("foreground_composition_id"), request_id) in stop_keys
            )
        ):
            terminal.add(request_id)
    return terminal


def reconcile_lost_requests(
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    session_id: str,
    *,
    events: Sequence[StoredEvent] | None = None,
) -> bool:
    """Cancel deferred tool requests whose owning background or foreground driver is lost or settled.

    Returns True when at least one lost-driver cancellation sweep ran.
    """
    snapshot = host.store.deferred_tool_events(session_id) if events is None else events
    if not snapshot:
        return False
    terminal_ids = terminal_request_ids(snapshot)
    action_ids: set[tuple[Literal["background_action_id", "foreground_composition_id"], str]] = set()
    for event in snapshot:
        if (
            event.event_type != EventType.TOOL_DEFERRED
            or event.payload.get("result_delivery") != "requester"
            or event.payload.get("request_id") in terminal_ids
        ):
            continue
        background_id = event.payload.get("background_action_id")
        foreground_id = event.payload.get("foreground_composition_id")
        if isinstance(background_id, str):
            action_ids.add(("background_action_id", background_id))
        if isinstance(foreground_id, str):
            action_ids.add(("foreground_composition_id", foreground_id))
    reconciled = False
    for action_key, action_id in action_ids:
        record = host.store.background_action(action_id)
        if action_key == "foreground_composition_id":
            if record is not None and record.status is ContinuationStatus.CLAIMED and background.claim_live(record):
                continue
            if record is not None and record.status is ContinuationStatus.CANCELLED:
                status: CancellationStatus = "cancelled"
                stop_cause: StopCause | None = "owner_cancel"
                reason = "foreground composition was cancelled before its deferred tool request completed"
            elif record is not None and record.status in (ContinuationStatus.FAILED, ContinuationStatus.COMPLETED):
                status = "interrupted"
                stop_cause = "error"
                reason = "foreground driver settled before its deferred tool request reached a terminal result"
            else:
                status = "core_lost"
                stop_cause = None
                reason = "foreground composition was lost before its deferred tool request was dispatched"
            host.cancel_foreground_tool_requests(
                session_id,
                action_id,
                status=status,
                stop_cause=stop_cause,
                reason=reason,
            )
            reconciled = True
            continue
        if record is not None and record.status is ContinuationStatus.PENDING:
            continue
        if record is not None and record.status is ContinuationStatus.CLAIMED and background.claim_live(record):
            continue
        if record is None or record.status is ContinuationStatus.CLAIMED:
            status = "core_lost"
            stop_cause = None
            reason = "background script was lost before its tool request reached a terminal result"
        elif record.status is ContinuationStatus.CANCELLED:
            status = "cancelled"
            stop_cause = "owner_cancel"
            reason = "background action was cancelled before its tool request completed"
        elif record.status in (ContinuationStatus.FAILED, ContinuationStatus.COMPLETED):
            status = "interrupted"
            stop_cause = "error"
            reason = "background driver settled before its tool request reached a terminal result"
        else:
            raise StoreConflict(f"background action {action_id!r} has unknown status {record.status.value!r}")
        host.cancel_background_tool_requests(
            session_id,
            action_id,
            status=status,
            stop_cause=stop_cause,
            reason=reason,
        )
        reconciled = True
    return reconciled


def drain_pending_requests(
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    session_id: str,
) -> None:
    """Drain queued requester-delivered deferred tool requests while live background drivers remain."""
    events = host.store.deferred_tool_events(session_id)
    if not events:
        return
    reconciled = reconcile_lost_requests(host, background, session_id, events=events)
    first_pass = not reconciled
    while host.admits_fresh_work(host.store.session(session_id)):
        if first_pass:
            first_pass = False
        else:
            events = host.store.deferred_tool_events(session_id)
        if not events:
            return
        terminal_ids = terminal_request_ids(events)
        request = next(
            (
                event
                for event in events
                if event.event_type == EventType.TOOL_DEFERRED
                and event.payload.get("result_delivery") == "requester"
                and event.payload.get("request_id") not in terminal_ids
                and isinstance(event.payload.get("background_action_id"), str)
            ),
            None,
        )
        if request is None:
            return
        action_id = str(request.payload["background_action_id"])
        record = host.store.background_action(action_id)
        action_abort = background.abort_event(action_id)
        if record is None or record.status is not ContinuationStatus.CLAIMED or action_abort is None:
            reconcile_lost_requests(host, background, session_id, events=events)
            record = host.store.background_action(action_id)
            action_abort = background.abort_event(action_id)
            if record is None or record.status is not ContinuationStatus.CLAIMED or action_abort is None:
                return
        before = host.store.session(session_id).last_event_sequence
        host.drain_deferred_requests(session_id, background_action_id=action_id, action_abort=action_abort)
        current = host.store.session(session_id)
        if current.last_event_sequence <= before or not host.admits_fresh_work(current):
            return


def await_deferred_tool(
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    context: BackgroundToolContext | _ForegroundCompositionContext,
    receipt: ToolInvocationReceipt,
) -> ToolAwaitResult:
    """Block a driver until its deferred tool request reaches a terminal durable event."""
    if not isinstance(receipt, ToolInvocationReceipt):
        raise TypeError("driver tool wait requires a ToolInvocationReceipt")
    foreground = isinstance(context, _ForegroundCompositionContext)
    action_id = context.composition_id if foreground else context.action_id
    action_key = "foreground_composition_id" if foreground else "background_action_id"
    other_key = "background_action_id" if foreground else "foreground_composition_id"
    events = host.store.events(context.session_id)
    request = next(
        (event for event in events if event.event_type == EventType.TOOL_DEFERRED and event.payload.get("request_id") == receipt.request_id),
        None,
    )
    if request is None:
        raise ValueError(f"tool request {receipt.request_id!r} was not committed by this driver")
    call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
    if (
        request.payload.get(action_key) != action_id
        or request.payload.get(other_key) is not None
        or request.payload.get("requester") != context.owner
        or request.payload.get("expected_revision") != context.revision_id
        or request.payload.get("result_delivery") != "requester"
        or call.tool_call_id != receipt.request_id
        or call.tool_name != receipt.tool_name
        or request.payload.get("depth") != receipt.depth
    ):
        raise ValueError("tool request receipt does not match this driver's captured identity")
    cancel_requests = host.cancel_foreground_tool_requests if foreground else host.cancel_background_tool_requests
    while True:
        outcome = resolve_tool_outcome(host, context, request, action_id=action_id, action_key=action_key)
        if outcome is not None:
            return outcome
        record = host.store.background_action(action_id)
        if record is None:
            raise ValueError(f"driver action {action_id!r} no longer exists")
        if record.owner != context.owner or record.session_id != context.session_id:
            raise ValueError("driver action identity changed while awaiting its tool request")
        if host.closed:
            cancel_requests(
                context.session_id,
                action_id,
                status="interrupted",
                stop_cause="shutdown",
                reason="core shutdown interrupted the tool wait",
            )
        elif context.abort_signal.is_set():
            stop_cause = background.abort_cause(action_id)
            status: CancellationStatus = "cancelled" if stop_cause == "owner_cancel" else "interrupted"
            cancel_requests(
                context.session_id,
                action_id,
                status=status,
                stop_cause=stop_cause,
                reason="driver action stopped",
            )
        elif record.status is ContinuationStatus.FAILED:
            cancel_requests(
                context.session_id,
                action_id,
                status="interrupted",
                stop_cause="error",
                reason="driver action failed before completing its deferred tool wait",
            )
        elif record.status is ContinuationStatus.CANCELLED:
            cancel_requests(
                context.session_id,
                action_id,
                status="cancelled",
                stop_cause="owner_cancel",
                reason="driver action was cancelled",
            )
        elif record.status is ContinuationStatus.COMPLETED:
            cancel_requests(
                context.session_id,
                action_id,
                status="interrupted",
                stop_cause="error",
                reason="driver action completed without a terminal result for its deferred tool wait",
            )
        outcome = background.wait_for_tool_outcome(lambda: resolve_tool_outcome(host, context, request, action_id=action_id, action_key=action_key))
        if outcome is not None:
            return outcome


def resolve_tool_outcome(
    host: BackgroundExecutionHost,
    context: BackgroundToolContext | _ForegroundCompositionContext,
    request: StoredEvent,
    *,
    action_id: str,
    action_key: str,
) -> ToolAwaitResult | None:
    """Decode one completed, interrupted, or cancelled deferred request event sequence."""
    request_id = str(request.payload["request_id"])
    request_call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
    events = host.store.events(context.session_id, after_sequence=request.sequence)
    tool_event = next(
        (
            event
            for event in events
            if event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}
            and event.payload.get("deferred") is True
            and event.payload.get("request_id") == request_id
            and event.payload.get(action_key) == action_id
        ),
        None,
    )
    cancellation = next(
        (
            event
            for event in events
            if event.event_type == EventType.TOOL_DEFERRED_CANCELLED
            and event.payload.get("request_id") == request_id
            and event.payload.get(action_key) == action_id
        ),
        None,
    )
    if (
        tool_event is not None
        and tool_event.event_type == EventType.TOOL_INTERRUPTED
        and tool_event.payload.get("stop_cause") is None
        and cancellation is not None
        and not any(
            event.event_type == EventType.RUN_INTERRUPTED
            and event.payload.get("deferred_request_id") == request_id
            and event.payload.get(action_key) == action_id
            for event in events
        )
    ):
        tool_event = None
    if tool_event is not None:
        if wire_object(tool_event.payload["call"], "deferred result call") != wire_object(request.payload["call"], "deferred request call"):
            raise ValueError("deferred terminal result changed its request call")
        if tool_event.event_type == EventType.TOOL_INTERRUPTED:
            stop_event = next(
                (
                    event
                    for event in events
                    if event.event_type == EventType.RUN_INTERRUPTED
                    and event.payload.get("deferred_request_id") == request_id
                    and event.payload.get(action_key) == action_id
                ),
                None,
            )
            stop_cause_value = tool_event.payload.get("stop_cause")
            stop_event_cause = stop_event.payload.get("stop_cause") if stop_event is not None else None
            if is_stop_cause(stop_cause_value):
                stop_cause: StopCause | None = stop_cause_value
            elif is_stop_cause(stop_event_cause):
                stop_cause = stop_event_cause
            else:
                return None
            budget_value = tool_event.payload.get("budget_exhaustion")
            if budget_value is None and stop_event is not None:
                budget_value = stop_event.payload.get("budget_exhaustion")
            terminal_sequence = tool_event.sequence if stop_event is None else stop_event.sequence
        else:
            stop_cause = None
            budget_value = None
            terminal_sequence = tool_event.sequence
        raw_result = wire_object(tool_event.payload["result"], "deferred tool result")
        result = decode_tool_result(raw_result)
        if result.tool_name != request_call.tool_name:
            raise ValueError("deferred terminal result changed its tool identity")
        reference = result.result_reference
        if reference is not None:
            try:
                canonical = read_artifact_content(reference, host.artifact_page)
                complete = decode_tool_result(wire_object(json.loads(canonical), "canonical tool result"))
                if complete.tool_name != request_call.tool_name:
                    raise ValueError("canonical tool result changed tool identity")
                result = replace(complete, result_reference=reference)
            except Exception as exc:
                raise RuntimeError(f"complete result for tool request {request_id!r} could not be hydrated: {exc}") from exc
        budget = BudgetExhaustion.from_payload(budget_value)
        if tool_event.event_type == EventType.TOOL_COMPLETED:
            status: Literal["completed", "interrupted", "cancelled", "core_lost", "budget_exhausted"] = "completed"
        elif stop_cause == "limit_reached" and budget is not None:
            status = "budget_exhausted"
        elif stop_cause in {"user_stop", "owner_cancel"}:
            status = "cancelled"
        else:
            status = "interrupted"
        return ToolAwaitResult(
            request_id=request_id,
            owner=context.owner,
            action_id=action_id,
            session_id=context.session_id,
            revision_id=context.revision_id,
            tool_name=result.tool_name,
            status=status,
            result=result,
            terminal_sequence=terminal_sequence,
            stop_cause=stop_cause,
            budget_exhaustion=budget,
            execution=result.execution if isinstance(result, ToolFailure) else None,
        )
    if cancellation is None:
        return None
    payload = cancellation.payload
    if (
        payload.get(action_key) != action_id
        or payload.get("owner") != context.owner
        or payload.get("revision_id") != context.revision_id
        or payload.get("tool_name") != request_call.tool_name
    ):
        raise ValueError("deferred tool cancellation changed its owner, revision, or driver identity")
    status_value = payload.get("status")
    if not is_cancellation_status(status_value):
        raise ValueError("deferred tool cancellation event has an unknown terminal status")
    raw_stop_cause = payload.get("stop_cause")
    stop_cause = raw_stop_cause if is_stop_cause(raw_stop_cause) else None
    return ToolAwaitResult(
        request_id=request_id,
        owner=context.owner,
        action_id=action_id,
        session_id=context.session_id,
        revision_id=context.revision_id,
        tool_name=request_call.tool_name,
        status=status_value,
        result=None,
        terminal_sequence=cancellation.sequence,
        stop_cause=stop_cause,
        budget_exhaustion=BudgetExhaustion.from_payload(payload.get("budget_exhaustion")),
        execution=execution_from_payload(payload.get("execution")),
    )
