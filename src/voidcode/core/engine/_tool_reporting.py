"""Tool result reporting, fact-metadata projection, and batch interruption settlement."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict

from ...sdk._client_gate_models import RewriteStep
from ...sdk.codec import decode_provider_result, encode_tool_call, encode_tool_result
from ...sdk.json_values import canonical_json_size
from ...sdk.resources import TOOL_DOCUMENTATION_BODY_TYPE, documented_tool_name
from ...sdk.services import BudgetExhaustion
from ...sdk.tools import ToolCall, ToolEffect, ToolFailure, ToolResult, ToolSuccess, UnconfirmedStop
from ..coverage import _target_paths, canonical_path
from ..events import EventType
from ..execution import _Execution, committed_event, pending_tool_call
from ..plugins import EMPTY_STAGED, FrozenStaged
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    SessionStatus,
    StoredEvent,
)
from ._tool_contracts import (
    ToolExecutionHost,
    effective_workspace,
    merge_result_changes,
)


def _documented_tool_names(body: object) -> tuple[str, ...]:
    if not isinstance(body, Mapping) or body.get("type") != TOOL_DOCUMENTATION_BODY_TYPE:
        return ()
    raw_names = body.get("tool_names")
    if raw_names is not None:
        if not isinstance(raw_names, (list, tuple)) or not all(isinstance(item, str) and item for item in raw_names):
            return ()
        return tuple(dict.fromkeys(raw_names))
    single = documented_tool_name(body)
    return (single,) if single is not None else ()


def report_tool_result(
    host: ToolExecutionHost,
    execution: _Execution,
    call: ToolCall,
    result: ToolResult,
    *,
    interrupted: bool = False,
    staged: FrozenStaged = EMPTY_STAGED,
    budget_exhaustion: BudgetExhaustion | None = None,
    pinned_run_id: str | None = None,
    enforce_pin: bool = False,
    prefix_events: tuple[EventDraft, ...] = (),
    ask_answer_guard: str | None = None,
    elapsed_ms: int | None = None,
    original_call: ToolCall | None = None,
    rewrites: tuple[RewriteStep, ...] = (),
) -> None:
    """Report tool completion and commit. Durable ``call`` is the original request."""
    result = merge_result_changes(result, staged.observations)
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
    with host.dispatch(f"tool_definition:{call.tool_name}") as snapshot:
        bindings = (execution.catalog or snapshot.catalog).bindings
        binding = bindings.get(call.tool_name)
        definition = binding.definition if binding else None
        snapshot_owner = binding.owner if binding else ""
    declaration = intent.payload if intent is not None else {}
    effects = declaration.get("effects") if intent is not None else (sorted(item.value for item in definition.effects) if definition else [])
    if not isinstance(effects, (list, tuple)):
        raise ValueError("tool intent lacks recorded effects")
    diagnostic = result.diagnostics if isinstance(result, ToolFailure) else None
    committed_result, result_bytes, projection_content_clipped = host.prepare_report(result)
    model_event = next(
        (event for event in reversed(execution.events) if event.sequence == batch_sequence and event.event_type == EventType.MODEL_TURN), None
    )
    metadata: dict[str, object] = {
        "semantics": declaration["semantics"] if intent is not None else [],
        "model": model_event.payload.get("model") if model_event is not None else None,
        "argument_bytes": canonical_json_size(call.arguments),
        "result_bytes": result_bytes,
        "truncated": result.output.bounds.truncated or (projection_content_clipped and not requester_only),
        "partial": result.output.bounds.partial,
        "error_kind": diagnostic.kind if diagnostic else None,
        "has_retry_guidance": bool(diagnostic and diagnostic.guidance),
        "reads": [],
        "owner": declaration["owner"] if intent is not None else snapshot_owner,
        "effects": effects,
    }
    workspace_path, _ = effective_workspace(execution, host.workspace)
    paths = [item.path for item in result.coverage] if isinstance(result, ToolSuccess) else []
    paths.extend(item.path for item in result.changes)
    paths.extend(item.old_path for item in result.changes if item.old_path is not None)
    if definition is not None:
        paths.extend(_target_paths(workspace_path, call.arguments, definition.path_argument_keys))
    if isinstance(result, ToolSuccess):
        metadata["reads"] = [
            {
                **item.as_payload(),
                "path": canonical_path(workspace_path, item.path),
                "clipped": item.clipped or (projection_content_clipped and not requester_only),
            }
            for item in result.coverage
        ]
    changes = [
        {
            **item.as_payload(),
            "path": canonical_path(workspace_path, item.path),
            "old_path": canonical_path(workspace_path, item.old_path) if item.old_path is not None else None,
        }
        for item in result.changes
    ]
    metadata["changes"] = None if ToolEffect.EXECUTE in effects and staged.observations is None and not changes else changes
    metadata["resource_paths"] = sorted({str((workspace_path / path).resolve()) for path in paths if "://" not in path})
    if deferred:
        cursor.deferred_sequence = None
        cursor.deferred_depth = 0
        cursor.abandon_batch = False
    else:
        cursor.next_call += 1
        batch = committed_event(execution, batch_sequence or 0, EventType.MODEL_TURN)
        turn = decode_provider_result(batch.object_field("result"))
        if cursor.next_call == len(turn.tool_calls):
            cursor.batch_sequence = None
            cursor.next_call = 0
            cursor.abandon_batch = False
    reported_call = original_call if original_call is not None else call
    encoded_result = encode_tool_result(committed_result)
    payload: dict[str, object] = {
        "batch_sequence": batch_sequence,
        "call": encode_tool_call(reported_call),
        "result": encoded_result,
        "fact_metadata": metadata,
        "icon": declaration.get("icon") if intent is not None else ({"glyph": definition.icon.glyph} if definition and definition.icon else None),
        "logical_turn": execution.cursor.logical_turn,
    }
    if isinstance(committed_result, ToolSuccess) and not requester_only and not metadata["truncated"] and not metadata["partial"]:
        names = _documented_tool_names(encoded_result.get("body"))
        if names and execution.catalog is not None:
            digests = [
                documented.digest
                for name in names
                if (documented := execution.catalog.visible.get(name)) is not None and documented.definition.deferred
            ]
            if len(digests) == 1:
                payload["documented_tool_digest"] = digests[0]
            elif digests:
                payload["documented_tool_digests"] = digests
    if reported_call != call or rewrites:
        payload["effective_call"] = encode_tool_call(call)
    if rewrites:
        payload["rewrites"] = [step.as_payload() for step in rewrites]
    if execution.hook_transforms:
        payload["hook_transforms"] = [item.as_payload() for item in execution.hook_transforms]
        execution.hook_transforms = ()
    if deferred:
        assert request is not None
        payload["deferred"] = True
        payload["request_id"] = request.payload["request_id"]
        payload["depth"] = request.payload["depth"]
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
    all_events = prefix_events + (report_event,) + staged.events
    budgets = staged.budget_updates(default_owner=snapshot_owner)

    host.commit_pipeline.commit(
        execution,
        SessionStatus.RUNNING,
        CheckpointKind.READY,
        *all_events,
        staged_state=staged.state,
        staged_continuations=staged.continuations,
        staged_cancellations=staged.cancellations,
        staged_budgets=budgets,
        observer_receipts=staged.observer_receipts,
        pinned_run_id=pinned_run_id,
        enforce_pin=enforce_pin,
        ask_answer_guard=ask_answer_guard,
    )


def report_staged_failure(
    host: ToolExecutionHost,
    execution: _Execution,
    call: ToolCall,
    message: str,
    staged: FrozenStaged,
    *,
    original_call: ToolCall | None = None,
    rewrites: tuple[RewriteStep, ...] = (),
) -> None:
    """Commit one failure result carrying the suspension's staged state/events."""
    report_tool_result(
        host,
        execution,
        call,
        ToolFailure(call.tool_name, message),
        staged=staged,
        original_call=original_call,
        rewrites=rewrites,
    )


def interrupt_tool_batch(
    host: ToolExecutionHost,
    execution: _Execution,
    *,
    budget_exhaustion: BudgetExhaustion | None = None,
    pinned_run_id: str | None = None,
    enforce_pin: bool = False,
    prefix_events: tuple[EventDraft, ...] = (),
    ask_answer_guard: str | None = None,
) -> None:
    """Settle remaining tools in the active batch with unconfirmed stop failure."""
    first = execution.cursor.intent_sequence is not None
    bridge_request = execution.cursor.composition_id is not None and execution.cursor.deferred_sequence is not None
    execution.cursor.abandon_batch = True
    pending_prefix = prefix_events
    pending_ask_guard = ask_answer_guard
    while execution.cursor.batch_sequence is not None or execution.cursor.deferred_sequence is not None:
        _, call = pending_tool_call(execution)
        message = (
            "execution was interrupted; external effects are unknown; not replayed" if first else "not executed: prior batch member was interrupted"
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
        report_tool_result(
            host,
            execution,
            call,
            result,
            interrupted=True,
            budget_exhaustion=budget_exhaustion if bridge_request and first else None,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            prefix_events=pending_prefix,
            ask_answer_guard=pending_ask_guard,
        )
        pending_prefix = ()
        pending_ask_guard = None
        first = False
