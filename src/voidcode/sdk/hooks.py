"""Typed context contribution and fact observer contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeGuard

from pydantic import TypeAdapter

from .json_values import decode_payload, own_json_object
from .provider import ProviderTokenUsage
from .services import BudgetExhaustion
from .services.common import SHA256_PATTERN, ContributionCacheScope
from .tools import (
    AttachmentOutput,
    Change,
    CompositeOutput,
    EmptyOutput,
    ReadObservation,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolOutput,
)

ObservedFactKind = Literal[
    "usage", "invocation_finished", "run_finished", "run_requested", "approval_requested", "child_spawned", "context_projected", "wakeup_fired"
]

#: Canonical run status reported to observers.
RunStatus = Literal["completed", "failed", "interrupted"]
#: Canonical neutral stop cause shared by core and SDK.
StopCause = Literal["completed", "error", "user_stop", "owner_cancel", "limit_reached", "shutdown"]
#: What produced a run-requested fact. Only ``user`` is a fresh user turn; a
#: follow-up was queued by the user while an earlier run was active; resume is an
#: explicit resume; continuation is automatic owner-produced work.
RunTrigger = Literal["user", "followup", "resume", "continuation"]


def is_stop_cause(value: object) -> TypeGuard[StopCause]:
    """Check whether a value is a valid canonical StopCause."""
    return value in ("completed", "error", "user_stop", "owner_cancel", "limit_reached", "shutdown")


ContributionRole = Literal["system", "user"]


@dataclass(frozen=True, slots=True)
class ContextContribution:
    """Governed prompt context contribution produced by a plugin.

    ``cache_scope="dynamic"`` (the default) appends volatile per-turn context at
    the tail after conversation history so top-level system prefixes stay cache-stable.
    ``cache_scope="static"`` is reserved for immutable ``role="system"`` instructions
    placed at the start of the prompt prefix.
    """

    content: str
    role: ContributionRole = "system"
    cache_scope: ContributionCacheScope = "dynamic"

    def __post_init__(self) -> None:
        if not isinstance(self.content, str) or not self.content.strip():
            raise ValueError("context contribution content must be a non-empty string")
        if self.role not in ("system", "user"):
            raise ValueError("context contribution role must be 'system' or 'user'")
        if self.cache_scope not in ("static", "dynamic"):
            raise ValueError("context contribution cache_scope must be 'static' or 'dynamic'")
        if self.role == "user" and self.cache_scope == "static":
            raise ValueError("static cache_scope is only valid for system contributions")


@dataclass(frozen=True, slots=True)
class ContextOverflowContext:
    """Typed context handed to ``Plugin.context_overflow`` when a provider rejects a prompt as too large."""

    provider: str
    model: str
    error: str
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class TurnAbort:
    """Decision returned by ``Plugin.before_turn`` to halt a run before billing the next provider turn."""

    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("turn abort reason must be a non-empty string")


type TurnGuardDecision = ContextContribution | TurnAbort | None


@dataclass(frozen=True, slots=True)
class DynamicContextSegment:
    """One dynamic-scope segment offered to a context transform (never static/history)."""

    owner: str
    content: str
    role: ContributionRole = "system"

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError("dynamic context segment owner must be a non-empty string")
        if not isinstance(self.content, str) or not self.content.strip():
            raise ValueError("dynamic context segment content must be a non-empty string")
        if self.role not in ("system", "user"):
            raise ValueError("dynamic context segment role must be 'system' or 'user'")


@dataclass(frozen=True, slots=True)
class UsageFact:
    """Truthful provider dispatch and token usage fact."""

    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    dispatch_sequence: int
    provider_name: str
    model_name: str
    usage: ProviderTokenUsage | None
    elapsed_seconds: float | None = None
    cost_usd: float | None = None
    #: The core's effective input limit for this dispatch, read from the durable
    #: ``PROVIDER_INTENT.projection_allocation.limit_tokens`` the request was assembled
    #: with. ``None`` means the allocation is absent or the limit is unknown; observers
    #: must not substitute a live catalog probe or a guessed window.
    input_limit_tokens: int | None = None
    context_window: int | None = None
    #: What produced this provider dispatch. A governed side query
    #: (``core.model_query``) has no separate dispatch intent event: its own
    #: committed event is the dispatch record, so ``dispatch_sequence`` equals
    #: ``event_sequence`` there. A normal turn points at its ``PROVIDER_INTENT``.
    source: Literal["turn", "model_query"] = "turn"
    #: The invoking plugin owner for a model query; ``None`` for a turn.
    owner: str | None = None
    #: Pre-adaptive-shrink stored context token estimate computed from the dispatch
    #: window before tool outputs were shrunk; ``None`` when unknown or unavailable.
    stored_estimate_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class InvocationFinishedFact:
    """Outcome of a completed tool or action invocation."""

    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    tool_name: str
    tool_call_id: str | None
    status: Literal["ok", "error", "cancelled"]
    error: str | None = None
    #: Owner plugin of the invoked tool, as declared at admission.
    owner: str = ""
    #: Declared effects the core governed this invocation under.
    effects: tuple[ToolEffect, ...] = ()
    #: Attribution and semantic observations frozen at completion. Consumers
    #: must not consult the current catalog to reinterpret these facts.
    model: str | None = None
    semantics: tuple[str, ...] = ()
    argument_bytes: int = 0
    result_bytes: int = 0
    truncated: bool = False
    partial: bool = False
    error_kind: str | None = None
    has_retry_guidance: bool = False
    reads: tuple[ReadObservation, ...] = ()
    changes: tuple[Change, ...] = ()
    resource_paths: tuple[str, ...] = ()
    #: SHA-256 digest of the canonicalized JSON arguments for exact-repeat detection without exposing payload bytes.
    arguments_digest: str | None = None
    #: Committed ``MODEL_TURN`` sequence for native batch members; ``None`` for deferred/out-of-band calls.
    batch_sequence: int | None = None
    #: ``True`` when the invocation ended as ``core.tool_interrupted``.
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class RunFinishedFact:
    """Terminal or paused state of a governed agent run."""

    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    status: RunStatus
    stop_cause: StopCause | None = None
    elapsed_seconds: float | None = None
    #: The typed finite cap that stopped this run, when the core recorded one.
    #: Absent means either no cap stopped it or the stop was untyped; this fact
    #: never invents a dimension.
    budget_exhaustion: BudgetExhaustion | None = None


@dataclass(frozen=True, slots=True)
class RunRequestedFact:
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    resumed: bool
    #: Authoritative run-request identity. ``resumed`` remains the explicit-resume bit.
    trigger: RunTrigger


@dataclass(frozen=True, slots=True)
class ApprovalRequestedFact:
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    request_id: str


@dataclass(frozen=True, slots=True)
class ChildSpawnedFact:
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    child_session_id: str


@dataclass(frozen=True, slots=True)
class ContextProjectedFact:
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    owner: str
    covered_bytes: int
    dropped_bytes: int


@dataclass(frozen=True, slots=True)
class WakeupFiredFact:
    """A durable wakeup claim started its recorded run, not a run completion."""

    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    owner: str
    wakeup_id: str
    role: Literal["system", "user"]
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner or not isinstance(self.wakeup_id, str) or not self.wakeup_id:
            raise ValueError("wakeup fact requires owner and wakeup identity")
        if self.role not in ("system", "user"):
            raise ValueError("wakeup fact role must be system or user")
        object.__setattr__(self, "payload", own_json_object(self.payload))


type PluginFact = (
    UsageFact
    | InvocationFinishedFact
    | RunFinishedFact
    | RunRequestedFact
    | ApprovalRequestedFact
    | ChildSpawnedFact
    | ContextProjectedFact
    | WakeupFiredFact
)


@dataclass(frozen=True, slots=True)
class FactPage:
    """One bounded source-event page; advance even when it contains no public facts.

    One source event yields at most one fact. Its resources are nested observations,
    so event_sequence is the stable identity and cannot skip sibling facts.
    """

    facts: tuple[PluginFact, ...]
    next_sequence: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Result of one governed invocation, as seen by a post-tool hook.

    Hooks append a note or replace ``output``; verdict, body, changes, reference, and
    bounds are audit facts no hook decision can carry.
    """

    tool_name: str
    tool_call_id: str | None
    status: Literal["ok", "error", "cancelled"]
    text: str
    arguments: Mapping[str, object]
    changes: tuple[Change, ...] = ()
    #: The result output this hook observes (``None`` only for outcomes constructed
    #: outside the governed invocation path, where no output was offered).
    output: ToolOutput | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("hook outcome tool_name must be a non-empty string")
        if self.status not in ("ok", "error", "cancelled"):
            raise ValueError("hook outcome status must be 'ok', 'error' or 'cancelled'")
        if not isinstance(self.text, str):
            raise ValueError("hook outcome text must be a string")
        if not isinstance(self.changes, tuple) or any(not isinstance(item, Change) for item in self.changes):
            raise ValueError("hook outcome changes must be a tuple of Change")
        if self.output is not None and not isinstance(self.output, (TextOutput, EmptyOutput, AttachmentOutput, CompositeOutput)):
            raise ValueError("hook outcome output must be a tool output or None")


@dataclass(frozen=True, slots=True)
class ToolOutputReplacement:
    """Post-tool replacement of the output the model reads (plus optional note).

    Body/changes/reference/bounds cannot travel here; core requires bounds to equal
    the produced ones and clips coverage when a replacement applies. Hooks chain.
    """

    output: ToolOutput
    note: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.output, (TextOutput, EmptyOutput, AttachmentOutput, CompositeOutput)):
            raise ValueError("tool output replacement requires a tool output")
        if self.note is not None and not isinstance(self.note, str):
            raise ValueError("tool output replacement note must be a string or None")


type PostToolDecision = str | None | ToolOutputReplacement


@dataclass(frozen=True, slots=True)
class WindowSegment:
    """One measured segment of a dispatched provider request.

    `characters` is the exact length of the string that was sent — never an estimate —
    and the digest pins the content the dispatch actually carried. Image inventory is
    measured the same way: `image_bytes` is the UTF-8 bytes of the base64 text carried,
    never decoded pixels and never tokens. ``None`` means the dispatch predates image
    inventory and its image occupancy is unknown — never zero.
    """

    role: str
    characters: int
    sha256: str
    tool_calls: int = 0
    tool_name: str | None = None
    reasoning_characters: int = 0
    image_count: int | None = None
    image_bytes: int | None = None
    cache_scope: ContributionCacheScope | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role:
            raise ValueError("window segment role must be a non-empty string")
        if not isinstance(self.sha256, str) or SHA256_PATTERN.fullmatch(self.sha256) is None:
            raise ValueError("window segment sha256 must be a lowercase sha256 digest")
        for name in ("characters", "tool_calls", "reasoning_characters"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"window segment {name} must be a non-negative integer")
        for name in ("image_count", "image_bytes"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"window segment {name} must be a non-negative integer or None")
        if self.cache_scope is not None and self.cache_scope not in ("static", "dynamic"):
            raise ValueError("window segment cache_scope must be 'static', 'dynamic', or None")

    def as_payload(self) -> dict[str, object]:
        return {
            "role": self.role,
            "characters": self.characters,
            "sha256": self.sha256,
            "tool_calls": self.tool_calls,
            "tool_name": self.tool_name,
            "reasoning_characters": self.reasoning_characters,
            "image_count": self.image_count,
            "image_bytes": self.image_bytes,
            "cache_scope": self.cache_scope,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> WindowSegment:
        return decode_payload(_WINDOW_SEGMENT_ADAPTER, payload, "window segment")


@dataclass(frozen=True, slots=True)
class RequestWindow:
    """Measured inventory of one dispatched provider request (core truth, no estimates).

    Token counts are deliberately absent: only the provider's own reported usage is a token
    fact, and it lives on the dispatch's usage record. Message segments are exact character
    counts and digests of the literal strings the core handed to the provider, so a client
    panel derives its view from measurements instead of a characters-per-token heuristic.
    `tool_schema_characters` measures the core-side neutral encoding of the tools this
    dispatch advertised (the provider adapter owns the wire encoding, which the core does
    not claim to measure).
    """

    message_characters: int
    tool_schema_characters: int
    segments: tuple[WindowSegment, ...] = ()
    tool_count: int = 0

    def __post_init__(self) -> None:
        for name, value in (
            ("message_characters", self.message_characters),
            ("tool_schema_characters", self.tool_schema_characters),
            ("tool_count", self.tool_count),
        ):
            if type(value) is not int or value < 0:
                raise ValueError(f"request window {name} must be a non-negative integer")
        if not isinstance(self.segments, tuple):
            object.__setattr__(self, "segments", tuple(self.segments))
        if any(not isinstance(segment, WindowSegment) for segment in self.segments):
            raise ValueError("request window segments must be WindowSegment values")

    @property
    def total_characters(self) -> int:
        return self.message_characters + self.tool_schema_characters

    @property
    def total_image_count(self) -> int | None:
        """Measured images carried, or ``None`` when any segment predates inventory."""
        total = 0
        for segment in self.segments:
            if segment.image_count is None:
                return None
            total += segment.image_count
        return total

    def as_payload(self) -> dict[str, object]:
        return {
            "message_characters": self.message_characters,
            "tool_schema_characters": self.tool_schema_characters,
            "tool_count": self.tool_count,
            "segments": [segment.as_payload() for segment in self.segments],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RequestWindow:
        return decode_payload(_REQUEST_WINDOW_ADAPTER, payload, "request window")


_WINDOW_SEGMENT_ADAPTER: TypeAdapter[WindowSegment] = TypeAdapter(WindowSegment)
_REQUEST_WINDOW_ADAPTER: TypeAdapter[RequestWindow] = TypeAdapter(RequestWindow)


@dataclass(frozen=True, slots=True)
class ToolRewrite:
    """A mutating gate's replacement arguments (never the tool).

    Core re-governs the rewritten call and records original+effective+owner durably.
    Non-mutating gates may not return this. Rewrites should be idempotent: after
    approval, gates are re-asked deny-only (equal rewrite = no-op, different denies).
    """

    arguments: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", own_json_object(self.arguments))


type PreToolDecision = str | None | ToolRewrite


@dataclass(frozen=True, slots=True)
class ToolIntent:
    """One tool call the core is about to execute, offered to a pre-tool gate.

    A gate answers "may this run?" and, when declared mutating, may instead answer
    "run this": a :class:`ToolRewrite` replaces the arguments (never the tool) and the
    core re-governs the rewritten call. Returning a string denies the call with that
    reason; returning ``None`` allows it unchanged.
    """

    tool_name: str
    tool_call_id: str | None
    arguments: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("tool intent tool_name must be a non-empty string")


#: Whether a policy decision is the first ruling on a call or the deny-only re-ask
#: after the user approved a policy ``Ask``.
ToolPolicyPhase = Literal["initial", "resume"]


@dataclass(frozen=True, slots=True)
class ToolPolicyIntent:
    """One effective tool call offered to the admitted ``tool_policy``.

    Carries the admitted definition and its owner so a policy never has to trust
    the tool's self-declared effects alone, plus the session's restrictive stance,
    whether a core session grant already covers this exact call, and whether this
    is the initial ruling or the post-approval re-ask. A grant is input to the
    ruling, never a bypass: only the policy itself may allow on its basis.
    """

    tool_name: str
    tool_call_id: str | None
    arguments: Mapping[str, object]
    definition: ToolDefinition
    owner: str
    restrictive: bool
    phase: ToolPolicyPhase = "initial"
    grant_satisfied: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("tool policy intent needs a non-empty tool name")
        if self.definition.name != self.tool_name:
            raise ValueError("tool policy intent definition must match its tool name")
        if not isinstance(self.owner, str) or not self.owner.strip():
            raise ValueError("tool policy intent needs a non-empty owner")
        if type(self.restrictive) is not bool:
            raise ValueError("tool policy intent restrictive must be a boolean")
        if type(self.grant_satisfied) is not bool:
            raise ValueError("tool policy intent grant_satisfied must be a boolean")
        if self.phase not in ("initial", "resume"):
            raise ValueError("tool policy intent phase must be 'initial' or 'resume'")
        object.__setattr__(self, "arguments", own_json_object(self.arguments))


@dataclass(frozen=True, slots=True)
class ToolPolicyAllow:
    """Run the call now, without the core approval park (schema and restrictive stance still apply)."""


@dataclass(frozen=True, slots=True)
class ToolPolicyDeny:
    """Refuse the call; ``reason`` is reported to the model verbatim."""

    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("tool policy denial needs a non-empty reason")


@dataclass(frozen=True, slots=True)
class ToolPolicyAsk:
    """Park the call for a user decision; the question and preview ride the approval payload."""

    question: str
    preview: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.question, str) or not self.question.strip():
            raise ValueError("tool policy ask needs a non-empty question")
        if len(self.question.encode("utf-8")) > 8192:
            raise ValueError("tool policy ask question exceeds 8192 bytes")
        if self.preview is not None:
            if not isinstance(self.preview, str):
                raise ValueError("tool policy ask preview must be text or None")
            if len(self.preview.encode("utf-8")) > 8192:
                raise ValueError("tool policy ask preview exceeds 8192 bytes")


type ToolPolicyDecision = ToolPolicyAllow | ToolPolicyDeny | ToolPolicyAsk


@dataclass(frozen=True, slots=True)
class RunLifecycle:
    """One lifecycle point of a governed run, offered to a session_start/session_end hook.

    Lifecycle hooks are notifications with evidence: each invocation appends one durable
    ``core.hook_invoked`` event carrying the returned note, a bounded failure, or an
    explicit ``silent`` outcome, and one owner/phase runs at most once per run id. They
    cannot inject context — context travels through the context contribution — and their
    return value is a note, never a decision. A failure is recorded and never changes what
    the run decided.

    ``session_start`` fires once before the run's first provider dispatch. ``session_end``
    fires with the run's terminal commit for ``completed``, ``failed``, and
    ``interrupted`` (user stop, owner cancel, limit reached, shutdown); ``error`` carries
    the failure or stop reason when one exists. The event's ``status`` mirrors this field.
    """

    phase: Literal["start", "end"]
    session_id: str
    run_id: str
    logical_turn: str = ""
    status: Literal["completed", "failed", "interrupted", ""] = ""
    error: str | None = None

    def __post_init__(self) -> None:
        if self.phase not in ("start", "end"):
            raise ValueError("lifecycle phase must be 'start' or 'end'")
        if not self.session_id or not self.run_id:
            raise ValueError("lifecycle point needs a session and a run identity")
