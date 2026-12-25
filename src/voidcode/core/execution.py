"""Committed execution projection shared by the engine and its collaborators.

`_Cursor` is the checkpointed position inside one run, `_Execution` is the
in-memory view of that run used while it is driven, and `committed_event` is
the one strict lookup into an execution's committed event prefix. These are
plain data plus one invariant; they own no store, lock, or provider handle.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..sdk.codec import decode_provider_result, decode_tool_call, encode_tool_call
from ..sdk.hooks import StopCause
from ..sdk.json_values import json_wire_object
from ..sdk.services import BudgetExhaustion
from ..sdk.tools import ToolCall
from .coverage import ProjectionAllocation
from .events import EventType
from .storage.store import EventDraft, SessionRecord, StoredEvent

if TYPE_CHECKING:
    from .plugins import CatalogSnapshot


_PARKED_INTERVENING_TYPES = frozenset(
    {
        EventType.COMMAND_COMPLETED,
        EventType.CONFIRMATION_REQUESTED,
        EventType.CONFIRMATION_DECIDED,
        EventType.COMPOSITION_SETTLED,
        EventType.CHILD_SPAWNED,
        EventType.CHILD_RESERVED,
        EventType.CHILD_FINISHED,
        EventType.FOLLOWUP_QUEUED,
        EventType.FOLLOWUP_WITHDRAWN,
        EventType.FOLLOWUP_CANCELLED,
        EventType.MODEL_QUERY,
        EventType.TOOL_DEFERRED,
        EventType.TOOL_PROGRESS,
        EventType.PROVIDER_PROGRESS,
        EventType.PROVIDER_RETRY,
        EventType.OBSERVER_ERROR,
        EventType.PLUGIN_NOTICE,
        EventType.WINDOW_PROJECTED,
        EventType.PROVIDER_INTERRUPTED,
        EventType.ACTIVATION_REQUESTED,
        EventType.ACTIVATION_COMMITTED,
        EventType.ACTIVATION_FAILED,
        EventType.SESSION_ARCHIVED,
        EventType.SESSION_UNARCHIVED,
    }
)


def is_parked_intervening(event: StoredEvent) -> bool:
    """Whether an event may legitimately appear after a parked checkpoint."""
    return event.event_type in _PARKED_INTERVENING_TYPES or event.event_type.startswith("plugin.")


def wire_object(value: object, what: str) -> Mapping[str, object]:
    """Require a JSON object from a durable payload, failing visibly when malformed."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a JSON object")
    return json_wire_object(value)


@dataclass(frozen=True, slots=True)
class RewriteStep:
    """One mutating gate's rewrite of a tool call, as recorded durably.

    ``arguments`` are the arguments *after* this gate rewrote the call, so the full
    chain original → step → … → effective is replayable from the intent event alone.
    """

    owner: str
    arguments: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError("rewrite step owner must be a non-empty string")
        object.__setattr__(self, "arguments", wire_object(self.arguments, "rewrite step arguments"))

    def as_payload(self) -> dict[str, object]:
        return {"owner": self.owner, "arguments": json_wire_object(self.arguments)}

    @staticmethod
    def from_payload(payload: object) -> RewriteStep:
        raw = wire_object(payload, "rewrite step")
        owner = raw.get("owner")
        if not isinstance(owner, str) or not owner:
            raise ValueError("rewrite step owner must be a non-empty string")
        return RewriteStep(owner=owner, arguments=wire_object(raw.get("arguments"), "rewrite step arguments"))


@dataclass(frozen=True, slots=True)
class HookTransform:
    """One post-tool output replacement applied inside a governed invocation."""

    owner: str

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError("hook transform owner must be a non-empty string")

    def as_payload(self) -> dict[str, object]:
        return {"owner": self.owner}


def _rewrite_steps(payload: Mapping[str, object]) -> tuple[RewriteStep, ...]:
    raw = payload.get("rewrites")
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError("durable rewrites must be a list")
    return tuple(RewriteStep.from_payload(item) for item in raw)


class _EventReader(Protocol):
    def events(self, session_id: str, *, after_sequence: int = 0, limit: int | None = 200) -> Sequence[StoredEvent]: ...


def bound_session_events(store: _EventReader, session: SessionRecord) -> list[StoredEvent]:
    """Read ``0..session.last_event_sequence`` so the in-memory prefix matches the snapshot tip."""
    if not session.last_event_sequence:
        return []
    return list(store.events(session.session_id, limit=session.last_event_sequence))


class _Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    batch_sequence: int | None = Field(default=None, ge=1)
    next_call: int = Field(default=0, ge=0)
    intent_sequence: int | None = Field(default=None, ge=1)
    approval_sequence: int | None = Field(default=None, ge=1)
    ask_sequence: int | None = Field(default=None, ge=1)
    ask_request_id: str | None = None
    composition_sequence: int | None = Field(default=None, ge=1)
    composition_id: str | None = None
    composition_owner: str | None = None
    foreground_resume_payload: dict[str, object] | None = None
    foreground_resume_run_id: str | None = None
    deferred_sequence: int | None = Field(default=None, ge=1)
    deferred_depth: int = Field(default=0, ge=0)
    deferred_origin_tools: tuple[str, ...] | None = None
    deferred_origin_readonly: bool | None = None
    deferred_authority_missing: bool = False
    deferred_only: bool = False
    #: Optional provider-turn cap for this logical run; independent of shared root actions.
    max_steps: int | None = None
    step: int = Field(default=0, ge=0)
    abandon_batch: bool = False
    continuation_id: str | None = None
    logical_turn: str = ""
    stop_cause: StopCause | None = None
    initial_root_budget: int | None = Field(default=None, ge=0)
    root_id: str = ""
    #: Optional per-child model override captured at spawn birth (never from workspace files).
    model_override: str | None = None

    @field_validator("deferred_origin_tools", mode="before")
    @classmethod
    def _decode_deferred_origin_tools(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


@dataclass(slots=True)
class _Execution:
    session: SessionRecord
    cursor: _Cursor
    events: list[StoredEvent]
    run_id: str
    lifecycle_started: bool = False
    ephemeral_steering: list[str] = field(default_factory=list)
    projection_allocation: ProjectionAllocation | None = None
    allocation_ineffective_tools: int = 0
    #: Pinned from the provider request through its native tool batch.
    catalog: CatalogSnapshot | None = None
    #: Request-scoped interaction declaration for this drive (D3): None means
    #: interactive. Unattended drives refuse ask and approval parks at the
    #: park-commit site with a typed ToolFailure and continue. Ephemeral:
    #: never checkpointed, re-declared by every run/resume entry.
    interaction: Literal["interactive", "unattended"] | None = None
    #: Ephemeral single-drive continuation counter for non-terminal ``pause_turn`` responses.
    paused_turn_continuations: int = 0
    #: Accepted child yield output staged to complete the active delegated run normally.
    accepted_yield_output: str | None = None
    #: Post-tool output replacements applied to the result currently being reported
    #: (governance-staged, consumed and cleared by result reporting).
    hook_transforms: tuple[HookTransform, ...] = ()
    #: Child await request ids already reminded once in this drive to prevent turn loops.
    reminded_parent_awaits: set[str] = field(default_factory=set)
    #: Ephemeral guard capping automatic ``context_limit`` recovery to one retry per logical turn.
    overflow_recovered: bool = False


def committed_event(execution: _Execution, sequence: int, kind: str) -> StoredEvent:
    """Return the exact committed event at a checkpoint reference, or fail closed."""
    if sequence < 1 or sequence > len(execution.events):
        raise ValueError("checkpoint references a missing event")
    event = execution.events[sequence - 1]
    if event.sequence != sequence or event.event_type != kind:
        raise ValueError("checkpoint references the wrong event kind")
    return event


def pending_tool_call(execution: _Execution) -> tuple[StoredEvent, ToolCall]:
    """Resolve the tool call named by the execution's current checkpoint."""
    cursor = execution.cursor
    if cursor.deferred_sequence is not None:
        event = committed_event(execution, cursor.deferred_sequence, EventType.TOOL_DEFERRED)
        return event, decode_tool_call(event.object_field("call"))
    if cursor.batch_sequence is None:
        raise ValueError("checkpoint has no pending batch")
    event = committed_event(execution, cursor.batch_sequence, EventType.MODEL_TURN)
    turn = decode_provider_result(event.object_field("result"))
    if cursor.next_call >= len(turn.tool_calls):
        raise ValueError("checkpoint is outside its native batch")
    return event, turn.tool_calls[cursor.next_call]


@dataclass(frozen=True, slots=True)
class ApprovalRequestPayload:
    """Typed boundary projection decoded from one committed ``core.approval_requested`` event.

    ``encoded_call`` is the call the user is asked to approve (the effective call after
    any gate rewrite); ``original_call`` is the model-issued call it must still match at
    resume, and ``rewrites`` is the durable rewrite chain that produced it.
    """

    request_id: str
    batch_sequence: int
    encoded_call: Mapping[str, object]
    definition_digest: str
    target_id: str
    original_call: Mapping[str, object] | None = None
    rewrites: tuple[RewriteStep, ...] = ()
    #: Admitted tool-policy owner whose ``Ask`` parked this call, with its question/preview.
    policy_owner: str | None = None
    policy_question: str | None = None
    policy_preview: str | None = None
    target_revision_id: str | None = None

    def matches_call(self, batch_sequence: int, call: ToolCall) -> bool:
        expected = self.original_call if self.original_call is not None else self.encoded_call
        return self.batch_sequence == batch_sequence and expected == encode_tool_call(call)

    @staticmethod
    def from_event(event: StoredEvent) -> ApprovalRequestPayload:
        payload = event.payload
        raw_request_id = payload.get("request_id")
        raw_batch_sequence = payload.get("batch_sequence")
        raw_digest = payload.get("definition_digest")
        raw_target = payload.get("target_id")
        if not isinstance(raw_request_id, str) or not raw_request_id:
            raise ValueError("pending approval is missing its request identity")
        if type(raw_batch_sequence) is not int or raw_batch_sequence < 1:
            raise ValueError("pending approval has an invalid batch sequence")
        raw_original = payload.get("original_call")
        encoded_call = wire_object(payload.get("call"), "pending approval call")
        original_call = wire_object(raw_original, "pending approval original call") if raw_original is not None else None
        rewrites = _rewrite_steps(payload)
        if bool(rewrites) != (original_call is not None):
            raise ValueError("pending approval rewrites and original call must travel together")
        if rewrites and rewrites[-1].arguments != encoded_call.get("arguments"):
            raise ValueError("pending approval effective call does not match its last rewrite step")
        raw_policy_owner = payload.get("policy_owner")
        raw_policy_question = payload.get("policy_question")
        raw_policy_preview = payload.get("policy_preview")
        if raw_policy_owner is not None and (not isinstance(raw_policy_owner, str) or not raw_policy_owner.strip()):
            raise ValueError("pending approval policy owner must be a non-empty string")
        if raw_policy_owner is not None and (not isinstance(raw_policy_question, str) or not raw_policy_question.strip()):
            raise ValueError("pending approval policy question must be a non-empty string")
        if raw_policy_preview is not None and not isinstance(raw_policy_preview, str):
            raise ValueError("pending approval policy preview must be a string")
        revision = payload.get("target_revision_id")
        if revision is not None and (not isinstance(revision, str) or not revision):
            raise ValueError("invalid approval revision")
        return ApprovalRequestPayload(
            target_revision_id=revision,
            request_id=raw_request_id,
            batch_sequence=raw_batch_sequence,
            encoded_call=encoded_call,
            definition_digest=raw_digest if isinstance(raw_digest, str) else "",
            target_id=raw_target if isinstance(raw_target, str) else "",
            original_call=original_call,
            rewrites=rewrites,
            policy_owner=raw_policy_owner if isinstance(raw_policy_owner, str) else None,
            policy_question=raw_policy_question if isinstance(raw_policy_question, str) else None,
            policy_preview=raw_policy_preview if isinstance(raw_policy_preview, str) else None,
        )


@dataclass(frozen=True, slots=True)
class ToolIntentPayload:
    """Typed boundary projection decoded from one committed ``core.tool_intent`` event.

    ``encoded_call`` is the original (model-issued) call, the identity every batch
    validator matches against; ``effective_call`` is present only when a gate rewrote
    the arguments, and ``rewrites`` records each rewriting owner in chain order.
    """

    batch_sequence: int
    encoded_call: Mapping[str, object]
    replay_policy: str
    effective_call: Mapping[str, object] | None = None
    rewrites: tuple[RewriteStep, ...] = ()

    def matches_call(self, batch_sequence: int, call: ToolCall) -> bool:
        return self.batch_sequence == batch_sequence and self.encoded_call == encode_tool_call(call)

    @staticmethod
    def from_event(event: StoredEvent) -> ToolIntentPayload:
        payload = event.payload
        raw_batch_sequence = payload.get("batch_sequence")
        if type(raw_batch_sequence) is not int or raw_batch_sequence < 1:
            raise ValueError("pending intent has an invalid batch sequence")
        raw_policy = payload.get("replay_policy")
        if not isinstance(raw_policy, str):
            raise ValueError("pending intent has an invalid replay policy")
        raw_effective = payload.get("effective_call")
        effective_call = wire_object(raw_effective, "pending intent effective call") if raw_effective is not None else None
        rewrites = _rewrite_steps(payload)
        if bool(rewrites) != (effective_call is not None):
            raise ValueError("pending intent rewrites and effective call must travel together")
        if rewrites and effective_call is not None and rewrites[-1].arguments != effective_call.get("arguments"):
            raise ValueError("pending intent effective call does not match its last rewrite step")
        return ToolIntentPayload(
            batch_sequence=raw_batch_sequence,
            encoded_call=wire_object(payload.get("call"), "pending intent call"),
            replay_policy=raw_policy,
            effective_call=effective_call,
            rewrites=rewrites,
        )


@dataclass(frozen=True, slots=True)
class DeferredToolRequest:
    """Typed boundary projection decoded from one committed ``core.tool_deferred`` event."""

    event: StoredEvent
    raw_request_id: object
    request_id: str | None
    foreground_composition_id: str | None
    raw_root_id: object
    root_id: str
    root_action_budget: int | None
    has_root_action_budget: bool
    origin_visible_tools: tuple[str, ...] | None
    origin_readonly: bool | None
    requester: str
    expected_revision: str
    result_delivery: str | None

    @property
    def action_id(self) -> str | None:
        return self.foreground_composition_id

    @property
    def action_key(self) -> Literal["foreground_composition_id"] | None:
        if self.foreground_composition_id is not None:
            return "foreground_composition_id"
        return None

    @property
    def authority_missing(self) -> bool:
        return self.action_id is not None and (
            not self.root_id or not self.has_root_action_budget or self.origin_visible_tools is None or self.origin_readonly is None
        )

    def tool_call(self) -> ToolCall:
        return decode_tool_call(self.event.object_field("call"))

    @staticmethod
    def from_event(event: StoredEvent) -> DeferredToolRequest:
        payload = event.payload
        raw_req = payload.get("request_id")
        raw_fg = payload.get("foreground_composition_id")
        raw_root_id: object = payload.get("root_id", "")
        root_id = raw_root_id if isinstance(raw_root_id, str) and raw_root_id else ""
        raw_budget = payload.get("root_action_budget")
        budget = raw_budget if type(raw_budget) is int and raw_budget >= 0 else None
        raw_tools = payload.get("origin_visible_tools")
        origin_tools = (
            tuple(raw_tools) if isinstance(raw_tools, (list, tuple)) and all(isinstance(name, str) and name for name in raw_tools) else None
        )
        raw_readonly = payload.get("origin_readonly")
        raw_delivery = payload.get("result_delivery")
        return DeferredToolRequest(
            event=event,
            raw_request_id=raw_req,
            request_id=raw_req if isinstance(raw_req, str) and raw_req else None,
            foreground_composition_id=raw_fg if isinstance(raw_fg, str) else None,
            raw_root_id=raw_root_id,
            root_id=root_id,
            root_action_budget=budget,
            has_root_action_budget="root_action_budget" in payload,
            origin_visible_tools=origin_tools,
            origin_readonly=raw_readonly if type(raw_readonly) is bool else None,
            requester=str(payload.get("requester") or ""),
            expected_revision=str(payload.get("expected_revision") or ""),
            result_delivery=raw_delivery if isinstance(raw_delivery, str) else None,
        )


def find_pending_deferred_request(
    events: Sequence[StoredEvent],
    *,
    root_id: str | None = None,
    foreground_composition_id: str | None = None,
) -> DeferredToolRequest | None:
    """Return the first unsettled ``core.tool_deferred`` request matching the given scope."""
    deferred: list[StoredEvent] = [event for event in events if event.event_type == EventType.TOOL_DEFERRED]
    if not deferred:
        return None
    completed_sequences: set[object] = set()
    terminal_request_ids: set[object] = set()
    for event in events:
        if event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}:
            if event.payload.get("deferred") is True:
                completed_sequences.add(event.payload.get("batch_sequence"))
        elif event.event_type == EventType.TOOL_DEFERRED_CANCELLED:
            terminal_request_ids.add(event.payload.get("request_id"))
    for event in deferred:
        if event.sequence in completed_sequences:
            continue
        req = DeferredToolRequest.from_event(event)
        if req.raw_request_id in terminal_request_ids:
            continue
        if root_id is not None and req.raw_root_id not in {"", root_id}:
            continue
        if foreground_composition_id is not None:
            if req.foreground_composition_id != foreground_composition_id:
                continue
        elif req.foreground_composition_id is not None:
            continue
        return req
    return None


def deferred_cancellation_draft(
    request: DeferredToolRequest,
    *,
    action_key: Literal["foreground_composition_id"],
    action_id: str,
    request_id: str,
    status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
    reason: str,
    stop_cause: StopCause | None = None,
    budget_exhaustion: BudgetExhaustion | None = None,
    dispatched_without_completion: bool = False,
) -> EventDraft:
    """Build one canonical ``core.tool_deferred_cancelled`` draft from a decoded request."""
    payload: dict[str, object] = {
        "request_id": request_id,
        action_key: action_id,
        "owner": request.requester,
        "revision_id": request.expected_revision,
        "tool_name": request.tool_call().tool_name,
        "status": status,
        "reason": reason,
    }
    if stop_cause is not None:
        payload["stop_cause"] = stop_cause
    if budget_exhaustion is not None:
        payload["budget_exhaustion"] = asdict(budget_exhaustion)
    if dispatched_without_completion:
        payload["execution"] = {
            "cancellation_signalled": stop_cause in {"user_stop", "owner_cancel", "shutdown"},
            "execution_stopped": False,
            "side_effect_state": "unknown",
        }
    return EventDraft(EventType.TOOL_DEFERRED_CANCELLED, "core", "plugin", payload)


def parked_ask_request_id(cursor: _Cursor, events: Sequence[StoredEvent]) -> str | None:
    """Return the pending ask request id from the committed ASK_REQUESTED payload (or cursor fallback)."""
    if cursor.ask_sequence is None:
        return None
    ask = next(
        (event for event in events if event.sequence == cursor.ask_sequence and event.event_type == EventType.ASK_REQUESTED),
        None,
    )
    if ask is None:
        return cursor.ask_request_id
    request = ask.payload.get("request")
    if isinstance(request, Mapping):
        raw_id = request.get("request_id")
        if isinstance(raw_id, str) and raw_id:
            return raw_id
    return cursor.ask_request_id
