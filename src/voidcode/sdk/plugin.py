"""Registration returned by a trusted plugin's ``create_plugin(config)`` factory.

A plugin is a Python package directory whose ``__init__.py`` exports
``create_plugin(config) -> Plugin``. This registration is the single truth about
what the plugin registers; there is no manifest to drift from.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from .commands import Command
from .foreground import ForegroundContext
from .hooks import (
    ContextContribution,
    ContextOverflowContext,
    DynamicContextSegment,
    FactObserver,
    PostToolHook,
    PreToolHook,
    RunLifecycle,
    ToolPolicy,
    TurnGuardDecision,
)
from .invocation import ToolContext
from .json_values import json_wire_object
from .provider import TurnProvider
from .resources import ResourceReader
from .services import PluginServices
from .state import JsonState, ModelState, StateContract, StateScope
from .tools import Tool, ToolSource
from .views import PluginView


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
    # Admission freezes JSON containers. Strict config models expect the original arrays and objects.
    return model_cls.model_validate(json_wire_object(filtered))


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
class SessionForkContext:
    """Metadata handed to ``Plugin.prepare_fork`` at a rewind cut."""

    source_session_id: str
    target_session_id: str
    through_sequence: int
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
    context: Callable[[ToolContext, PluginServices], ContextContribution | Sequence[ContextContribution] | None] | None = None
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
    observer: FactObserver | None = None
    #: Driver for one suspended foreground composition; called outside the parked tool callback.
    foreground_composition: Callable[[ForegroundContext], None] | None = None
    #: Per-run lifecycle evidence. See RunLifecycle for the precise invocation points.
    run_start: Callable[[RunLifecycle, ToolContext, PluginServices], str | None] | None = None
    run_end: Callable[[RunLifecycle, ToolContext, PluginServices], str | None] | None = None
    pre_tool: PreToolHook | None = None
    tool_policy: ToolPolicy | None = None
    post_tool: PostToolHook | None = None
    #: Owner-state schema the deactivation operator below assumes.
    state: StateContract = JsonState()
    #: Pure deactivation transform, run in the current runtime when this owner is disabled.
    prepare_deactivate: Callable[[Mapping[str, object], StateScope, str, int | None], Mapping[str, object]] | None = None
    #: Pure rewind/fork transform, converting a session's cutoff state snapshot for the derived fork (or None to omit).
    prepare_fork: Callable[[Mapping[str, object], SessionForkContext], Mapping[str, object] | None] | None = None
    close: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        for name in ("tools", "commands", "providers", "views", "queries", "resource_readers"):
            if not isinstance(getattr(self, name), tuple):
                object.__setattr__(self, name, tuple(getattr(self, name)))
        for name, contract in (("pre_tool", PreToolHook), ("post_tool", PostToolHook), ("tool_policy", ToolPolicy), ("observer", FactObserver)):
            registration = getattr(self, name)
            if registration is not None and not isinstance(registration, contract):
                raise ValueError(f"plugin {name} must be a {contract.__name__} registration")
        if not isinstance(self.state, (JsonState, ModelState)):
            raise ValueError("plugin state must be a JsonState or ModelState")
