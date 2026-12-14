"""Plugin loading, admission checks, and the immutable tool/provider/command catalog."""

from __future__ import annotations

import fnmatch
import importlib.machinery
import importlib.util
import inspect
import sys
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import get_args

import jsonschema
from jsonschema.protocols import Validator

from voidcode.sdk._schema_cache import check_draft202012_schema
from voidcode.sdk.commands import CommandDescriptor, CommandInput, PrefixEntry, PydanticCommand
from voidcode.sdk.foreground import ForegroundContext
from voidcode.sdk.hooks import (
    ObservedFactKind,
)
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import (
    ModelContextLimits,
    ModelLimitsProvider,
    StreamableTurnProvider,
)
from voidcode.sdk.services import BackgroundContext
from voidcode.sdk.tools import (
    ToolEffect,
)

from ._base import (
    RESERVED_COMMAND_NAMES,
    RESERVED_COMMAND_PREFIXES,
    RESERVED_TOOL_NAMES,
    ObserverEntry,
    PostToolHookEntry,
    PreToolHookEntry,
    ToolPolicyEntry,
)
from ._contracts import EffectiveTool, PluginSource
from ._state import PluginState


def _check_model_schema(owner: str, name: str, declared: Mapping[str, object], generated: Mapping[str, object]) -> None:
    if json_wire_object(declared) != json_wire_object(generated):
        raise ValueError(f"Plugin {owner} {name} argument schema must match its Pydantic declaration")


def _schema_accepts_string(schema: object) -> bool:
    if not isinstance(schema, Mapping):
        return False
    declared_type = schema.get("type")
    if declared_type == "string" or (isinstance(declared_type, (list, tuple)) and "string" in declared_type):
        return True
    return any(
        isinstance(variants, (list, tuple)) and any(_schema_accepts_string(item) for item in variants)
        for variants in (schema.get("anyOf"), schema.get("oneOf"))
    )


class PluginCatalog(PluginState):
    """Plugin loading, admission checks, and the immutable tool/provider/command catalog."""

    def _load_plugin(self, source: PluginSource) -> None:
        plugin_id = source.plugin_id
        root = source.root.resolve()
        entry_module = root / "__init__.py"
        if not entry_module.is_file():
            raise ValueError(f"Plugin {plugin_id} root is not a package (no __init__.py): {root}")
        # Flat unique module name per runtime + id: no synthetic parent package to fabricate,
        # and "-" is encoded so distinct ids can never collide after normalization.
        safe_id = plugin_id.replace("_", "__").replace("-", "_")
        mod_name = f"{self._namespace}__{safe_id}"
        spec = importlib.util.spec_from_file_location(
            mod_name,
            str(entry_module),
            submodule_search_locations=[str(root)],
        )
        if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
            raise ValueError(f"Failed to create module spec for plugin {plugin_id}: {entry_module}")
        loader = spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        self._modules.append(mod_name)
        try:
            # Compile from current source bytes: pyc validation is second-granularity,
            # so a same-second source rewrite would otherwise serve stale code.
            source_bytes = loader.get_data(str(entry_module))
            code = loader.source_to_code(source_bytes, str(entry_module))
            exec(code, mod.__dict__)
        finally:
            for name in list(sys.modules):
                if name.startswith(f"{mod_name}.") and name not in self._modules:
                    self._modules.append(name)

        factory: object = getattr(mod, "create_plugin", None)
        if factory is None or not callable(factory):
            raise ValueError(f"Plugin {plugin_id} does not export create_plugin")
        try:
            plugin_instance: object = factory(json_wire_object(source.config))
        except Exception as exc:
            raise ValueError(f"Plugin {plugin_id} factory failed: {exc}") from exc
        if not isinstance(plugin_instance, Plugin):
            raise ValueError(f"Plugin {plugin_id} factory returned {type(plugin_instance).__name__}, expected Plugin")
        # Recorded before registration validation: a duplicate/reserved name must still close.
        self._plugins[plugin_id] = plugin_instance

        for tool in plugin_instance.tools:
            definition = tool.definition
            name = definition.name
            if name in RESERVED_TOOL_NAMES:
                raise ValueError(f"Tool '{name}' in plugin {plugin_id} is a reserved tool name")
            if name in self._tools:
                raise ValueError(f"Plugin {plugin_id} registers duplicate tool name: {name}")
            self._tools[name] = EffectiveTool(definition, tool, plugin_id, name)

        if plugin_instance.tool_source is not None:
            _check_arity(plugin_instance.tool_source, 2, f"Plugin {plugin_id} tool source")
            self._tool_sources[plugin_id] = plugin_instance.tool_source

        for command in plugin_instance.commands:
            definition = command.definition
            name = definition.name
            if name in RESERVED_COMMAND_NAMES or any(name.startswith(prefix) for prefix in RESERVED_COMMAND_PREFIXES):
                raise ValueError(f"Command '{name}' in plugin {plugin_id} is a reserved command name or prefix")
            if name in self._commands:
                raise ValueError(f"Plugin {plugin_id} registers duplicate command name: {name}")
            if isinstance(command, PydanticCommand) and definition.argument_schema:
                raise ValueError(f"Plugin {plugin_id} command {name} must use args_model as its only argument schema")
            if isinstance(command, CommandInput):
                _check_arity(command.prepare_input, 2, f"Plugin {plugin_id} command {name} input preparation")
            self._commands[name] = (command, plugin_id)

        seen_providers: set[str] = set()
        for provider in plugin_instance.providers:
            name = provider.name
            if name in seen_providers or name in self._providers:
                raise ValueError(f"Plugin {plugin_id} registers duplicate provider name: {name}")
            seen_providers.add(name)
            self._providers[name] = (provider, plugin_id)

        seen_views: set[str] = set()
        for view in plugin_instance.views:
            name = view.name
            key = name if name.startswith(f"{plugin_id}.") else f"{plugin_id}.{name}"
            if name in seen_views or key in self._views:
                raise ValueError(f"Plugin {plugin_id} registers duplicate view name: {name}")
            seen_views.add(name)
            self._views[key] = (view, plugin_id)

        if plugin_instance.context is not None:
            _check_arity(plugin_instance.context, 2, f"Plugin {plugin_id} context callback")
            self._context_callbacks[plugin_id] = plugin_instance.context
        if plugin_instance.context_transform is not None:
            _check_arity(plugin_instance.context_transform, 3, f"Plugin {plugin_id} context transform callback")
            self._context_transform_callbacks[plugin_id] = plugin_instance.context_transform
        if plugin_instance.context_overflow is not None:
            _check_arity(plugin_instance.context_overflow, 3, f"Plugin {plugin_id} context overflow callback")
            self._context_overflow_callbacks[plugin_id] = plugin_instance.context_overflow
        if plugin_instance.before_turn is not None:
            _check_arity(plugin_instance.before_turn, 2, f"Plugin {plugin_id} before_turn callback")
            self._before_turn_callbacks[plugin_id] = plugin_instance.before_turn
        if plugin_instance.observer is not None:
            _check_arity(plugin_instance.observer, 3, f"Plugin {plugin_id} observer callback")
            self._observers.append(ObserverEntry(plugin_instance.observer, plugin_instance.observed_facts, plugin_id))
        if plugin_instance.background_action is not None:
            _check_arity(plugin_instance.background_action, 1, f"Plugin {plugin_id} background_action callback")
        if plugin_instance.foreground_composition is not None:
            _check_arity(plugin_instance.foreground_composition, 1, f"Plugin {plugin_id} foreground_composition callback")
        if plugin_instance.post_tool is not None:
            _check_arity(plugin_instance.post_tool, 3, f"Plugin {plugin_id} post_tool callback")
            post_effects = frozenset(plugin_instance.post_tool_effects) if plugin_instance.post_tool_effects is not None else None
            self._post_tool_hooks.append(
                PostToolHookEntry(
                    callback=plugin_instance.post_tool,
                    match=plugin_instance.post_tool_match,
                    mutating=plugin_instance.post_tool_mutating,
                    owner=plugin_id,
                    effects=post_effects,
                )
            )
        for kind, callback in (
            ("session_start", plugin_instance.session_start),
            ("session_end", plugin_instance.session_end),
        ):
            if callback is not None:
                _check_arity(callback, 3, f"Plugin {plugin_id} {kind} callback")
                self._lifecycle_hooks[(plugin_id, kind)] = callback
        if plugin_instance.pre_tool is not None:
            _check_arity(plugin_instance.pre_tool, 3, f"Plugin {plugin_id} pre_tool callback")
            pre_effects = frozenset(plugin_instance.pre_tool_effects) if plugin_instance.pre_tool_effects is not None else None
            self._pre_tool_hooks.append(
                PreToolHookEntry(
                    callback=plugin_instance.pre_tool,
                    match=plugin_instance.pre_tool_match,
                    mutating=plugin_instance.pre_tool_mutating,
                    owner=plugin_id,
                    effects=pre_effects,
                )
            )
        if plugin_instance.tool_policy is not None:
            _check_arity(plugin_instance.tool_policy, 3, f"Plugin {plugin_id} tool_policy callback")
            if self._tool_policy is not None:
                raise ValueError(
                    f"Plugin {plugin_id} registers a duplicate tool policy; {self._tool_policy.owner} already owns the generation's tool policy"
                )
            policy_effects = frozenset(plugin_instance.tool_policy_effects) if plugin_instance.tool_policy_effects is not None else None
            self._tool_policy = ToolPolicyEntry(
                callback=plugin_instance.tool_policy,
                match=plugin_instance.tool_policy_match,
                effects=policy_effects,
                owner=plugin_id,
            )
        if plugin_instance.prepare_deactivate is not None:
            _check_arity(plugin_instance.prepare_deactivate, 4, f"Plugin {plugin_id} prepare_deactivate callback")
        if plugin_instance.prepare_fork is not None:
            _check_arity(plugin_instance.prepare_fork, 2, f"Plugin {plugin_id} prepare_fork callback")
        if plugin_instance.inspect_fork_effects is not None:
            _check_arity(plugin_instance.inspect_fork_effects, 1, f"Plugin {plugin_id} inspect_fork_effects callback")
        if plugin_instance.settle_fork_effects is not None:
            _check_arity(plugin_instance.settle_fork_effects, 1, f"Plugin {plugin_id} settle_fork_effects callback")
        for query in plugin_instance.queries:
            if query.name in self._queries:
                raise ValueError(f"Duplicate query name registered across plugins: {query.name}")
            _check_arity(query.handler, 2, f"Plugin {plugin_id} query {query.name} handler")
            self._queries[query.name] = (query.handler, plugin_id)
        for reader in plugin_instance.resource_readers:
            existing = self._resource_readers.get(reader.scheme)
            if existing is not None:
                raise ValueError(f"Duplicate resource scheme {reader.scheme!r} registered by {plugin_id} and {existing[1]}")
            _check_arity(reader.handler, 3, f"Plugin {plugin_id} resource reader {reader.scheme} handler")
            if reader.enumerate is not None:
                _check_arity(reader.enumerate, 3, f"Plugin {plugin_id} resource reader {reader.scheme} enumerate handler")
            if reader.search is not None:
                _check_arity(reader.search, 3, f"Plugin {plugin_id} resource reader {reader.scheme} search handler")
            self._resource_readers[reader.scheme] = (reader, plugin_id)

    def _build_catalog(self) -> None:
        self._provider_names = tuple(self._providers)
        descriptors: list[CommandDescriptor] = []
        prefix_claims: dict[str, str] = {}
        for command, plugin_id in self._commands.values():
            definition = command.definition
            entry = definition.entry
            if isinstance(entry, PrefixEntry):
                previous = prefix_claims.get(entry.prefix)
                if previous is not None:
                    raise ValueError(f"Prefix {entry.prefix!r} is claimed by commands {previous!r} and {definition.name!r}")
                prefix_claims[entry.prefix] = definition.name
            schema = command.argument_schema() if isinstance(command, PydanticCommand) else definition.argument_schema
            descriptors.append(
                CommandDescriptor(
                    name=definition.name,
                    owner=plugin_id,
                    description=definition.description,
                    argument_schema=schema,
                    effects=tuple(sorted(definition.effects, key=lambda effect: effect.value)),
                    busy_gate=definition.busy_gate,
                    entry=entry,
                    has_input=isinstance(command, CommandInput),
                    default_shortcut=definition.default_shortcut,
                )
            )
        self._command_descs = tuple(descriptors)
        self._command_map = {desc.name: desc for desc in self._command_descs}
        self._command_map_view: Mapping[str, CommandDescriptor] = MappingProxyType(self._command_map)
        self._command_validators: dict[str, Validator | None] = {}
        self._command_prep_validators: dict[str, Validator | None] = {}
        for desc in self._command_descs:
            entry = desc.entry
            if entry is not None and entry.argument is not None:
                properties = desc.argument_schema.get("properties")
                prop = properties.get(entry.argument) if isinstance(properties, Mapping) else None
                if not _schema_accepts_string(prop):
                    raise ValueError(f"Command {desc.name} entry argument must name a declared string property")
            if desc.argument_schema:
                schema_json = json_wire_object(desc.argument_schema)
                try:
                    check_draft202012_schema(schema_json)
                except jsonschema.exceptions.SchemaError as err:
                    raise ValueError(f"Plugin {desc.owner} command {desc.name} has an invalid argument schema: {err.message}") from err
                self._command_validators[desc.name] = jsonschema.Draft202012Validator(schema_json)
                prep_schema = dict(schema_json)
                # Preparation validates supplied keys/types only: invocation-required
                # fields stay missing until the real submit, so bare forms keep opening.
                prep_schema.pop("required", None)
                self._command_prep_validators[desc.name] = jsonschema.Draft202012Validator(prep_schema)
            else:
                self._command_validators[desc.name] = None
                self._command_prep_validators[desc.name] = None
        self._view_names = tuple(self._views)
        self._view_owners = {name: plugin_id for name, (_, plugin_id) in self._views.items()}
        self._observer_owners: dict[ObservedFactKind, tuple[str, ...]] = {
            fact_type: tuple(entry.owner for entry in self._observers if fact_type in entry.kinds) for fact_type in get_args(ObservedFactKind)
        }

    @property
    def providers(self) -> tuple[str, ...]:
        return self._provider_names

    def query_names(self) -> tuple[str, ...]:
        return tuple(self._queries)

    def provider_supports_streaming(self, provider: str) -> bool:
        """Whether the registered provider answers stream_turn; unknown names never do."""
        entry = self._providers.get(provider)
        return entry is not None and isinstance(entry[0], StreamableTurnProvider)

    def provider_model_limits(self, provider: str, model_name: str) -> ModelContextLimits | None:
        """Advertised context limits for one model; ``None`` when unknown or unadvertised.

        Limits are advisory input to projection sizing only: an unregistered
        provider, a provider without the probe, or a failing probe all degrade
        to unknown rather than breaking dispatch assembly.
        """
        if not isinstance(model_name, str) or not model_name.strip():
            return None
        entry = self._providers.get(provider)
        if entry is None or not isinstance(entry[0], ModelLimitsProvider):
            return None
        try:
            limits = entry[0].model_limits(model_name)
        except Exception:
            return None
        return limits if isinstance(limits, ModelContextLimits) or limits is None else None

    @property
    def commands(self) -> tuple[CommandDescriptor, ...]:
        return self._command_descs

    @property
    def tool_bindings(self) -> Mapping[str, EffectiveTool]:
        return MappingProxyType(self._tools)

    @property
    def command_descriptors(self) -> Mapping[str, CommandDescriptor]:
        return self._command_map_view

    def command_retries_state_conflict(self, name: str) -> bool:
        """Whether one registered command opted into bounded state-conflict re-runs."""
        entry = self._commands.get(name)
        return False if entry is None else entry[0].definition.retry_state_conflict

    @property
    def views(self) -> tuple[str, ...]:
        return self._view_names

    def view_owner(self, view_name: str) -> str:
        if view_name in self._view_owners:
            return self._view_owners[view_name]
        matches = [owner for _key, (view, owner) in self._views.items() if view.name == view_name]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise KeyError(f"Ambiguous view name {view_name!r}; qualify with <owner>.{view_name}")
        raise KeyError(f"View {view_name} not found in catalog")

    def view_entries(self) -> tuple[tuple[str, str], ...]:
        """Registered ``(view.name, owner)`` pairs in admission order."""
        return tuple((view.name, owner) for view, owner in self._views.values())

    @property
    def plugin_ids(self) -> tuple[str, ...]:
        """The plugin ids this runtime actually loaded, in admission order."""
        return tuple(self._plugins)

    @property
    def observer_owners(self) -> Mapping[ObservedFactKind, tuple[str, ...]]:
        """Fact kind -> owners that registered it in this generation."""
        return dict(self._observer_owners)

    @property
    def lifecycle_hooks(self) -> tuple[tuple[str, str], ...]:
        """Declared lifecycle hooks: (owner, kind) pairs, kinds session_start/session_end."""
        return tuple(self._lifecycle_hooks)

    @property
    def context_hooks(self) -> tuple[tuple[str, str], ...]:
        """Declared context callbacks: (owner, kind) pairs, kinds context/context_transform/before_turn."""
        return tuple(
            [(plugin_id, "before_turn") for plugin_id in sorted(self._before_turn_callbacks)]
            + [(plugin_id, "context") for plugin_id in sorted(self._context_callbacks)]
            + [(plugin_id, "context_transform") for plugin_id in sorted(self._context_transform_callbacks)]
        )

    @staticmethod
    def _matches_tool_pattern(tool_name: str, patterns: tuple[str, ...]) -> bool:
        return any(pattern == "*" or pattern == tool_name or fnmatch.fnmatchcase(tool_name, pattern) for pattern in patterns)

    @classmethod
    def _filter_tool_hooks(
        cls,
        hooks: Sequence[PreToolHookEntry | PostToolHookEntry],
        tool_name: str,
        effects: frozenset[ToolEffect] | None,
    ) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return tuple(
            (entry.owner, entry.match, entry.mutating)
            for entry in hooks
            if cls._matches_tool_pattern(tool_name, entry.match)
            and (entry.effects is None or (effects is not None and bool(effects & entry.effects)))
        )

    @property
    def pre_tool_hooks(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        """Declared pre-tool gates: (owner, tool match patterns, mutating)."""
        return tuple((entry.owner, entry.match, entry.mutating) for entry in self._pre_tool_hooks)

    def pre_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        """Declared pre-tool gates matching ``tool_name`` and optional declared tool effects."""
        return self._filter_tool_hooks(self._pre_tool_hooks, tool_name, effects)

    @property
    def tool_policy_entry(self) -> tuple[str, tuple[str, ...]] | None:
        """The generation's single tool policy as ``(owner, tool match patterns)``, or None."""
        if self._tool_policy is None:
            return None
        return self._tool_policy.owner, self._tool_policy.match

    def tool_policy_owner_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> str | None:
        """The tool-policy owner matching ``tool_name`` and optional declared tool effects, or None."""
        entry = self._tool_policy
        if entry is None:
            return None
        if self._matches_tool_pattern(tool_name, entry.match) and (entry.effects is None or (effects is not None and bool(effects & entry.effects))):
            return entry.owner
        return None

    def background_driver(self, owner: str) -> Callable[[BackgroundContext], None] | None:
        """The background driver one owner registered, or None when it declares none."""
        plugin = self._plugins.get(owner)
        return plugin.background_action if plugin is not None else None

    def foreground_composition_driver(self, owner: str) -> Callable[[ForegroundContext], None] | None:
        """The foreground composition driver one owner registered, or None when it declares none."""
        plugin = self._plugins.get(owner)
        return plugin.foreground_composition if plugin is not None else None

    @property
    def resource_schemes(self) -> tuple[str, ...]:
        """Resource reader schemes admitted in this generation (sorted)."""
        return tuple(sorted(self._resource_readers))

    @property
    def post_tool_hooks(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        """Declared post-tool hooks: (owner, tool match patterns, mutating)."""
        return tuple((entry.owner, entry.match, entry.mutating) for entry in self._post_tool_hooks)

    def post_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        """Declared post-tool hooks matching ``tool_name`` and optional declared tool effects."""
        return self._filter_tool_hooks(self._post_tool_hooks, tool_name, effects)


def _check_arity(fn: Callable[..., object], expected_arity: int, name: str) -> None:
    try:
        sig = inspect.signature(fn)
        sig.bind(*([None] * expected_arity))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must accept {expected_arity} positional arguments: {exc}") from exc
