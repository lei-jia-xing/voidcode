"""The immutable commands, tools and public metadata of one admitted generation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import get_args

from ...sdk.commands import CommandDescriptor
from ...sdk.hooks import ObservedFactKind
from ...sdk.icons import Icon
from ...sdk.services._read_protocols import ConfigPluginEntry, ConfigSummary, HookCatalogEntry, ObserverCatalogEntry
from ...sdk.tools import ToolDefinition, ToolEffect
from ...sdk.views import ViewCatalogEntry
from ..activation import Admission, ExecutionConfig
from ..plugins import CatalogSnapshot, EffectiveTool, PluginRuntime
from ._arguments import HelpCommandArgs, NoArguments, ReloadToolArgs, ResumeCommandArgs

_CORE_COMMANDS = (
    CommandDescriptor(
        name="resume",
        owner="core",
        description="Resume a paused session (approval or interrupted)",
        argument_schema=ResumeCommandArgs.model_json_schema(),
        effects=(ToolEffect.EXECUTE, ToolEffect.READ, ToolEffect.WRITE),
        busy_gate=True,
        entry=None,
    ),
    CommandDescriptor(
        name="help",
        owner="core",
        description="Show available commands, or detail for one command by canonical name",
        argument_schema=HelpCommandArgs.model_json_schema(),
        effects=(ToolEffect.READ,),
        entry=None,
    ),
)
RELOAD_COMMAND = CommandDescriptor(
    name="reload",
    owner="core",
    description="Re-admit the configured plugin sources and switch this workspace to the new capability revision.",
    argument_schema=NoArguments.model_json_schema(),
    effects=(ToolEffect.EXECUTE, ToolEffect.READ, ToolEffect.WRITE),
    busy_gate=True,
)
_RELOAD_TOOL = EffectiveTool(
    ToolDefinition(
        name=RELOAD_COMMAND.name,
        description="Request that the configured plugins be re-admitted as a new capability revision. This only stages the "
        "request: the switch happens after the current tool batch finishes, and it needs user approval first.",
        input_schema=ReloadToolArgs.model_json_schema(),
        effects=frozenset({ToolEffect.EXECUTE}),
        icon=Icon(glyph="↻"),
    ),
    tool=None,
    owner="core",
    target_id=RELOAD_COMMAND.name,
)


_FACT_KIND_ORDER = {kind: index for index, kind in enumerate(get_args(ObservedFactKind))}
_HOOK_ORDER = {hook: index for index, hook in enumerate(("pre_tool", "post_tool", "context", "context_transform", "session_start", "session_end"))}


def _observer_entries(runtime: PluginRuntime) -> tuple[ObserverCatalogEntry, ...]:
    by_owner: dict[str, set[str]] = {}
    for kind, owners in runtime.observer_owners.items():
        for owner in owners:
            by_owner.setdefault(owner, set()).add(kind)
    return tuple(
        ObserverCatalogEntry(
            owner=owner,
            kinds=tuple(sorted(kinds, key=lambda kind: (_FACT_KIND_ORDER.get(kind, len(_FACT_KIND_ORDER)), kind))),
        )
        for owner, kinds in sorted(by_owner.items())
    )


def _hook_entries(runtime: PluginRuntime) -> tuple[HookCatalogEntry, ...]:
    by_owner: dict[str, set[str]] = {}

    def add(owner: str, hook: str) -> None:
        by_owner.setdefault(owner, set()).add(hook)

    for owner, _match, _mutating in runtime.pre_tool_hooks:
        add(owner, "pre_tool")
    for owner, _match, _mutating in runtime.post_tool_hooks:
        add(owner, "post_tool")
    if (entry := runtime.tool_policy_entry) is not None:
        add(entry[0], "tool_policy")
    for owner, hook in (*runtime.context_hooks, *runtime.lifecycle_hooks):
        add(owner, hook)
    return tuple(
        HookCatalogEntry(
            owner=owner,
            hooks=tuple(sorted(hooks, key=lambda hook: (_HOOK_ORDER.get(hook, len(_HOOK_ORDER)), hook))),
        )
        for owner, hooks in sorted(by_owner.items())
    )


@dataclass(frozen=True, slots=True)
class CapabilityGeneration:
    revision_id: str
    config: ExecutionConfig
    admission: Admission | None
    plugin_runtime: PluginRuntime
    catalog: CatalogSnapshot
    config_summary: ConfigSummary
    native_commands: Mapping[str, CommandDescriptor]

    @property
    def commands(self) -> tuple[CommandDescriptor, ...]:
        return self.catalog.commands

    def command_of(self, name: str) -> CommandDescriptor | None:
        return self.native_commands.get(name) or self.plugin_runtime.command_descriptors.get(name)

    @staticmethod
    def build(
        *,
        revision_id: str,
        config: ExecutionConfig,
        admission: Admission | None,
        plugin_runtime: PluginRuntime,
        with_reload: bool,
    ) -> CapabilityGeneration:
        runtime = plugin_runtime
        bindings = runtime.tool_bindings
        commands = _CORE_COMMANDS
        if with_reload:
            bindings = MappingProxyType({**bindings, RELOAD_COMMAND.name: _RELOAD_TOOL})
            commands = (*commands, RELOAD_COMMAND)
        catalog = CatalogSnapshot(
            bindings=bindings,
            visible=bindings,
            commands=(*commands, *runtime.commands),
            providers=runtime.providers,
            views=tuple(ViewCatalogEntry(name=name, owner=runtime.view_owner(name)) for name in runtime.views),
            queries=runtime.query_names(),
            observers=_observer_entries(runtime),
            hooks=_hook_entries(runtime),
        )
        summary = ConfigSummary(
            model=config.model,
            reasoning_effort=None if config.reasoning_effort is None else str(config.reasoning_effort),
            approval_mode=config.policy.approval_mode,
            read_only=config.policy.read_only,
            max_root_children=config.max_root_children,
            plugins=tuple(ConfigPluginEntry(id=source.plugin_id, root=str(source.root)) for source in admission.plugins) if admission else (),
        )
        return CapabilityGeneration(
            revision_id=revision_id,
            config=config,
            admission=admission,
            plugin_runtime=runtime,
            catalog=catalog,
            config_summary=summary,
            native_commands=MappingProxyType({command.name: command for command in commands}),
        )
