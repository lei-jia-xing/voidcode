"""Product wiring: admission assembly, generation adoption, and core bootstrap."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import uuid4

from ._paths import state_directory as state_directory
from .auth_store import AuthStore, auth_path
from .config import (
    CONFIG_FILE_NAME,
    Config,
    PluginEntry,
    load_config,
    parse_config,
    resolve_providers,
)
from .core.activation import (
    PRIVATE_DIR_NAME,
    Admission,
    ExecutionConfig,
    ExecutionPolicy,
    SandboxPolicy,
    load_private_snapshot,
    plan_state_copies,
    write_private_snapshot,
)
from .core.engine import Core
from .core.events import EventType
from .core.plugins import PluginRuntime, PluginSource
from .core.processes import ProcessHost
from .core.sandbox import ENV_BASELINE_KEYS, SandboxBackend, check_helper
from .core.state_lock import STATE_LOCK_FILENAME, state_directory_lease
from .core.storage.store import (
    DATABASE_FILENAME,
    CheckpointKind,
    EventDraft,
    SessionStatus,
    SqliteStore,
    canonical_json,
    inspect_existing_workspace,
)
from .core.workspace_lock import workspace_lease as _workspace_lease
from .sdk.json_values import json_wire_object
from .sdk.plugin import StateScope

if TYPE_CHECKING:
    from .sdk.client import SessionClient

BUNDLED_PLUGIN_IDS = (
    "ast_grep",
    "ask",
    "btw",
    "compaction",
    "cron",
    "subagents",
    "exec",
    "eval",
    "files",
    "find",
    "goal",
    "hooks",
    "lsp",
    "mcp",
    "plan",
    "providers",
    "review",
    "skills",
    "snapshots",
    "todo",
    "user_shell",
    "web",
    "workflows",
)

#: Shipped resource/optional plugins left disabled unless explicitly enabled in voidcode.toml.
OPTIONAL_BUNDLED_PLUGIN_IDS = (
    "archive",
    "sqlite",
)


def bundled_sources(package_root: Path | None = None) -> dict[str, Path]:
    """The plugin sources shipped with one installation: id -> source directory."""
    root = Path(__file__).resolve().parent if package_root is None else Path(package_root)
    bundled = root / "plugins"
    return {plugin_id: bundled / plugin_id.replace("-", "_") for plugin_id in (*BUNDLED_PLUGIN_IDS, *OPTIONAL_BUNDLED_PLUGIN_IDS)}


#: Workspace-local plugin discovery root, relative to the workspace.
DISCOVERY_PLUGINS_DIR = Path(".voidcode") / "plugins"

_PLUGIN_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")


def _discovered_child_dirs(workspace: Path) -> list[Path]:
    base = Path(workspace) / DISCOVERY_PLUGINS_DIR
    if not base.is_dir():
        return []
    return [child for child in sorted(base.iterdir()) if child.is_dir()]


def _check_discovered_id(child: Path) -> None:
    if _PLUGIN_ID_PATTERN.fullmatch(child.name) is None:
        raise ValueError(f"discovered plugin directory {child} is not a valid plugin id (expected ^[a-z][a-z0-9_-]*$)")


def discover_plugin_entries(workspace: Path) -> dict[str, PluginEntry]:
    """Workspace-local code plugins under ``.voidcode/plugins/<id>/`` (with ``__init__.py``).

    Discovery only ever *adds* enabled entries: an explicit ``voidcode.toml`` entry
    for the same id (including ``enabled = false``) always overrides the discovered
    one. A candidate directory (one holding ``__init__.py`` or ``bundle.json``)
    whose name is not a valid plugin id is a visible error, never a silent skip.
    """
    entries: dict[str, PluginEntry] = {}
    for child in _discovered_child_dirs(workspace):
        if not (child / "__init__.py").is_file():
            continue
        _check_discovered_id(child)
        entries[child.name] = PluginEntry(enabled=True, path=f"{DISCOVERY_PLUGINS_DIR.as_posix()}/{child.name}")
    return entries


def discover_bundle_entries(workspace: Path) -> dict[str, PluginEntry]:
    """Workspace-local zero-code bundles: ``.voidcode/plugins/<id>/bundle.json`` without code."""
    entries: dict[str, PluginEntry] = {}
    for child in _discovered_child_dirs(workspace):
        if (child / "__init__.py").is_file() or not (child / "bundle.json").is_file():
            continue
        _check_discovered_id(child)
        entries[child.name] = PluginEntry(enabled=True, path=f"{DISCOVERY_PLUGINS_DIR.as_posix()}/{child.name}")
    return entries


def merged_entries(
    config: Config,
    bundled_sources_: Mapping[str, Path],
    discovered: Mapping[str, PluginEntry] | None = None,
) -> dict[str, PluginEntry]:
    """Every configured entry: bundled defaults, then discovered, then the user's entries on top."""
    optional = frozenset(OPTIONAL_BUNDLED_PLUGIN_IDS)
    entries = {plugin_id: config.plugins.get(plugin_id, PluginEntry(enabled=plugin_id not in optional)) for plugin_id in bundled_sources_}
    if discovered:
        entries.update(discovered)
    entries.update(config.plugins)
    return entries


def _source_digest(root: Path) -> str:
    """Deterministic sha256 over one plugin source tree (path + bytes, caches excluded)."""
    digest = hashlib.sha256()
    for path in sorted(
        candidate for candidate in root.rglob("*") if candidate.is_file() and "__pycache__" not in candidate.parts and candidate.suffix != ".pyc"
    ):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _plugin_metadata(root: Path, plugin_id: str) -> dict[str, str]:
    """Display-only ``plugin.json`` metadata (name/version/description); never trust input."""
    manifest = root / "plugin.json"
    if not manifest.is_file():
        return {}
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"plugin {plugin_id} has an unreadable plugin.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"plugin {plugin_id} plugin.json must be a JSON object")
    metadata: dict[str, str] = {}
    for key in ("name", "version", "description"):
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"plugin {plugin_id} plugin.json field {key!r} must be a string")
        metadata[key] = value
    return metadata


class _BundleManifest(NamedTuple):
    """One parsed zero-code bundle: synthesized entries plus directory contributions."""

    plugins: dict[str, Mapping[str, object]]
    disable: tuple[str, ...]
    skills_dirs: tuple[str, ...]
    agents_dirs: tuple[str, ...]


def _bundle_string_list(raw: object, *, bundle_id: str, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError(f"bundle {bundle_id} field {field!r} must be a list of non-empty strings")
    return tuple(raw)


def _parse_bundle_manifest(root: Path, bundle_id: str) -> _BundleManifest:
    """Strictly parse one ``bundle.json``; unknown shapes are visible refusals."""
    manifest_path = root / "bundle.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"bundle {bundle_id} has an unreadable bundle.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"bundle {bundle_id} bundle.json must be a JSON object")
    unknown = set(raw) - {"plugins", "disable", "skills", "agents"}
    if unknown:
        raise ValueError(f"bundle {bundle_id} bundle.json has unsupported keys: {sorted(unknown)}")
    raw_plugins = raw.get("plugins", {})
    if not isinstance(raw_plugins, dict):
        raise ValueError(f"bundle {bundle_id} bundle.json field 'plugins' must be an object")
    plugins: dict[str, Mapping[str, object]] = {}
    for plugin_id, spec in raw_plugins.items():
        if not isinstance(spec, dict) or set(spec) - {"config"}:
            raise ValueError(f"bundle {bundle_id} plugin {plugin_id!r} must be an object with only an optional 'config'")
        spec_config = spec.get("config", {})
        if not isinstance(spec_config, dict):
            raise ValueError(f"bundle {bundle_id} plugin {plugin_id!r} config must be an object")
        plugins[plugin_id] = spec_config
    return _BundleManifest(
        plugins=plugins,
        disable=_bundle_string_list(raw.get("disable"), bundle_id=bundle_id, field="disable"),
        skills_dirs=_bundle_string_list(raw.get("skills"), bundle_id=bundle_id, field="skills"),
        agents_dirs=_bundle_string_list(raw.get("agents"), bundle_id=bundle_id, field="agents"),
    )


def _entry_root(
    workspace: Path,
    bundled: Mapping[str, Path],
    plugin_id: str,
    entry: PluginEntry,
) -> Path | None:
    """The directory an entry resolves to, without admission requirements (bundle scan)."""
    if entry.path is not None:
        root = (workspace / entry.path).resolve()
        return root if root.is_dir() else None
    source = bundled.get(plugin_id)
    return source.resolve() if source is not None and source.is_dir() else None


def _append_config_paths(entry: PluginEntry, key: str, paths: Sequence[str]) -> PluginEntry:
    """Return ``entry`` with ``paths`` appended (deduped, order preserved) under a config key."""
    config = dict(entry.config)
    existing = config.get(key)
    # Frozen plugin configs store sequences as tuples; accept both spellings, but a
    # malformed existing value is a visible refusal, never silently dropped.
    if existing is None:
        existing_items: tuple[object, ...] = ()
    elif isinstance(existing, (list, tuple)):
        existing_items = tuple(existing)
    else:
        raise ValueError(f"plugin config key {key!r} must be a list of path strings to append bundle directories")
    if any(not isinstance(item, str) for item in existing_items):
        raise ValueError(f"plugin config key {key!r} must be a list of path strings to append bundle directories")
    merged = list(dict.fromkeys((*existing_items, *paths)))
    config[key] = merged
    return PluginEntry(enabled=entry.enabled, config=config, path=entry.path)


def _expand_bundles(
    entries: dict[str, PluginEntry],
    config: Config,
    *,
    workspace: Path,
    bundled: Mapping[str, Path],
    expand: bool = True,
) -> dict[str, PluginEntry]:
    """Replace bundle entries with the entries their manifests synthesize.

    A bundle is an enabled entry whose directory holds ``bundle.json`` (and no
    ``__init__.py`` — both together is a visible ambiguity). Contributions land
    *under* explicit ``voidcode.toml`` entries: an explicit entry for a plugin
    always wins, except ``skills``/``agents`` directory lists, which append to the
    explicit entry's config. Bundle ids themselves never reach the runtime.
    """
    explicit = set(config.plugins)
    bundles: dict[str, tuple[Path, _BundleManifest]] = {}
    bundle_ids: set[str] = set()
    for plugin_id, entry in sorted(entries.items()):
        if not entry.enabled:
            continue
        root = _entry_root(workspace, bundled, plugin_id, entry)
        if root is None:
            continue
        has_bundle = (root / "bundle.json").is_file()
        has_code = (root / "__init__.py").is_file()
        if has_bundle and has_code:
            raise ValueError(f"plugin {plugin_id} directory has both __init__.py and bundle.json; refusing ambiguous source")
        if has_bundle:
            if plugin_id in bundled:
                raise ValueError(f"bundle {plugin_id} shadows a bundled plugin id; refusing ambiguous bundle (rename the bundle directory)")
            bundle_ids.add(plugin_id)
            if expand:
                bundles[plugin_id] = (root, _parse_bundle_manifest(root, plugin_id))
    if not expand:
        # Restore path: snapshot entries are already expanded, so bundle entries
        # are simply dropped — the live manifest is never re-read (a drifted or
        # corrupted bundle.json cannot leak into, or brick, a recorded revision).
        return {plugin_id: entry for plugin_id, entry in entries.items() if plugin_id not in bundle_ids}
    if not bundles:
        return entries

    result = {plugin_id: entry for plugin_id, entry in entries.items() if plugin_id not in bundles}

    def contribute(plugin_id: str, entry: PluginEntry) -> None:
        if plugin_id in explicit:
            return
        result[plugin_id] = entry

    def append_dirs(plugin_id: str, key: str, paths: Sequence[str]) -> None:
        if not paths:
            return
        current = result.get(plugin_id)
        if current is None:
            if plugin_id in explicit:
                return
            current = PluginEntry(enabled=True)
        if not current.enabled:
            return
        result[plugin_id] = _append_config_paths(current, key, paths)

    known_ids = set(result) | set(bundled) | explicit
    contributed: dict[str, str] = {}
    for bundle_id in sorted(bundles):
        root, manifest = bundles[bundle_id]
        overlap = set(manifest.plugins) & set(manifest.disable)
        if overlap:
            raise ValueError(f"bundle {bundle_id} both enables and disables plugin(s): {sorted(overlap)}")
        for plugin_id in (*manifest.plugins, *manifest.disable):
            if plugin_id not in known_ids:
                raise ValueError(f"bundle {bundle_id} names unknown plugin {plugin_id!r}")
            if plugin_id in contributed and plugin_id not in explicit:
                raise ValueError(f"bundles {contributed[plugin_id]} and {bundle_id} both contribute plugin {plugin_id!r}; refusing conflict")
            contributed[plugin_id] = bundle_id
        for plugin_id, plugin_config in manifest.plugins.items():
            contribute(plugin_id, PluginEntry(enabled=True, config=dict(plugin_config)))
        for plugin_id in manifest.disable:
            contribute(plugin_id, PluginEntry(enabled=False))
        append_dirs("skills", "paths", tuple(str((root / item).resolve()) for item in manifest.skills_dirs))
        append_dirs("subagents", "agent_dirs", tuple(str((root / item).resolve()) for item in manifest.agents_dirs))
    return result


def _plugin_root(
    workspace: Path,
    bundled: Mapping[str, Path],
    plugin_id: str,
    entry: PluginEntry,
) -> Path:
    if entry.path is not None:
        root = (workspace / entry.path).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"plugin {plugin_id} path is not a directory: {root}")
    else:
        source = bundled.get(plugin_id)
        if source is None:
            raise ValueError(f"plugin {plugin_id} requires an explicit path")
        if not source.is_dir():
            raise ValueError(f"bundled plugin {plugin_id} is missing from this installation: {source}")
        root = source.resolve(strict=True)
    if not (root / "__init__.py").is_file():
        raise ValueError(f"plugin {plugin_id} source is not a package with an __init__.py: {root}")
    return root


class _PluginInputs(NamedTuple):
    """One admission's resolved plugin layer: runtime inputs plus the private record."""

    providers: Mapping[str, object]
    plugins: tuple[PluginSource, ...]
    snapshot_plugins: dict[str, object]
    #: Per-plugin source records for the public revision payload: sha256 of the source
    #: tree plus display metadata. Credential-free by construction.
    plugin_sources: dict[str, dict[str, object]]


def _factory_config(plugin_config: Mapping[str, object], providers: Mapping[str, object]) -> dict[str, object]:
    """Factory input for one plugin: its own config plus the resolved providers map.

    Single injection point for the reserved ``config["providers"]`` contract; the
    private snapshot keeps the raw per-plugin config without it.
    """
    merged = dict(plugin_config)
    if providers:
        merged["providers"] = providers
    return merged


def _plugin_inputs(
    config: Config,
    *,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    use_environment: bool,
    expand_bundles: bool = True,
) -> _PluginInputs:
    """Resolve entries, providers, runtime plugin inputs, and the private plugin record.

    ``expand_bundles=False`` is the restore path: snapshot entries are already the
    expanded result, so bundle manifests are dropped unread (see ``_expand_bundles``).
    """
    workspace = Path(workspace).resolve(strict=True)
    discovered = {**discover_plugin_entries(workspace), **discover_bundle_entries(workspace)}
    entries = _expand_bundles(
        merged_entries(config, bundled_sources, discovered),
        config,
        workspace=workspace,
        bundled=bundled_sources,
        expand=expand_bundles,
    )
    provider_entry = entries.get("providers")
    # Stored logins are live credentials like environment keys: a recorded
    # admission (use_environment=False) never reads them, and the resolved
    # value is captured into that revision's private snapshot. An expired
    # OAuth credential is refreshed under the store lock before resolution;
    # a failed refresh fails admission visibly instead of dispatching on a
    # dead token.
    stored_credentials = None
    if use_environment:
        from .capabilities.providers.native.oauth_flows import refresh_stored_credentials

        store = AuthStore(auth_path())
        stored_credentials = refresh_stored_credentials(store, store.read_all())
    providers = resolve_providers(
        config,
        use_environment=use_environment,
        discover=provider_entry is not None and provider_entry.enabled and provider_entry.path is None,
        stored_credentials=stored_credentials,
    )
    model_roles = config.model.roles.as_mapping()
    plugins: list[PluginSource] = []
    snapshot_plugins: dict[str, object] = {}
    plugin_sources: dict[str, dict[str, object]] = {}
    for plugin_id, entry in sorted(entries.items()):
        snapshot_plugins[plugin_id] = {
            "enabled": entry.enabled,
            "path": entry.path,
            "config": dict(entry.config),
        }
        if not entry.enabled:
            continue
        root = _plugin_root(workspace, bundled_sources, plugin_id, entry)
        plugin_sources[plugin_id] = {"sha256": _source_digest(root), **_plugin_metadata(root, plugin_id)}
        if "providers" in entry.config:
            raise ValueError(f"plugin {plugin_id} must configure provider credentials in the root providers section")
        if "model_roles" in entry.config:
            raise ValueError(f"plugin {plugin_id} must configure model roles in [model.roles]")
        plugin_cfg = _factory_config(entry.config, providers)
        if plugin_id == "providers" and model_roles:
            plugin_cfg["model_roles"] = dict(model_roles)
        plugins.append(PluginSource(root=root, plugin_id=plugin_id, config=plugin_cfg))
    return _PluginInputs(
        providers=providers,
        plugins=tuple(plugins),
        snapshot_plugins=snapshot_plugins,
        plugin_sources=plugin_sources,
    )


def _execution_config(config: Config) -> ExecutionConfig:
    """Runtime view of model/policy: typed and range-checked for the core."""
    return ExecutionConfig(
        model=config.model.model,
        reasoning_effort=config.model.reasoning_effort,
        policy=ExecutionPolicy(
            approval_mode=config.policy.approval_mode,
            read_only=config.policy.read_only,
        ),
        max_root_children=config.policy.max_root_children,
    )


def _build_admission(
    config: Config,
    inputs: _PluginInputs,
    *,
    revision_id: str,
    payload: Mapping[str, object],
    snapshot: Mapping[str, object],
) -> Admission:
    """Build the neutral admission and bind its one provider-validation path."""
    return Admission(
        revision_id=revision_id,
        plugins=inputs.plugins,
        revision_payload=payload,
        private_snapshot=snapshot,
        config=_execution_config(config),
        validate=lambda registered: validate_providers(config, registered, providers=inputs.providers),
    )


def admit_live(
    config: Config,
    *,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    revision_id: str | None = None,
    use_environment: bool = True,
) -> Admission:
    """Resolve every enabled configured plugin to a runtime input and build Admission."""
    inputs = _plugin_inputs(config, workspace=workspace, bundled_sources=bundled_sources, use_environment=use_environment)
    # The model/policy sections are built once and shared: the private snapshot owns the
    # credential-bearing record, the public payload carries the same values credential-free,
    # and Admission deep-copies each side into its own read-only snapshot.
    model: dict[str, object] = {"model": config.model.model, "reasoning_effort": config.model.reasoning_effort}
    roles_payload = config.model.roles.as_mapping()
    if roles_payload:
        model["roles"] = dict(roles_payload)
    policy = {
        "approval_mode": config.policy.approval_mode,
        "read_only": config.policy.read_only,
        "max_root_children": config.policy.max_root_children,
    }
    snapshot: dict[str, object] = {
        "providers": inputs.providers,
        "model": model,
        "policy": policy,
        "plugins": inputs.snapshot_plugins,
    }
    snapshot["sandbox"] = (
        {
            "mode": config.sandbox.mode,
            "network": config.sandbox.effective_network,
            "writable_roots": list(config.sandbox.writable_roots),
        }
        if config.sandbox is not None
        else None
    )
    payload: dict[str, object] = {
        "python": sys.implementation.cache_tag,
        "dependencies": {name: version(name) for name in ("openai", "pydantic", "jsonschema")},
        "model": model,
        "policy": policy,
        "plugins": sorted(plugin.plugin_id for plugin in inputs.plugins),
        "plugin_sources": inputs.plugin_sources,
        "private_config_sha256": hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest(),
    }
    return _build_admission(
        config,
        inputs,
        revision_id=uuid4().hex if revision_id is None else revision_id,
        payload=payload,
        snapshot=snapshot,
    )


def config_from_snapshot(snapshot: Mapping[str, object]) -> Config:
    """Rebuild the effective configuration a stored revision was admitted with.

    ``snapshot`` is the private, digest-verified record written at admission time, so
    credentials are read from it and never from the live file or the environment. Every
    section must be present explicitly: ``Config`` gives a live file defaults, but a
    recorded revision without a section is malformed. Section shapes are then validated
    once by ``parse_config``; the snapshot loader already froze the payload to JSON.
    """
    missing = [name for name in ("providers", "model", "policy", "plugins", "sandbox") if name not in snapshot]
    if missing:
        raise ValueError("private configuration snapshot is missing " + ", ".join(missing))
    raw = json_wire_object(snapshot)
    sections = {name: raw[name] for name in ("model", "policy", "providers", "plugins", "sandbox")}
    return parse_config({"schema_version": 1, **sections})


def restore_admission(
    payload: Mapping[str, object],
    snapshot: Mapping[str, object],
    *,
    revision_id: str,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    config: Config,
) -> Admission:
    """Rebuild a generation from durable records, importing the CURRENT plugin source.

    ``config`` is the recorded configuration, parsed once by the caller from the same
    snapshot whose digest is verified here. The recorded payload/snapshot are reused
    verbatim; only the plugin inputs and runtime config are freshly resolved.
    """
    payload = json_wire_object(payload)
    snapshot = json_wire_object(snapshot)
    digest = hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()
    if payload.get("private_config_sha256") != digest:
        raise ValueError("private configuration snapshot does not match the revision it belongs to")
    inputs = _plugin_inputs(config, workspace=workspace, bundled_sources=bundled_sources, use_environment=False, expand_bundles=False)
    recorded = payload.get("plugins")
    if not isinstance(recorded, list) or not all(isinstance(plugin_id, str) for plugin_id in recorded):
        raise ValueError("revision payload has no plugin composition")
    if set(recorded) != {plugin.plugin_id for plugin in inputs.plugins}:
        raise ValueError("recorded plugin composition does not match the recorded configuration")
    # Source digests in plugin_sources are an identity record, not a gate: a restart
    # deliberately imports the CURRENT plugin source under the recorded configuration
    # (docs/contracts/hot-activation.md), so drifted sources load and the recorded
    # digest stays visible in the catalog until the next reload/adoption re-records it.
    return _build_admission(config, inputs, revision_id=revision_id, payload=payload, snapshot=snapshot)


def _deactivation_unavailable(
    owner: str, payload: Mapping[str, object], scope: StateScope, scope_key: str, tip_sequence: int | None
) -> Mapping[str, object]:
    del payload, scope, scope_key, tip_sequence
    raise ValueError(f"plugin {owner} needs deactivation but this installation no longer ships it; disable it before upgrading")


def validate_providers(config: Config, registered: Sequence[str], *, providers: Mapping[str, object]) -> None:
    names = set(registered)
    model = config.model.model
    if model is not None:
        provider_name, separator, model_name = model.partition("/")
        if not separator or not model_name or provider_name not in providers:
            raise ValueError("model must name a configured provider/model")
        if provider_name not in names:
            raise ValueError(f"model provider {provider_name!r} is not registered by any admitted plugin")
    for role, target in config.model.roles.as_mapping().items():
        provider_name, separator, model_name = target.partition("/")
        if not separator or not model_name or provider_name not in providers:
            raise ValueError(f"model.roles.{role} must name a configured provider/model")
        if provider_name not in names:
            raise ValueError(f"model.roles.{role} provider {provider_name!r} is not registered by any admitted plugin")
    if not config.providers:
        return
    missing = sorted(set(config.providers) - names)
    if missing:
        raise ValueError(f"provider {missing[0]!r} is not registered by any admitted plugin")


def _sandbox_env_baseline() -> dict[str, str]:
    """Minimal deliberate env baseline for confined children: login/shell basics only."""
    baseline: dict[str, str] = {}
    for key in ENV_BASELINE_KEYS:
        value = os.environ.get(key)
        if value:
            baseline[key] = value
    return baseline


def locate_sandbox_helper() -> Path | None:
    """Resolve the native helper binary for this installation, or None when not shipped."""
    override = os.environ.get("VOIDCODE_SANDBOX_HELPER")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    package_root = Path(__file__).resolve().parent
    suffix = "voidcode-sandbox-helper.exe" if os.name == "nt" else "voidcode-sandbox-helper"
    for candidate in (package_root / "bin" / suffix, package_root / "native" / suffix):
        if candidate.is_file():
            return candidate
    return None


def sandbox_backend_for(
    *,
    config: Config | None,
    workspace: Path,
    state_dir: Path,
    admission: Admission,
) -> SandboxBackend | None:
    """Assemble the transparent exec backend, or None when no sandbox section is configured.

    Product maps config to neutral core policy; core never sees voidcode.toml. A configured
    sandbox with a missing backend refuses loudly, naming the missing piece. No silent
    degrade. Absent section means unconfined, today's behavior exactly.
    """
    if config is None or config.sandbox is None:
        return None
    helper = locate_sandbox_helper()
    if helper is None:
        raise ValueError(
            "sandbox is configured but the native helper is missing from this installation "
            "(expected voidcode/bin/voidcode-sandbox-helper). Remove the sandbox section to run unconfined."
        )
    check_helper(helper)
    workspace = workspace.resolve(strict=True)
    protected = [str(workspace / CONFIG_FILE_NAME)]
    for source in admission.plugins:
        try:
            protected.append(str(source.root.resolve(strict=True)))
        except OSError:
            protected.append(str(source.root))
    protected.append(str(helper))
    protected.append(str(state_dir / PRIVATE_DIR_NAME))
    protected.append(str(state_dir / DATABASE_FILENAME))
    protected.append(str(state_dir / STATE_LOCK_FILENAME))
    protected.append(str(state_dir / "process-spool"))
    return SandboxBackend(
        policy=SandboxPolicy(
            mode=config.sandbox.mode,
            network=config.sandbox.effective_network,
            writable_roots=tuple(config.sandbox.writable_roots),
        ),
        helper_path=str(helper),
        protected_paths=tuple(dict.fromkeys(protected)),
        env_baseline=tuple(sorted(_sandbox_env_baseline().items())),
    )


def open_core(
    workspace: Path,
    *,
    state_dir: Path | None = None,
) -> Core:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    state_dir = state_directory(workspace) if state_dir is None else state_dir.resolve()
    if state_dir.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    with state_directory_lease(state_dir):
        return _open_core(workspace, state_dir)


def _open_core(workspace: Path, state_dir: Path) -> Core:
    database = state_dir / DATABASE_FILENAME

    current_revision, current_payload, recorded_schema = inspect_existing_workspace(database, str(workspace))
    fresh_first_adoption = current_revision is None and current_payload is None and recorded_schema is None and not database.exists()

    def admit_callback(
        *,
        config: Config | None = None,
        snapshot: Mapping[str, object] | None = None,
        revision_id: str | None = None,
    ) -> Admission:
        if snapshot is not None:
            cfg = config_from_snapshot(snapshot)
        elif config is not None:
            cfg = config
        else:
            cfg = load_config(workspace)
        return admit_live(
            cfg,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            revision_id=revision_id,
            use_environment=snapshot is None,
        )

    if current_revision is None:
        config = load_config(workspace, allow_missing=fresh_first_adoption)
        admission = admit_callback(config=config)
        write_private_snapshot(state_dir, admission.revision_id, admission.private_snapshot)
    else:
        if current_payload is None or recorded_schema is None:
            raise ValueError(f"workspace revision {current_revision} disappeared from the database")
        snapshot = load_private_snapshot(state_dir, current_revision)
        config = config_from_snapshot(snapshot)
        admission = restore_admission(
            current_payload,
            snapshot,
            revision_id=current_revision,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            config=config,
        )
    # One core-lifetime host keeps detached jobs and their stable spool across reloads; a
    # candidate/standalone runtime must create its own local host instead of sharing this one.
    process_host = ProcessHost(spool_dir=state_dir / "process-spool")
    # The recorded configuration — not the live file — decides the backend: a restart
    # rebuilds the generation it recorded, and only an explicit reload changes it.
    return Core(
        workspace=workspace,
        state_dir=state_dir,
        config=admission.config,
        plugins=admission.plugins,
        revision_id=admission.revision_id,
        revision_payload=admission.revision_payload,
        admission=admission,
        admits=admit_callback,
        sandbox_backend=sandbox_backend_for(config=config, workspace=workspace, state_dir=state_dir, admission=admission),
        process_host=process_host,
        config_filename=CONFIG_FILE_NAME,
    )


@contextmanager
def open_session_client(
    *,
    workspace: Path | None = None,
    state_dir: Path | None = None,
    server_url: str | None = None,
    token: str | None = None,
) -> Generator[SessionClient]:
    """Open one typed session client: local owned core or remote WebSocket RPC.

    Exactly one of ``workspace`` (local arm, owns its ``Core``) or
    ``server_url`` (remote arm) is required. Closing the context closes the
    client, and the local arm's core with it.
    """
    from .tui.client import CoreRpcClient
    from .tui.local_client import CoreLocalClient

    if (workspace is None) == (server_url is None):
        raise ValueError("open_session_client needs exactly one of workspace or server_url")
    if workspace is not None:
        core = open_core(workspace, state_dir=state_dir)
        try:
            yield CoreLocalClient(core, workspace=core.workspace)
        finally:
            core.close()
    else:
        assert server_url is not None
        client = CoreRpcClient(server_url, token=token)
        try:
            yield client
        finally:
            client.close()


def adopt_generation(*, workspace: Path, state_dir: Path, session_id: str | None) -> dict[str, object]:
    """Adopt this build as the workspace's new generation and return the transition report."""
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    state_dir = state_dir.resolve()
    if state_dir.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    database = state_dir / DATABASE_FILENAME
    with state_directory_lease(state_dir), _workspace_lease(workspace):
        store = SqliteStore(database)
        try:
            expected_revision = store.workspace_current(str(workspace))
            if expected_revision is None:
                raise ValueError("adoption needs an adopted workspace; run a normal command for first adoption instead")
            session = store.session(session_id) if session_id is not None else None
            if session is not None:
                if session.workspace != str(workspace):
                    raise ValueError("session belongs to another workspace")
                session.require_unarchived()
            snapshot = load_private_snapshot(state_dir, expected_revision)
            config = config_from_snapshot(snapshot)
            plugins_sources = bundled_sources()
            admission = admit_live(config, workspace=workspace, bundled_sources=plugins_sources, revision_id=uuid4().hex, use_environment=False)

            candidate_runtime: PluginRuntime | None = None
            try:
                candidate_runtime = PluginRuntime(
                    admission.plugins,
                    workspace=workspace,
                    revision_id="adopt-target",
                    store=None,
                )
                validate = admission.validate
                if validate is None:
                    raise RuntimeError("admitted generation has no provider validator")
                validate(candidate_runtime.providers)
                fact_observers = dict(candidate_runtime.observer_owners)
                session_ids = [record.session_id for record in store.sessions(workspace=str(workspace), limit=None)]
                states = candidate_runtime.state_metadata()
                plan = plan_state_copies(
                    store=store,
                    workspace=str(workspace),
                    session_ids=session_ids,
                    old_states=states,
                    candidate_states=states,
                    deactivate=_deactivation_unavailable,
                )
            finally:
                if candidate_runtime is not None:
                    candidate_runtime.close()

            write_private_snapshot(state_dir, admission.revision_id, admission.private_snapshot)

            checkpoint = store.checkpoint(session_id) if session_id is not None else None
            checkpoint_payload = None
            checkpoint_kind: CheckpointKind | None = None
            if checkpoint is not None and isinstance(checkpoint.payload, Mapping):
                checkpoint_payload = json_wire_object(checkpoint.payload)
                checkpoint_kind = checkpoint.kind
            run_identity = uuid4().hex if session is None else (session.run_id or uuid4().hex)
            events: tuple[EventDraft, ...] = ()
            status: SessionStatus | None = None
            if session is not None:
                drafts: list[EventDraft] = []
                if session.status is SessionStatus.RUNNING:
                    if checkpoint_payload is not None:
                        checkpoint_kind = CheckpointKind.INTERRUPTED
                    raw_turn = None if checkpoint_payload is None else checkpoint_payload.get("logical_turn")
                    logical_turn = raw_turn if isinstance(raw_turn, str) else ""
                    drafts.append(
                        EventDraft(
                            EventType.RUN_INTERRUPTED,
                            "core",
                            "core",
                            {
                                "reason": "the process that owned this run is gone; adoption recovered the session at its last committed boundary",
                                "stop_cause": "shutdown",
                                "logical_turn": logical_turn,
                                "eligible_owners": list(fact_observers.get("run_finished", ())),
                            },
                        )
                    )
                    status = SessionStatus.INTERRUPTED
                else:
                    status = session.status
                    drafts.append(
                        EventDraft(
                            EventType.ACTIVATION_COMMITTED,
                            "core",
                            "core",
                            {
                                "request_id": None,
                                "source": "adoption",
                                "from_revision_id": expected_revision,
                                "to_revision_id": admission.revision_id,
                                "deactivated_owners": list(plan.deactivated_owners),
                            },
                        )
                    )
                events = tuple(drafts)
            store.adopt_revision(
                workspace=str(workspace),
                session_id=session_id,
                expected_sequence=None if session is None else session.last_event_sequence,
                expected_run_id=None if session is None else session.run_id,
                expected_revision_id=expected_revision,
                target_revision_id=admission.revision_id,
                target_payload=admission.revision_payload,
                run_id=run_identity,
                status=status,
                events=events,
                checkpoint_kind=checkpoint_kind,
                checkpoint_payload=checkpoint_payload,
                state_updates=plan.updates,
                cancelled_owners=plan.deactivated_owners,
                cleared_budget_owners=plan.deactivated_owners,
                require_quiescent=True,
                recover_orphaned_runs=True,
                fact_observers=fact_observers,
            )
            return {
                "from_revision_id": expected_revision,
                "to_revision_id": admission.revision_id,
                "deactivated_owners": list(plan.deactivated_owners),
            }
        finally:
            store.close()
