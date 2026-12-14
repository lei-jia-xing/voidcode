"""Registration returned by a trusted plugin's ``create_plugin(config)`` factory.

A plugin is a Python package directory whose ``__init__.py`` exports
``create_plugin(config) -> Plugin``. This registration is the single truth about
what the plugin registers; there is no manifest to drift from.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, get_args

if TYPE_CHECKING:
    from ._client_rewind_models import IrreversibleEffectSummary

import jsonschema
from jsonschema.protocols import Validator
from pydantic import BaseModel

from ._schema_cache import check_draft202012_schema
from .commands import Command
from .foreground import ForegroundContext
from .hooks import (
    ContextContribution,
    ContextOverflowContext,
    DynamicContextSegment,
    ObservedFactKind,
    PluginFact,
    PostToolDecision,
    PreToolDecision,
    RunLifecycle,
    ToolIntent,
    ToolOutcome,
    ToolPolicyDecision,
    ToolPolicyIntent,
    TurnGuardDecision,
)
from .invocation import ToolContext
from .json_values import json_wire_object, own_json_object
from .provider import TurnProvider
from .resources import ResourceReader
from .services import BackgroundContext, PluginServices
from .tools import Tool, ToolEffect, ToolSource
from .views import PluginView

#: The fact kinds a plugin observer may subscribe to; the single source is ``ObservedFactKind``.
_VALID_OBSERVED_FACTS: Final[frozenset[str]] = frozenset(get_args(ObservedFactKind))

#: The scope an owner-state record belongs to: session-bound or workspace-bound.
type StateScope = Literal["session", "workspace"]


def _validated_match(match: tuple[str, ...], *, field_name: str) -> tuple[str, ...]:
    patterns = tuple(match)
    if not patterns or any(not isinstance(pattern, str) or not pattern for pattern in patterns):
        raise ValueError(f"{field_name} must list at least one non-empty tool name or '*'")
    return patterns


def strict_plugin_config(
    config: Mapping[str, object] | None,
    plugin_id: str,
    *,
    allowed: Sequence[str] = (),
    keep_injected: Sequence[str] = (),
) -> dict[str, object]:
    """Validate one factory config strictly; return the plugin's own config.

    Injected ``providers``/``model_roles`` keys are stripped (unless named in
    ``keep_injected`` for the providers plugin itself). Any key outside the
    injected set and ``allowed`` is a visible refusal, so a typo'd or stale
    ``[plugins.<id>.config]`` entry fails at admission instead of being silently
    recorded. ``allowed`` defaults to empty for factories that take no config;
    parser-backed factories pass their own field names (for a pydantic model,
    ``set(Model.model_fields)`` keeps the list single-sourced).
    """
    if config is None:
        return {}
    injected = {"providers", "model_roles", "oauth_refresh"}
    unknown = sorted(set(config) - injected - set(allowed))
    if unknown:
        raise ValueError(f"plugin {plugin_id} config has unsupported keys: {unknown}")
    keep = injected & set(keep_injected)
    return {key: value for key, value in config.items() if key not in injected or key in keep}


def parse_plugin_config[ModelT: BaseModel](
    config: Mapping[str, object] | None,
    plugin_id: str,
    model_cls: type[ModelT],
    *,
    keep_injected: Sequence[str] = (),
) -> ModelT:
    """Validate one factory config strictly against a Pydantic model in one step."""
    filtered = strict_plugin_config(
        config,
        plugin_id,
        allowed=tuple(model_cls.model_fields),
        keep_injected=keep_injected,
    )
    return model_cls.model_validate(filtered)


def _validated_effects(effects: tuple[ToolEffect, ...] | None, *, field_name: str) -> tuple[ToolEffect, ...] | None:
    if effects is None:
        return None
    items = tuple(effects)
    if not items or any(not isinstance(effect, ToolEffect) for effect in items):
        raise ValueError(f"{field_name} must be None or list at least one ToolEffect")
    return items


@dataclass(frozen=True, slots=True)
class StateSchema:
    """Versioned contract for the session and workspace state a plugin owns."""

    version: int = 1
    schema: Mapping[str, object] | None = None
    _validator: Validator | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise ValueError("plugin state schema version must be an integer >= 1")
        if self.schema is None:
            return
        if not isinstance(self.schema, Mapping):
            raise ValueError("plugin state schema must be an object")
        owned = own_json_object(self.schema)
        schema = json_wire_object(owned)
        try:
            check_draft202012_schema(schema)
        except jsonschema.exceptions.SchemaError as exc:
            raise ValueError(f"plugin state schema is not a valid JSON schema: {exc.message}") from exc
        object.__setattr__(self, "schema", owned)
        object.__setattr__(self, "_validator", jsonschema.Draft202012Validator(schema))

    def validate(self, payload: Mapping[str, object]) -> None:
        """Check a state snapshot against this declaration."""
        if self._validator is not None:
            try:
                self._validator.validate(json_wire_object(payload))
            except jsonschema.ValidationError as exc:
                raise ValueError(f"state copy failed its declared state schema: {exc.message}") from exc


@dataclass(frozen=True, slots=True)
class PluginQueryCaller:
    """The lease facts the runtime injects into a query, so a provider never trusts caller claims."""

    session_id: str
    workspace: Path


@dataclass(frozen=True, slots=True)
class PluginQuery:
    """One named, read-only query contract answered by an admitted plugin."""

    name: str
    handler: Callable[[Mapping[str, object], PluginQueryCaller], Mapping[str, object] | None]


@dataclass(frozen=True, slots=True)
class ForkChildContext:
    """Lineage descriptor of one surviving child session forked alongside its parent."""

    logical_child_id: str
    physical_child_id: str
    source_child_id: str
    through_sequence: int


@dataclass(frozen=True, slots=True)
class ForkPrunedChildContext:
    """Lineage descriptor of one child session dropped past a rewind cut."""

    logical_child_id: str
    source_child_id: str


@dataclass(frozen=True, slots=True)
class SessionForkContext:
    """Metadata handed to ``Plugin.prepare_fork`` and fork effect hooks at a rewind cut."""

    source_session_id: str
    target_session_id: str
    through_sequence: int
    forked_children: Mapping[str, ForkChildContext] = field(default_factory=dict)
    pruned_children: Mapping[str, ForkPrunedChildContext] = field(default_factory=dict)
    cancelled_children: tuple[str, ...] = ()
    is_child: bool = False
    workspace: Path | None = None


@dataclass(frozen=True, slots=True)
class Plugin:
    tools: tuple[Tool, ...] = ()
    #: Passive session-scoped tool catalog. The callback must not perform I/O or mutate state;
    #: Core invokes it under a read-only, internal-work-free lease while composing a dispatch.
    tool_source: ToolSource | None = None
    commands: tuple[Command, ...] = ()
    providers: tuple[TurnProvider, ...] = ()
    views: tuple[PluginView, ...] = ()
    queries: tuple[PluginQuery, ...] = ()
    resource_readers: tuple[ResourceReader, ...] = ()
    context: Callable[[ToolContext, PluginServices], ContextContribution | None] | None = None
    #: Dynamic-context transform: replacement for the dynamic segments (static prefix
    #: unreachable), or None unchanged. Failure falls back untransformed, recorded.
    context_transform: Callable[[tuple[DynamicContextSegment, ...], ToolContext, PluginServices], tuple[DynamicContextSegment, ...] | None] | None = (
        None
    )
    #: Context-overflow recovery hook: called once per logical turn when a provider rejects
    #: a prompt with ``context_limit``. Return ``True`` after projecting a smaller context
    #: window so the core rebuilds messages and retries once; ``False`` declines recovery.
    context_overflow: Callable[[ContextOverflowContext, ToolContext, PluginServices], bool] | None = None
    #: Pre-turn guard hook: called under a read-only lease immediately before assembling
    #: and billing a provider turn. Return a dynamic ``ContextContribution`` to steer the
    #: turn, ``TurnAbort`` to fail the run before dispatch, or ``None`` to allow normally.
    before_turn: Callable[[ToolContext, PluginServices], TurnGuardDecision] | None = None
    observer: Callable[[PluginFact, ToolContext, PluginServices], None] | None = None
    #: Fact kinds this plugin's observer wants delivered.
    observed_facts: tuple[ObservedFactKind, ...] = ()
    #: Long-running background driver: called once per claimed action on a worker thread,
    #: outside any model turn. The context (never a lease) is what the driver keeps.
    background_action: Callable[[BackgroundContext], None] | None = None
    #: Driver for one suspended foreground composition; called outside the parked tool callback.
    foreground_composition: Callable[[ForegroundContext], None] | None = None
    #: Lifecycle notifications: run once at the start and once at the end of each run.
    #: The end notification covers completed, failed, and interrupted/stopped runs; each
    #: call's note or failure is durable as ``core.hook_invoked``.
    session_start: Callable[[RunLifecycle, ToolContext, PluginServices], str | None] | None = None
    session_end: Callable[[RunLifecycle, ToolContext, PluginServices], str | None] | None = None
    #: Pre-tool gate: str denies, failure denies (fail-closed); a *mutating* gate may
    #: return ``ToolRewrite`` (core re-governs it and records the chain durably).
    #: Mutating gates are skipped under read-only/plan (``core.hook_skipped``).
    pre_tool: Callable[[ToolIntent, ToolContext, PluginServices], PreToolDecision] | None = None
    #: Tool names this gate matches; ignored when ``pre_tool`` is absent.
    pre_tool_match: tuple[str, ...] = ("*",)
    #: Optional effect filter: gate only fires for tools sharing at least one effect.
    pre_tool_effects: tuple[ToolEffect, ...] | None = None
    #: Whether the gate may mutate the workspace while deciding.
    pre_tool_mutating: bool = False
    #: The generation's single tool policy: allow, deny, or ask per effective call.
    #: Replaces the core approval decision for matching tools (schema validation and
    #: the restrictive read-only stance still apply); admission refuses a second one.
    tool_policy: Callable[[ToolPolicyIntent, ToolContext, PluginServices], ToolPolicyDecision] | None = None
    #: Tool names this policy matches; ignored when ``tool_policy`` is absent.
    tool_policy_match: tuple[str, ...] = ("*",)
    #: Optional effect filter: policy only fires for tools sharing at least one effect.
    tool_policy_effects: tuple[ToolEffect, ...] | None = None
    #: Post-tool hook (successful results, pre-commit): note, or ``ToolOutputReplacement``.
    post_tool: Callable[[ToolOutcome, ToolContext, PluginServices], PostToolDecision] | None = None
    #: Tool names this hook matches; ignored when ``post_tool`` is absent.
    post_tool_match: tuple[str, ...] = ("*",)
    #: Optional effect filter: hook only fires for tools sharing at least one effect.
    post_tool_effects: tuple[ToolEffect, ...] | None = None
    #: Whether the hook may mutate the workspace while observing.
    post_tool_mutating: bool = False
    #: Owner-state schema the deactivation operator below assumes.
    state: StateSchema = StateSchema()
    #: Pure deactivation transform, run in the current runtime when this owner is disabled.
    prepare_deactivate: Callable[[Mapping[str, object], StateScope, str, int | None], Mapping[str, object]] | None = None
    #: Pure rewind/fork transform, converting a session's cutoff state snapshot for the derived fork (or None to omit).
    prepare_fork: Callable[[Mapping[str, object], SessionForkContext], Mapping[str, object] | None] | None = None
    #: Read-only inspector reporting external/un-rewound plugin effects past a rewind cut.
    inspect_fork_effects: Callable[[SessionForkContext], Sequence[IrreversibleEffectSummary]] | None = None
    #: Post-commit cleanup settler freeing reversible plugin resources after a fork commits.
    settle_fork_effects: Callable[[SessionForkContext], Sequence[IrreversibleEffectSummary]] | None = None
    close: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        for name in ("tools", "commands", "providers", "views", "queries", "resource_readers"):
            if not isinstance(getattr(self, name), tuple):
                object.__setattr__(self, name, tuple(getattr(self, name)))
        facts = tuple(self.observed_facts)
        for fact in facts:
            if fact not in _VALID_OBSERVED_FACTS:
                raise ValueError(f"invalid observed fact kind: {fact!r}")
        object.__setattr__(self, "observed_facts", facts)
        object.__setattr__(self, "pre_tool_match", _validated_match(self.pre_tool_match, field_name="pre_tool_match"))
        object.__setattr__(self, "tool_policy_match", _validated_match(self.tool_policy_match, field_name="tool_policy_match"))
        object.__setattr__(self, "post_tool_match", _validated_match(self.post_tool_match, field_name="post_tool_match"))
        object.__setattr__(self, "pre_tool_effects", _validated_effects(self.pre_tool_effects, field_name="pre_tool_effects"))
        object.__setattr__(self, "tool_policy_effects", _validated_effects(self.tool_policy_effects, field_name="tool_policy_effects"))
        object.__setattr__(self, "post_tool_effects", _validated_effects(self.post_tool_effects, field_name="post_tool_effects"))
        for name in ("pre_tool_mutating", "post_tool_mutating"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"plugin {name} must be a boolean")
        if not isinstance(self.state, StateSchema):
            raise ValueError("plugin state must be a StateSchema")
        if self.observed_facts and self.observer is None:
            raise ValueError("plugin declares observed_facts but provides no observer callback")
        if self.observer is not None and not self.observed_facts:
            raise ValueError("plugin provides an observer callback but declares no observed_facts")
