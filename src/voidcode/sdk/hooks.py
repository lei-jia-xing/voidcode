"""Typed context contribution and fact observer contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, Literal, TypeGuard, get_args

from .json_values import decode_payload, own_json_object
from .provider import ProviderTokenUsage
from .services import BudgetExhaustion
from .services.common import ContributionCacheScope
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

if TYPE_CHECKING:
    from .invocation import ToolContext
    from .services import PluginServices

ObservedFactKind = Literal[
    "usage", "invocation_finished", "run_finished", "run_requested", "approval_requested", "child_spawned", "context_projected"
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

    kind: ClassVar[Literal["usage"]] = "usage"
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

    kind: ClassVar[Literal["invocation_finished"]] = "invocation_finished"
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
    #: Unobserved process effects are unknown. An empty tuple records no observed changes.
    changes: tuple[Change, ...] | None = None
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

    kind: ClassVar[Literal["run_finished"]] = "run_finished"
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
    kind: ClassVar[Literal["run_requested"]] = "run_requested"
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
    kind: ClassVar[Literal["approval_requested"]] = "approval_requested"
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    request_id: str


@dataclass(frozen=True, slots=True)
class ChildSpawnedFact:
    kind: ClassVar[Literal["child_spawned"]] = "child_spawned"
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    child_session_id: str


@dataclass(frozen=True, slots=True)
class ContextProjectedFact:
    kind: ClassVar[Literal["context_projected"]] = "context_projected"
    session_id: str
    run_id: str
    revision_id: str
    logical_turn: str
    event_sequence: int
    owner: str
    covered_bytes: int
    dropped_bytes: int


type PluginFact = (
    UsageFact | InvocationFinishedFact | RunFinishedFact | RunRequestedFact | ApprovalRequestedFact | ChildSpawnedFact | ContextProjectedFact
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
class WindowBucket:
    """Aggregated message count and exact character count for one request-window category."""

    count: int = 0
    characters: int = 0

    def __post_init__(self) -> None:
        if type(self.count) is not int or self.count < 0:
            raise ValueError("window bucket count must be a non-negative integer")
        if type(self.characters) is not int or self.characters < 0:
            raise ValueError("window bucket characters must be a non-negative integer")

    def as_payload(self) -> dict[str, object]:
        return {
            "count": self.count,
            "characters": self.characters,
        }


@dataclass(frozen=True, slots=True)
class WindowToolStats:
    """Aggregated tool-result occupancy for one tool name in a dispatched request.

    ``image_count`` and ``image_bytes`` are ``None`` when image inventory is unknown — never zero.
    """

    tool_name: str
    calls: int = 0
    characters: int = 0
    image_count: int | None = None
    image_bytes: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("window tool stats tool_name must be a non-empty string")
        if type(self.calls) is not int or self.calls < 0:
            raise ValueError("window tool stats calls must be a non-negative integer")
        if type(self.characters) is not int or self.characters < 0:
            raise ValueError("window tool stats characters must be a non-negative integer")
        if self.image_count is not None and (type(self.image_count) is not int or self.image_count < 0):
            raise ValueError("window tool stats image_count must be a non-negative integer or None")
        if self.image_bytes is not None and (type(self.image_bytes) is not int or self.image_bytes < 0):
            raise ValueError("window tool stats image_bytes must be a non-negative integer or None")

    def as_payload(self) -> dict[str, object]:
        return {
            "tool_name": self.tool_name,
            "calls": self.calls,
            "characters": self.characters,
            "image_count": self.image_count,
            "image_bytes": self.image_bytes,
        }


@dataclass(frozen=True, slots=True)
class RequestWindow:
    """Measured O(1)-bounded inventory of one dispatched provider request (core truth, no estimates).

    Token counts are deliberately absent: only the provider's own reported usage is a token
    fact, and it lives on the dispatch's usage record. Bucket and per-tool totals are exact
    character counts of the literal strings the core handed to the provider, so a client
    panel derives its view from measurements without repeating every historical message on
    each dispatch. ``image_bytes`` is the UTF-8 bytes of the base64 text carried, never
    decoded pixels and never tokens; ``None`` means image inventory is unknown — never zero.
    ``tool_schema_characters`` measures the core-side neutral encoding of the tools this
    dispatch advertised (the provider adapter owns the wire encoding, which the core does
    not claim to measure).
    """

    message_characters: int
    tool_schema_characters: int
    tool_count: int = 0
    system_static: WindowBucket = field(default_factory=WindowBucket)
    system_dynamic: WindowBucket = field(default_factory=WindowBucket)
    user: WindowBucket = field(default_factory=WindowBucket)
    assistant: WindowBucket = field(default_factory=WindowBucket)
    tool_results: WindowBucket = field(default_factory=WindowBucket)
    reasoning_characters: int = 0
    image_count: int | None = None
    image_bytes: int | None = None
    tools: tuple[WindowToolStats, ...] = ()

    def __post_init__(self) -> None:
        if type(self.message_characters) is not int or self.message_characters < 0:
            raise ValueError("request window message_characters must be a non-negative integer")
        if type(self.tool_schema_characters) is not int or self.tool_schema_characters < 0:
            raise ValueError("request window tool_schema_characters must be a non-negative integer")
        if type(self.tool_count) is not int or self.tool_count < 0:
            raise ValueError("request window tool_count must be a non-negative integer")
        if type(self.reasoning_characters) is not int or self.reasoning_characters < 0:
            raise ValueError("request window reasoning_characters must be a non-negative integer")
        if self.image_count is not None and (type(self.image_count) is not int or self.image_count < 0):
            raise ValueError("request window image_count must be a non-negative integer or None")
        if self.image_bytes is not None and (type(self.image_bytes) is not int or self.image_bytes < 0):
            raise ValueError("request window image_bytes must be a non-negative integer or None")
        if (
            not isinstance(self.system_static, WindowBucket)
            or not isinstance(self.system_dynamic, WindowBucket)
            or not isinstance(self.user, WindowBucket)
            or not isinstance(self.assistant, WindowBucket)
            or not isinstance(self.tool_results, WindowBucket)
        ):
            raise ValueError("request window category buckets must be WindowBucket values")
        if not isinstance(self.tools, tuple):
            object.__setattr__(self, "tools", tuple(self.tools))
        if any(not isinstance(item, WindowToolStats) for item in self.tools):
            raise ValueError("request window tools must be WindowToolStats values")

    @property
    def total_characters(self) -> int:
        return self.message_characters + self.tool_schema_characters

    def as_payload(self) -> dict[str, object]:
        return {
            "message_characters": self.message_characters,
            "tool_schema_characters": self.tool_schema_characters,
            "tool_count": self.tool_count,
            "system_static": self.system_static.as_payload(),
            "system_dynamic": self.system_dynamic.as_payload(),
            "user": self.user.as_payload(),
            "assistant": self.assistant.as_payload(),
            "tool_results": self.tool_results.as_payload(),
            "reasoning_characters": self.reasoning_characters,
            "image_count": self.image_count,
            "image_bytes": self.image_bytes,
            "tools": [item.as_payload() for item in self.tools],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RequestWindow:
        return decode_payload(RequestWindow, payload, "request window")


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
class PolicyApprovalContext:
    """The admitted policy's question and evidence in a parked approval payload."""

    owner: str
    ask: ToolPolicyAsk

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> PolicyApprovalContext | None:
        owner = payload.get("policy_owner")
        question = payload.get("policy_question")
        preview = payload.get("policy_preview")
        if owner is None and question is None and preview is None:
            return None
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("pending approval policy owner must be a non-empty string")
        if not isinstance(question, str):
            raise ValueError("pending approval policy question must be a non-empty string")
        if preview is not None and not isinstance(preview, str):
            raise ValueError("pending approval policy preview must be a string")
        return cls(owner, ToolPolicyAsk(question, preview))


@dataclass(frozen=True, slots=True)
class RunLifecycle:
    """One lifecycle point of a governed run, offered to a run_start/run_end hook.

    Lifecycle hooks are notifications with evidence: each invocation appends one durable
    ``core.hook_invoked`` event carrying the returned note, a bounded failure, or an
    explicit ``silent`` outcome, and one owner/phase runs at most once per run id. They
    cannot inject context — context travels through the context contribution — and their
    return value is a note, never a decision. A failure is recorded and never changes what
    the run decided.

    ``run_start`` fires once before the run's first provider dispatch. ``run_end``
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


# Registrations own their handler and all selection/lease metadata together.
# The runtime attaches owner identity; a plugin never declares its own authority.
def _validated_tool_filter(
    match: tuple[str, ...],
    effects: tuple[ToolEffect, ...] | None,
) -> tuple[tuple[str, ...], tuple[ToolEffect, ...] | None]:
    if isinstance(match, str):
        raise ValueError("hook match must list tool names or '*', not a string")
    names = tuple(match)
    if not names or any(not isinstance(name, str) or not name for name in names):
        raise ValueError("hook match must list at least one non-empty tool name or '*'")
    selected = None if effects is None else tuple(effects)
    if selected is not None and (not selected or any(not isinstance(effect, ToolEffect) for effect in selected)):
        raise ValueError("hook effects must be None or list at least one ToolEffect")
    return names, selected


@dataclass(frozen=True, slots=True)
class PreToolHook:
    """Gate matching tools before execution; a failure denies the call.

    A non-mutating gate receives a read-only lease. A mutating gate may return a
    ToolRewrite (the core re-governs it); it is skipped under read-only/plan.
    Names are exact or the literal wildcard '*'; effects match any declared effect.
    """

    handler: Callable[[ToolIntent, ToolContext, PluginServices], PreToolDecision]
    match: tuple[str, ...] = ("*",)
    effects: tuple[ToolEffect, ...] | None = None
    mutating: bool = False

    def __post_init__(self) -> None:
        if not callable(self.handler):
            raise ValueError("PreToolHook.handler must be callable")
        names, selected = _validated_tool_filter(self.match, self.effects)
        object.__setattr__(self, "match", names)
        object.__setattr__(self, "effects", selected)
        if type(self.mutating) is not bool:
            raise ValueError("PreToolHook.mutating must be a boolean")


@dataclass(frozen=True, slots=True)
class PostToolHook:
    """Observe successful results before commit; return a note or output replacement.

    A mutating hook is skipped under read-only/plan. Name/effect matching uses
    the same selectors as PreToolHook.
    """

    handler: Callable[[ToolOutcome, ToolContext, PluginServices], PostToolDecision]
    match: tuple[str, ...] = ("*",)
    effects: tuple[ToolEffect, ...] | None = None
    mutating: bool = False

    def __post_init__(self) -> None:
        if not callable(self.handler):
            raise ValueError("PostToolHook.handler must be callable")
        names, selected = _validated_tool_filter(self.match, self.effects)
        object.__setattr__(self, "match", names)
        object.__setattr__(self, "effects", selected)
        if type(self.mutating) is not bool:
            raise ValueError("PostToolHook.mutating must be a boolean")


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """One generation-owned approval decision for matching tools.

    Admission refuses a second policy. The handler can allow, deny or ask; core
    schema, restrictive read-only stance and lease governance still apply.
    """

    handler: Callable[[ToolPolicyIntent, ToolContext, PluginServices], ToolPolicyDecision]
    match: tuple[str, ...] = ("*",)
    effects: tuple[ToolEffect, ...] | None = None

    def __post_init__(self) -> None:
        if not callable(self.handler):
            raise ValueError("ToolPolicy.handler must be callable")
        names, selected = _validated_tool_filter(self.match, self.effects)
        object.__setattr__(self, "match", names)
        object.__setattr__(self, "effects", selected)


@dataclass(frozen=True, slots=True)
class FactObserver:
    """Subscribe a handler to nonempty kinds of durable, typed core facts."""

    handler: Callable[[PluginFact, ToolContext, PluginServices], None]
    kinds: tuple[ObservedFactKind, ...]

    def __post_init__(self) -> None:
        if not callable(self.handler):
            raise ValueError("FactObserver.handler must be callable")
        kinds = tuple(self.kinds)
        if not kinds:
            raise ValueError("FactObserver must subscribe to at least one fact kind")
        valid = get_args(ObservedFactKind)
        for kind in kinds:
            if kind not in valid:
                raise ValueError(f"invalid observed fact kind: {kind!r}")
        object.__setattr__(self, "kinds", kinds)
