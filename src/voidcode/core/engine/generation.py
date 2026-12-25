"""The immutable commands, tools and public metadata of one admitted generation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, get_args

from ...sdk.commands import CommandDescriptor, SlashEntry
from ...sdk.hooks import ObservedFactKind
from ...sdk.icons import Icon
from ...sdk.services._read_protocols import ConfigPluginEntry, ConfigSummary, HookCatalogEntry, ObserverCatalogEntry
from ...sdk.tools import ToolDefinition, ToolEffect
from ...sdk.views import ViewCatalogEntry
from ..activation import Admission, ExecutionConfig
from ..local_store import LOCAL_DIRECTORY
from ..plugins import CatalogSnapshot, EffectiveTool, LeaseContext, PluginRuntime, PluginSource
from ..processes import Sandbox
from ._arguments import HelpCommandArgs, NoArguments, ReloadToolArgs, ResumeCommandArgs

if TYPE_CHECKING:
    from ._lifecycle import CoreLifecycle


def _build_runtime(host: CoreLifecycle, sources: tuple[PluginSource, ...], *, revision_id: str, sandbox: Sandbox | None) -> PluginRuntime:
    """Assemble one runtime generation with every host callback bound to this core."""

    def catalog(lease: LeaseContext) -> CatalogSnapshot:
        snapshot = host.snapshot
        if snapshot.revision_id != lease.identity.revision_id:
            raise ValueError("the lease's revision is no longer the active capability revision")
        return host.governance.session_catalog(lease.identity.session_id, snapshot, lease=lease)

    return PluginRuntime(
        sources,
        workspace=host.workspace,
        revision_id=revision_id,
        store=host.store,
        usage_callback=host.reports.usage,
        budget_callback=host.store.owner_budget,
        spawn_child_callback=host.delegation.spawn_child,
        find_child_callback=host.delegation.find_keyed_child,
        join_child_callback=lambda parent, child, timeout, guard: host.delegation.join_child(
            parent,
            child,
            timeout_seconds=timeout,
            admission_guard=guard,
        ),
        wait_children_callback=lambda _owner, parent, children, guard: host.delegation.wait_children(parent, children, admission_guard=guard),
        acknowledge_child_completion_callback=lambda _owner, parent, child, run: host.delegation.acknowledge_child_completion(parent, child, run),
        send_child_callback=lambda parent, child, prompt, label, notify, guard: host.delegation.send_child(
            parent,
            child,
            prompt,
            label=label,
            notify_on_completion=notify,
            admission_guard=guard,
        ),
        send_parent_callback=lambda child, prompt, progress, await_reply, guard: host.delegation.send_parent(
            child,
            prompt,
            progress=progress,
            await_reply=await_reply,
            admission_guard=guard,
        ),
        cancel_child_callback=host.delegation.cancel_child,
        list_descendants_callback=host.delegation.list_descendants,
        read_child_snapshot_callback=host.delegation.read_child_snapshot,
        cancel_subtree_callback=lambda bound, target, run, reason: host.delegation.cancel_descendant_subtree(
            bound, target, expected_run_id=run, reason=reason
        ),
        model_query_callback=host.model_query.query,
        model_query_structured_callback=host.model_query.query_structured,
        progress_callback=host.commit_pipeline.report_progress,
        catalog_callback=catalog,
        config_summary_callback=lambda: host.snapshot.config_summary,
        trace_callback=host.reports.trace,
        session_read_only_callback=host.governance.session_read_only,
        validate_model_callback=host.validate_model_target,
        artifacts_dir=host.state_dir / "artifacts",
        local_root=host.state_dir / LOCAL_DIRECTORY,
        sandbox=sandbox,
        process_host=host.process_host,
    )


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
        entry=SlashEntry(path=("help",), argument="name"),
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
_HOOK_ORDER = {
    hook: index for index, hook in enumerate(("before_turn", "pre_tool", "post_tool", "context", "context_transform", "run_start", "run_end"))
}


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
    for owner, hook in runtime.context_hooks:
        add(owner, hook)
    for owner, ledger_kind in runtime.lifecycle_hooks:
        add(owner, {"session_start": "run_start", "session_end": "run_end"}[ledger_kind])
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
        host: CoreLifecycle,
        *,
        revision_id: str,
        config: ExecutionConfig,
        admission: Admission | None,
        plugins: tuple[PluginSource, ...],
        sandbox: Sandbox | None,
    ) -> CapabilityGeneration:
        if admission is not None and admission.revision_id != revision_id:
            raise ValueError("admission does not describe this generation")
        runtime = _build_runtime(host, plugins, revision_id=revision_id, sandbox=sandbox)
        try:
            if admission is not None and admission.validate is not None:
                admission.validate(runtime.provider_configuration_modes)
            bindings = runtime.tool_bindings
            commands = _CORE_COMMANDS
            if host.reload_manager is not None:
                bindings = MappingProxyType({**bindings, RELOAD_COMMAND.name: _RELOAD_TOOL})
                commands = (*commands, RELOAD_COMMAND)
            catalog = CatalogSnapshot(
                bindings=bindings,
                visible=bindings,
                commands=(*commands, *runtime.commands),
                providers=runtime.providers,
                views=tuple(ViewCatalogEntry(name=name, owner=owner) for name, owner in runtime.view_entries()),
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
        except BaseException:
            runtime.close()
            raise
