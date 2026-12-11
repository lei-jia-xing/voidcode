"""Ask and foreground-composition suspension parking during tool execution."""

from __future__ import annotations

import time
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from ...sdk.ask import AskRequest, AskRequestDraft
from ...sdk.codec import encode_tool_call
from ...sdk.foreground import CompositionDraft, CompositionNestedRefused
from ...sdk.suspend import SuspendPark
from ...sdk.tools import ToolCall, ToolFailure
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import RewriteStep, _Execution, wire_object
from ..plugins import EffectiveTool, ToolSuspension
from ..plugins._contracts import FrozenStaged
from ..storage.store import (
    BACKGROUND_ACTION_SOURCE,
    MAX_CONTINUATION_PAYLOAD_BYTES,
    CheckpointKind,
    EventDraft,
    SessionStatus,
    StagedContinuationDraft,
    canonical_json,
)
from ._tool_contracts import (
    AskParkDecision,
    AskParkState,
    ToolExecutionHost,
    decide_ask_park,
    staged_budget_updates,
)
from ._tool_reporting import report_staged_failure, report_tool_result

if TYPE_CHECKING:
    from .turn_execution import CoreResult


def park_suspended_tool(
    host: ToolExecutionHost,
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
    """Commit one suspended tool's park (event + binding + waiting), or refuse it visibly.

    ``call`` is the effective call that ran; every rejection report keeps the
    durable ``call`` as the original request (batch validators match on it) with
    ``effective_call``/``rewrites`` recorded alongside.
    """
    cursor = execution.cursor
    staged = suspension.staged
    if effective_abort.cancelled:
        return host.stop(execution, "tool invocation was cancelled", stop_cause=effective_abort.stop_cause or "user_stop")
    park = suspension.park
    if park.park_kind == "composition":
        return _park_foreground_composition(
            host,
            execution,
            call,
            effective,
            park,
            staged,
            origin_visible_tools=origin_visible_tools,
            origin_readonly=origin_readonly,
            original_call=original_call,
            rewrites=rewrites,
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
        report_staged_failure(host, execution, call, rejection, staged, original_call=original_call, rewrites=rewrites)
        return None
    draft = AskRequestDraft.from_payload(wire_object(park.intent.get("draft"), "suspend ask draft"))
    raw_key = park.intent.get("idempotency_key")
    idempotency_key = raw_key if isinstance(raw_key, str) and raw_key else None
    request_id = uuid4().hex
    request = AskRequest(
        request_id=request_id,
        session_id=execution.session.session_id,
        revision_id=host.revision_id,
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
    budgets = staged_budget_updates(staged.staged_budget, default_owner=effective.owner)
    cursor.ask_request_id = request_id
    host.commit(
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
        staged_budgets=budgets,
        observer_receipts=staged.staged_observer_receipts,
        checkpoint_bindings=(("ask_sequence", EventType.ASK_REQUESTED),),
    )
    return host.result(execution, pending_ask=envelope)


def _park_foreground_composition(
    host: ToolExecutionHost,
    execution: _Execution,
    call: ToolCall,
    effective: EffectiveTool,
    park: SuspendPark,
    staged: FrozenStaged,
    *,
    origin_visible_tools: tuple[str, ...],
    origin_readonly: bool,
    original_call: ToolCall | None = None,
    rewrites: tuple[RewriteStep, ...] = (),
) -> CoreResult | None:
    cursor = execution.cursor
    if cursor.composition_sequence is not None or cursor.composition_id is not None:
        rejection = str(CompositionNestedRefused("session already holds a foreground composition"))
        report_staged_failure(host, execution, call, rejection, staged, original_call=original_call, rewrites=rewrites)
        return None
    if execution.interaction == "unattended":
        report_staged_failure(
            host,
            execution,
            call,
            "foreground composition is unsupported while unattended",
            staged,
            original_call=original_call,
            rewrites=rewrites,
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
    revision_id = host.revision_id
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
    # The action's call is the identity binding the background driver validates
    # against the tool intent's original call; the executed (possibly rewritten)
    # call travels alongside as audit, never as the binding.
    action = {
        "kind": "foreground_composition",
        "composition_id": composition_id,
        "draft": draft.as_payload(),
        "call": encode_tool_call(original_call if original_call is not None else call),
        "tool_name": call.tool_name,
        "intent_sequence": cursor.intent_sequence,
        "run_id": execution.run_id,
        "revision_id": revision_id,
        "owner": effective.owner,
        "root_action_id": cursor.root_id,
    }
    if rewrites:
        action["effective_call"] = encode_tool_call(call)
        action["rewrites"] = [step.as_payload() for step in rewrites]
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
        report_tool_result(
            host,
            execution,
            call,
            ToolFailure(call.tool_name, f"foreground composition payload exceeds the {MAX_CONTINUATION_PAYLOAD_BYTES}-byte durable limit"),
            original_call=original_call,
            rewrites=rewrites,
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
    budgets = staged_budget_updates(staged.staged_budget, default_owner=effective.owner)
    cursor.composition_id = composition_id
    cursor.composition_owner = effective.owner
    host.commit(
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
        staged_budgets=budgets,
        observer_receipts=staged.staged_observer_receipts,
        checkpoint_bindings=(("composition_sequence", EventType.COMPOSITION_REQUESTED),),
    )
    return host.result(execution, pending_composition=envelope)
