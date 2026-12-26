"""Plugin loading, admission checks, and the immutable tool/provider/command catalog."""

from __future__ import annotations

import fnmatch
import hashlib
import importlib.machinery
import importlib.util
import inspect
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Final, get_args

from jsonschema.protocols import Validator

from voidcode.sdk.commands import Command, CommandDescriptor, PrefixEntry
from voidcode.sdk.foreground import ForegroundContext
from voidcode.sdk.hooks import (
    ObservedFactKind,
)
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import (
    ModelContextLimits,
    ModelLimitsProvider,
    ProviderConfigurationMode,
    StreamableTurnProvider,
)
from voidcode.sdk.result_schema import schema_validator
from voidcode.sdk.tools import (
    Tool,
    ToolEffect,
)
from voidcode.sdk.views import PluginView, qualified_view_name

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

type PluginModuleCacheKey = tuple[Path, str, str]

_PLUGIN_CACHE_MAX_ENTRIES: Final[int] = 64


@dataclass(slots=True)
class _CachedPluginModule:
    mod_name: str
    module: ModuleType
    refcount: int = 0


_PLUGIN_CACHE_LOCK = threading.Lock()
_PLUGIN_MODULE_CACHE: OrderedDict[PluginModuleCacheKey, _CachedPluginModule] = OrderedDict()


def _remove_module_tree(mod_name: str) -> None:
    prefix = f"{mod_name}."
    for name in [name for name in sys.modules if name == mod_name or name.startswith(prefix)]:
        sys.modules.pop(name, None)


def _evict_unused_cached_modules_locked() -> list[str]:
    evicted: list[str] = []
    if len(_PLUGIN_MODULE_CACHE) <= _PLUGIN_CACHE_MAX_ENTRIES:
        return evicted
    for key, entry in list(_PLUGIN_MODULE_CACHE.items()):
        if len(_PLUGIN_MODULE_CACHE) <= _PLUGIN_CACHE_MAX_ENTRIES:
            break
        if entry.refcount == 0:
            _PLUGIN_MODULE_CACHE.pop(key)
            evicted.append(entry.mod_name)
    return evicted


def release_cached_plugin_modules(keys: Sequence[PluginModuleCacheKey]) -> None:
    """Decrement refcounts for cached plugin modules and evict unused LRU overflow."""
    if not keys:
        return
    evicted: list[str] = []
    with _PLUGIN_CACHE_LOCK:
        for key in keys:
            entry = _PLUGIN_MODULE_CACHE.get(key)
            if entry is not None and entry.refcount > 0:
                entry.refcount -= 1
        evicted.extend(_evict_unused_cached_modules_locked())
    for mod_name in evicted:
        _remove_module_tree(mod_name)


def _hash_plugin_source(root: Path, entry_module: Path) -> tuple[str, bytes]:
    digest = hashlib.blake2b(digest_size=16)
    entry_bytes = entry_module.read_bytes()
    rel_paths: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name != "__pycache__" and not name.startswith("."))
        base = Path(dirpath)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = base / filename
            rel_paths.append((path.relative_to(root).as_posix(), path))
    rel_paths.sort(key=lambda item: item[0])
    for rel_posix, path in rel_paths:
        data = entry_bytes if path == entry_module else path.read_bytes()
        digest.update(rel_posix.encode("utf-8"))
        digest.update(b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest(), entry_bytes


def _exec_plugin_module(
    plugin_id: str,
    root: Path,
    entry_module: Path,
    mod_name: str,
    entry_bytes: bytes,
) -> ModuleType:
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
    try:
        # Compile from current source bytes: pyc validation is second-granularity,
        # so a same-second source rewrite would otherwise serve stale code.
        code = loader.source_to_code(entry_bytes, str(entry_module))
        exec(code, mod.__dict__)
    except BaseException:
        _remove_module_tree(mod_name)
        raise
    return mod


def _acquire_plugin_module(
    plugin_id: str,
    root: Path,
    entry_module: Path,
    fallback_namespace: str,
) -> tuple[ModuleType, PluginModuleCacheKey | None, str]:
    digest, entry_bytes = _hash_plugin_source(root, entry_module)
    key: PluginModuleCacheKey = (root, plugin_id, digest)
    with _PLUGIN_CACHE_LOCK:
        cached = _PLUGIN_MODULE_CACHE.get(key)
        if cached is not None:
            if sys.modules.get(cached.mod_name) is cached.module:
                _PLUGIN_MODULE_CACHE.move_to_end(key)
                cached.refcount += 1
                return cached.module, key, cached.mod_name
            _PLUGIN_MODULE_CACHE.pop(key)

    # Flat content-addressed module name per (plugin id, source digest): no synthetic
    # parent package to fabricate, "-" is encoded to avoid collisions, and edited bytes
    # load into a fresh namespace without disturbing live generations.
    safe_id = plugin_id.replace("_", "__").replace("-", "_")
    mod_name = f"voidcode_cached_plugin__{safe_id}__{digest}"
    if mod_name in sys.modules:
        unique_name = f"{fallback_namespace}__{safe_id}"
        mod = _exec_plugin_module(plugin_id, root, entry_module, unique_name, entry_bytes)
        return mod, None, unique_name

    mod = _exec_plugin_module(plugin_id, root, entry_module, mod_name, entry_bytes)
    evicted: list[str] = []
    discard_duplicate = False
    with _PLUGIN_CACHE_LOCK:
        existing = _PLUGIN_MODULE_CACHE.get(key)
        if existing is not None and sys.modules.get(existing.mod_name) is existing.module:
            _PLUGIN_MODULE_CACHE.move_to_end(key)
            existing.refcount += 1
            discard_duplicate = True
            winner = existing.module
            winner_name = existing.mod_name
        else:
            _PLUGIN_MODULE_CACHE[key] = _CachedPluginModule(mod_name=mod_name, module=mod, refcount=1)
            for stale_key, stale_entry in list(_PLUGIN_MODULE_CACHE.items()):
                if stale_key != key and stale_key[0] == root and stale_key[1] == plugin_id and stale_entry.refcount == 0:
                    _PLUGIN_MODULE_CACHE.pop(stale_key)
                    evicted.append(stale_entry.mod_name)
            evicted.extend(_evict_unused_cached_modules_locked())
            winner = mod
            winner_name = mod_name
    if discard_duplicate:
        _remove_module_tree(mod_name)
    for old_name in evicted:
        _remove_module_tree(old_name)
    return winner, key, winner_name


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
        try:
            mod, cache_key, mod_name = _acquire_plugin_module(plugin_id, root, entry_module, self._namespace)
        except Exception as exc:
            detail = str(exc)
            if isinstance(exc, SyntaxError) and exc.filename:
                # SyntaxError.__str__ only shows the basename, ambiguous for plugin submodules.
                path = Path(exc.filename)
                label = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
                location = f"{label}:{exc.lineno}" if exc.lineno is not None else label
                detail = f"{exc.msg} ({location})"
            raise ValueError(f"Plugin {plugin_id} module import failed: {type(exc).__name__}: {detail}") from exc
        if cache_key is not None:
            self._cached_module_keys.append(cache_key)
        else:
            self._modules.append(mod_name)
            prefix = f"{mod_name}."
            for name in list(sys.modules):
                if name.startswith(prefix) and name not in self._modules:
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
            if not isinstance(tool, Tool):
                raise ValueError(f"Plugin {plugin_id} returned a tool without a registered handler")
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
            if not isinstance(command, Command):
                raise ValueError(f"Plugin {plugin_id} returned a command without a registered handler")
            definition = command.definition
            name = definition.name
            if name in RESERVED_COMMAND_NAMES or any(name.startswith(prefix) for prefix in RESERVED_COMMAND_PREFIXES):
                raise ValueError(f"Command '{name}' in plugin {plugin_id} is a reserved command name or prefix")
            if name in self._commands:
                raise ValueError(f"Plugin {plugin_id} registers duplicate command name: {name}")
            if command.prepare_input is not None:
                _check_arity(command.prepare_input, 2, f"Plugin {plugin_id} command {name} input preparation")
            self._commands[name] = (command, plugin_id)

        seen_providers: set[str] = set()
        for provider in plugin_instance.providers:
            name = provider.name
            mode = getattr(provider, "configuration_mode", None)
            if mode not in ("workspace", "independent"):
                raise ValueError(f"Plugin {plugin_id} provider {name!r} must explicitly declare configuration_mode")
            if name in seen_providers or name in self._providers:
                raise ValueError(f"Plugin {plugin_id} registers duplicate provider name: {name}")
            seen_providers.add(name)
            self._providers[name] = (provider, plugin_id)
            self._provider_modes[name] = mode

        seen_views: set[str] = set()
        for view in plugin_instance.views:
            if not isinstance(view, PluginView):
                raise ValueError(f"Plugin {plugin_id} returned an unregistered view callback")
            name = view.name
            _check_arity(view.render, 2, f"Plugin {plugin_id} view {name} render callback")
            key = qualified_view_name(plugin_id, name)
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
            _check_arity(plugin_instance.observer.handler, 3, f"Plugin {plugin_id} observer callback")
            self._observers.append(ObserverEntry(plugin_instance.observer.handler, plugin_instance.observer.kinds, plugin_id))
        if plugin_instance.foreground_composition is not None:
            _check_arity(plugin_instance.foreground_composition, 1, f"Plugin {plugin_id} foreground_composition callback")
        if plugin_instance.post_tool is not None:
            _check_arity(plugin_instance.post_tool.handler, 3, f"Plugin {plugin_id} post_tool callback")
            post_effects = frozenset(plugin_instance.post_tool.effects) if plugin_instance.post_tool.effects is not None else None
            self._post_tool_hooks.append(
                PostToolHookEntry(
                    callback=plugin_instance.post_tool.handler,
                    match=plugin_instance.post_tool.match,
                    mutating=plugin_instance.post_tool.mutating,
                    owner=plugin_id,
                    effects=post_effects,
                )
            )
        # The journal kind participates in historical per-run deduplication.
        # SDK names describe runs; preserve the durable ledger keys.
        for kind, sdk_name, callback in (
            ("session_start", "run_start", plugin_instance.run_start),
            ("session_end", "run_end", plugin_instance.run_end),
        ):
            if callback is not None:
                _check_arity(callback, 3, f"Plugin {plugin_id} {sdk_name} callback")
                self._lifecycle_hooks[(plugin_id, kind)] = callback
        if plugin_instance.pre_tool is not None:
            _check_arity(plugin_instance.pre_tool.handler, 3, f"Plugin {plugin_id} pre_tool callback")
            pre_effects = frozenset(plugin_instance.pre_tool.effects) if plugin_instance.pre_tool.effects is not None else None
            self._pre_tool_hooks.append(
                PreToolHookEntry(
                    callback=plugin_instance.pre_tool.handler,
                    match=plugin_instance.pre_tool.match,
                    mutating=plugin_instance.pre_tool.mutating,
                    owner=plugin_id,
                    effects=pre_effects,
                )
            )
        if plugin_instance.tool_policy is not None:
            _check_arity(plugin_instance.tool_policy.handler, 3, f"Plugin {plugin_id} tool_policy callback")
            if self._tool_policy is not None:
                raise ValueError(
                    f"Plugin {plugin_id} registers a duplicate tool policy; {self._tool_policy.owner} already owns the generation's tool policy"
                )
            policy_effects = frozenset(plugin_instance.tool_policy.effects) if plugin_instance.tool_policy.effects is not None else None
            self._tool_policy = ToolPolicyEntry(
                callback=plugin_instance.tool_policy.handler,
                match=plugin_instance.tool_policy.match,
                effects=policy_effects,
                owner=plugin_id,
            )
        if plugin_instance.prepare_deactivate is not None:
            _check_arity(plugin_instance.prepare_deactivate, 4, f"Plugin {plugin_id} prepare_deactivate callback")
        if plugin_instance.prepare_fork is not None:
            _check_arity(plugin_instance.prepare_fork, 2, f"Plugin {plugin_id} prepare_fork callback")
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
            descriptors.append(
                CommandDescriptor(
                    name=definition.name,
                    owner=plugin_id,
                    description=definition.description,
                    argument_schema=definition.argument_schema,
                    effects=tuple(sorted(definition.effects, key=lambda effect: effect.value)),
                    busy_gate=definition.busy_gate,
                    entry=entry,
                    has_input=command.prepare_input is not None,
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
                self._command_validators[desc.name] = schema_validator(schema_json)
                prep_schema = dict(schema_json)
                # Preparation validates supplied keys/types only: invocation-required
                # fields stay missing until the real submit, so bare forms keep opening.
                prep_schema.pop("required", None)
                self._command_prep_validators[desc.name] = schema_validator(prep_schema)
            else:
                self._command_validators[desc.name] = None
                self._command_prep_validators[desc.name] = None
        self._view_names = tuple(self._views)
        self._observer_owners: dict[ObservedFactKind, tuple[str, ...]] = {
            fact_type: tuple(entry.owner for entry in self._observers if fact_type in entry.kinds) for fact_type in get_args(ObservedFactKind)
        }

    @property
    def providers(self) -> tuple[str, ...]:
        return self._provider_names

    @property
    def provider_configuration_modes(self) -> Mapping[str, ProviderConfigurationMode]:
        return MappingProxyType(self._provider_modes)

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

    def view_identity(self, key: str) -> tuple[str, str]:
        """Registered name and owner for an exact catalog lookup key."""
        registration, owner = self._views[key]
        return registration.name, owner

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

    def command_validator(self, name: str) -> Validator | None:
        """Return the precompiled JSON Schema validator for command ``name``, if any."""
        return self._command_validators.get(name)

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
