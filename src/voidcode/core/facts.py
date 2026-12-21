"""Project committed events into SDK facts for delivery, replay and history."""

import hashlib
import math
from collections.abc import Mapping, Sequence
from typing import Annotated, TypedDict, assert_never

from pydantic import Field

from voidcode.sdk.hooks import (
    ApprovalRequestedFact,
    ChildSpawnedFact,
    ContextProjectedFact,
    InvocationFinishedFact,
    ObservedFactKind,
    PluginFact,
    RunFinishedFact,
    RunRequestedFact,
    RunStatus,
    StopCause,
    UsageFact,
    is_stop_cause,
)
from voidcode.sdk.json_values import canonical_json, decode_payload
from voidcode.sdk.provider import ProviderTokenUsage
from voidcode.sdk.services import BudgetExhaustion
from voidcode.sdk.tools import Change, ReadObservation, ToolEffect, required_str

from .events import EventType
from .storage.store import StoredEvent

FACT_EVENT_TYPES: dict[EventType, ObservedFactKind] = {
    EventType.MODEL_TURN: UsageFact.kind,
    EventType.PROVIDER_INTERRUPTED: UsageFact.kind,
    EventType.MODEL_QUERY: UsageFact.kind,
    EventType.TOOL_COMPLETED: InvocationFinishedFact.kind,
    EventType.TOOL_INTERRUPTED: InvocationFinishedFact.kind,
    EventType.RUN_COMPLETED: RunFinishedFact.kind,
    EventType.RUN_FAILED: RunFinishedFact.kind,
    EventType.RUN_INTERRUPTED: RunFinishedFact.kind,
    EventType.USER_MESSAGE: RunRequestedFact.kind,
    EventType.RUN_RESUMED: RunRequestedFact.kind,
    EventType.APPROVAL_REQUESTED: ApprovalRequestedFact.kind,
    EventType.CHILD_SPAWNED: ChildSpawnedFact.kind,
    EventType.WINDOW_PROJECTED: ContextProjectedFact.kind,
}


class _InvocationMetadata(TypedDict):
    """All recorded fields are required, even where SDK constructors allow defaults."""

    owner: str
    effects: tuple[ToolEffect, ...]
    semantics: tuple[str, ...]
    model: str | None
    argument_bytes: Annotated[int, Field(ge=0)]
    result_bytes: Annotated[int, Field(ge=0)]
    truncated: bool
    partial: bool
    error_kind: str | None
    has_retry_guidance: bool
    reads: tuple[ReadObservation, ...]
    changes: tuple[Change, ...] | None
    resource_paths: tuple[str, ...]


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _logical_turn(event: StoredEvent) -> str:
    value = event.payload.get("logical_turn", "")
    if not isinstance(value, str):
        raise ValueError("logical_turn must be a string")
    return value


def _count(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _optional_number(payload: Mapping[str, object], field: str) -> float | None:
    value = payload.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite non-negative number or null")
    return float(value)


def _elapsed_seconds(event: StoredEvent) -> float | None:
    ms = _optional_number(event.payload, "elapsed_ms")
    return ms / 1000 if ms is not None else None


def _provider_intent(event: StoredEvent, events: Sequence[StoredEvent]) -> StoredEvent:
    dispatch = _count(event.payload.get("dispatch_sequence"), "dispatch_sequence", minimum=1)
    if events and dispatch < event.sequence:
        index = dispatch - events[0].sequence
        if 0 <= index < len(events):
            candidate = events[index]
            if candidate.sequence == dispatch and candidate.session_id == event.session_id and candidate.event_type == EventType.PROVIDER_INTENT:
                return candidate
    raise ValueError(f"usage fact at sequence {event.sequence} has no provider intent at {dispatch}")


def _usage_fact(event: StoredEvent, events: Sequence[StoredEvent]) -> UsageFact:
    query = event.event_type == EventType.MODEL_QUERY
    intent = event if query else _provider_intent(event, events)
    owner: str | None = None
    usage: ProviderTokenUsage | None = None
    cost: float | None = None
    allocation: Mapping[str, object] = {}
    if query:
        raw_usage = event.payload.get("usage")
        if raw_usage is not None:
            usage = decode_payload(ProviderTokenUsage, _mapping(raw_usage, "usage"), "usage")
        if event.payload.get("owner") is not None:
            owner = required_str(event.payload["owner"], "owner")
        cost = _optional_number(event.payload, "cost_usd")
    else:
        raw_allocation = intent.payload.get("projection_allocation")
        if raw_allocation is not None:
            allocation = _mapping(raw_allocation, "projection_allocation")
        if event.event_type == EventType.MODEL_TURN:
            result = _mapping(event.payload.get("result"), "model turn result")
            raw_usage = result.get("usage")
            if raw_usage is not None:
                usage = decode_payload(ProviderTokenUsage, _mapping(raw_usage, "usage"), "usage")
                cost = usage.cost_usd

    def tokens(field: str, *, minimum: int = 1) -> int | None:
        value = allocation.get(field)
        return None if value is None else _count(value, field, minimum=minimum)

    return UsageFact(
        event.session_id,
        event.run_id,
        event.revision_id,
        _logical_turn(intent),
        event.sequence,
        dispatch_sequence=intent.sequence,
        provider_name=required_str(intent.payload.get("provider"), "provider"),
        model_name=required_str(intent.payload.get("model"), "model"),
        usage=usage,
        elapsed_seconds=_elapsed_seconds(event),
        cost_usd=cost,
        input_limit_tokens=tokens("limit_tokens"),
        context_window=tokens("context_window"),
        source="model_query" if query else "turn",
        owner=owner,
        stored_estimate_tokens=tokens("stored_estimate_tokens", minimum=0),
    )


def _invocation_fact(event: StoredEvent) -> InvocationFinishedFact:
    call = _mapping(event.payload.get("call"), "invocation call")
    result = _mapping(event.payload.get("result"), "invocation result")
    tool_name = required_str(call.get("tool_name"), "tool_name")
    call_id = call.get("tool_call_id")
    if call_id is not None and not isinstance(call_id, str):
        raise ValueError("tool_call_id must be a string or null")
    status = result.get("status")
    if status not in ("ok", "error"):
        raise ValueError("invocation fact requires an ok or error status")
    error = result.get("error")
    if error is not None and not isinstance(error, str):
        raise ValueError("invocation error must be a string or null")
    deferred = event.payload.get("deferred", False)
    if type(deferred) is not bool:
        raise ValueError("deferred must be a boolean")
    batch = event.payload.get("batch_sequence")
    batch_sequence = None if batch is None else _count(batch, "batch_sequence", minimum=1)
    args = call.get("arguments")
    digest = None if args is None else hashlib.sha256(canonical_json(_mapping(args, "arguments")).encode()).hexdigest()
    interrupted = event.event_type == EventType.TOOL_INTERRUPTED
    raw = _mapping(event.payload.get("fact_metadata"), "invocation fact metadata")
    try:
        recorded = decode_payload(_InvocationMetadata, raw, "invocation fact metadata")
    except ValueError as exc:
        raise ValueError(f"invalid invocation fact metadata at sequence {event.sequence}: {exc}") from exc
    return InvocationFinishedFact(
        event.session_id,
        event.run_id,
        event.revision_id,
        _logical_turn(event),
        event.sequence,
        tool_name=tool_name,
        tool_call_id=call_id,
        status="error" if interrupted or status == "error" else "ok",
        error=error,
        arguments_digest=digest,
        batch_sequence=None if deferred else batch_sequence,
        interrupted=interrupted,
        **recorded,
    )


def fact_for_event(ev: StoredEvent, events: Sequence[StoredEvent]) -> PluginFact | None:
    """Project one event. The contiguous source window must contain any referenced provider intent."""
    kind = FACT_EVENT_TYPES.get(ev.event_type)
    if kind is None:
        return None
    required_str(ev.session_id, "session_id")
    required_str(ev.revision_id, "revision_id")
    _count(ev.sequence, "event_sequence", minimum=1)
    # A reservation cancelled before its first run is only a child lifecycle record.
    if (
        ev.event_type == EventType.RUN_INTERRUPTED
        and ev.run_id == ""
        and ev.payload.get("stop_cause") == "owner_cancel"
        and ev.payload.get("eligible_owners") in ((), [])
    ):
        return None
    required_str(ev.run_id, "run_id")
    if kind == "usage":
        return _usage_fact(ev, events)
    if kind == "invocation_finished":
        return _invocation_fact(ev)

    identity = (ev.session_id, ev.run_id, ev.revision_id, _logical_turn(ev), ev.sequence)
    if kind == "run_finished":
        status: RunStatus
        cause: StopCause
        if ev.event_type == EventType.RUN_INTERRUPTED:
            raw = ev.payload.get("stop_cause")
            if not is_stop_cause(raw):
                raise ValueError(f"interrupted run event at {ev.sequence} has an invalid stop_cause")
            status, cause = "interrupted", raw
        elif ev.event_type == EventType.RUN_FAILED:
            status, cause = "failed", "error"
        else:
            status, cause = "completed", "completed"
        return RunFinishedFact(
            *identity,
            status=status,
            stop_cause=cause,
            elapsed_seconds=_elapsed_seconds(ev),
            budget_exhaustion=BudgetExhaustion.from_payload(ev.payload.get("budget_exhaustion")),
        )
    if kind == "run_requested":
        resumed = ev.event_type == EventType.RUN_RESUMED
        trigger = ev.payload.get("trigger", "resume" if resumed else "continuation" if ev.payload.get("continuation_id") is not None else "user")
        if not isinstance(trigger, str) or trigger not in ("user", "followup", "continuation", "resume"):
            raise ValueError(f"invalid run trigger: {trigger!r}")
        return RunRequestedFact(*identity, resumed=resumed, trigger=trigger)
    if kind == "approval_requested":
        return ApprovalRequestedFact(*identity, request_id=required_str(ev.payload.get("request_id"), "request_id"))
    if kind == "child_spawned":
        return ChildSpawnedFact(*identity, child_session_id=required_str(ev.payload.get("child_session_id"), "child_session_id"))
    if kind == "context_projected":
        return ContextProjectedFact(
            *identity,
            owner=required_str(ev.payload.get("owner"), "owner"),
            covered_bytes=_count(ev.payload.get("covered_bytes"), "covered_bytes"),
            dropped_bytes=_count(ev.payload.get("dropped_bytes"), "dropped_bytes"),
        )
    assert_never(kind)
