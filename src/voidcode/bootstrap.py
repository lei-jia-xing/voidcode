"""Product wiring: admission assembly, generation adoption, and core bootstrap."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NamedTuple
from uuid import uuid4

from ._paths import state_directory as state_directory
from .auth_store import AuthStore, auth_path
from .capabilities.providers.native.credentials import Credential, OAuthCredential
from .config import (
    CONFIG_FILE_NAME,
    PLUGIN_ID_PATTERN,
    Config,
    PluginEntry,
    load_config,
    parse_config,
    resolve_providers,
)
from .core.activation import Admission, ExecutionConfig, ExecutionPolicy
from .core.clock import Clock
from .core.engine import Core
from .core.plugins import PluginRuntime, PluginSource
from .core.processes import ProcessHost, Sandbox
from .core.state_lock import STATE_LOCK_FILENAME, state_directory_lease
from .core.storage.store import (
    DATABASE_FILENAME,
    Adoption,
    SessionWorkspaceMismatch,
    SqliteStore,
    inspect_existing_workspace,
)
from .core.workspace_lock import workspace_lease as _workspace_lease
from .private_snapshots import PRIVATE_DIR_NAME, FilePrivateSnapshotStore
from .projections.trace import TraceProjector
from .projections.usage import UsageProjector
from .sdk._session_row import validated_session_id
from .sdk.json_values import canonical_json, json_wire_object
from .sdk.provider import ProviderConfigurationMode

if TYPE_CHECKING:
    from .sdk._client_protocol import SessionClient


BUNDLED_PLUGIN_IDS = (
    "ast_grep",
    "ask",
    "btw",
    "compaction",
    "subagents",
    "exec",
    "eval",
    "files",
    "find",
    "goal",
    "hooks",
    "loop_guard",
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
)

#: Shipped resource/optional plugins left disabled unless explicitly enabled in voidcode.toml.
OPTIONAL_BUNDLED_PLUGIN_IDS = (
    "archive",
    "browser",
    "forge",
    "repo_map",
    "sqlite",
    "ssh",
)

#: Valid policy approval modes (matches ``config.PolicyConfig.approval_mode``).
type ApprovalMode = Literal["ask", "write", "yolo"]
APPROVAL_MODES: Final[tuple[ApprovalMode, ...]] = ("ask", "write", "yolo")

#: Bundled workspace customization plugins disabled under ``--bare``.
BARE_DISABLED_PLUGIN_IDS: Final[tuple[str, ...]] = ("hooks", "skills", "mcp")

#: One ``Requires-Dist`` entry's distribution name (specifier/extras/marker stripped).
_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _revision_dependencies() -> dict[str, str]:
    """Runtime dependency versions recorded in every revision payload.

    Derived from this installation's own dist-info ``Requires-Dist`` metadata,
    which the installer generated from ``pyproject.toml`` at install time — so
    the declaration stays single-sourced there and no package list lives here.
    Entries gated on an extra (``extra == "dev"``) are not runtime dependencies.
    """
    try:
        requires = distribution("voidcode").requires
    except PackageNotFoundError as exc:
        raise ValueError("voidcode installation metadata not found; cannot admit a revision") from exc
    if not requires:
        raise ValueError("voidcode installation metadata carries no Requires-Dist; cannot admit a revision")
    names: list[str] = []
    seen: set[str] = set()
    for entry in requires:
        head, _sep, marker = entry.partition(";")
        if "extra" in marker:
            continue
        match = _REQUIREMENT_NAME.match(head)
        if match is None:
            raise ValueError(f"malformed Requires-Dist entry in voidcode metadata: {entry!r}")
        normalized = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        if normalized not in seen:
            seen.add(normalized)
            names.append(normalized)
    dependencies: dict[str, str] = {}
    for name in names:
        try:
            dependencies[name] = version(name)
        except PackageNotFoundError as exc:
            raise ValueError(f"runtime dependency {name!r} is not installed in this environment; cannot admit a revision") from exc
    return dependencies


def bundled_sources(package_root: Path | None = None) -> dict[str, Path]:
    """The plugin sources shipped with one installation: id -> source directory."""
    root = Path(__file__).resolve().parent if package_root is None else Path(package_root)
    bundled = root / "plugins"
    return {plugin_id: bundled / plugin_id.replace("-", "_") for plugin_id in (*BUNDLED_PLUGIN_IDS, *OPTIONAL_BUNDLED_PLUGIN_IDS)}


#: Workspace-local plugin discovery root, relative to the workspace.
DISCOVERY_PLUGINS_DIR = Path(".voidcode") / "plugins"


def discover_plugin_entries(workspace: Path) -> dict[str, PluginEntry]:
    """Enabled entries for ``.voidcode/plugins/<id>/`` dirs holding ``__init__.py``.

    Explicit ``voidcode.toml`` entries always override discovery. A candidate
    directory with an invalid plugin id is a visible error, never a silent skip.
    """
    base = Path(workspace) / DISCOVERY_PLUGINS_DIR
    if not base.is_dir():
        return {}
    entries: dict[str, PluginEntry] = {}
    for child in sorted(base.iterdir()):
        if not child.is_dir() or not (child / "__init__.py").is_file():
            continue
        if PLUGIN_ID_PATTERN.fullmatch(child.name) is None:
            raise ValueError(f"discovered plugin directory {child} is not a valid plugin id (expected {PLUGIN_ID_PATTERN.pattern})")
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


def _plugin_root(
    workspace: Path,
    bundled: Mapping[str, Path],
    plugin_id: str,
    entry: PluginEntry,
) -> Path:
    if entry.path is not None:
        try:
            root = (workspace / entry.path).resolve(strict=True)
        except FileNotFoundError as exc:
            raise ValueError(f"plugin {plugin_id} path does not exist: {entry.path!r} (under {workspace})") from exc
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
    #: Display-only plugin.json metadata per plugin id (only plugins that declare
    #: one), recorded into the public revision payload. Credential-free.
    plugin_metadata: dict[str, dict[str, str]]


def _factory_config(plugin_config: Mapping[str, object], providers: Mapping[str, object]) -> dict[str, object]:
    """Factory input for one plugin: its own config plus the resolved providers map.

    Single injection point for the reserved ``config["providers"]`` contract; the
    private snapshot keeps the raw per-plugin config without it.
    """
    merged = dict(plugin_config)
    if providers:
        merged["providers"] = providers
    return merged


def _live_credentials(config: Config) -> tuple[dict[str, Credential], dict[str, object] | None]:
    """Refresh stored tokens before admission and track the ones the session will use."""
    auth_file = auth_path()
    store = AuthStore(auth_file)
    stored = store.read_all()
    if not any(isinstance(credential, OAuthCredential) for credential in stored.values()):
        return stored, None

    from .capabilities.providers.native.oauth_flows import FLOWS, refresh_stored_credentials

    stored = refresh_stored_credentials(store, stored)
    tracks: dict[str, dict[str, object]] = {}
    for name, credential in stored.items():
        if not isinstance(credential, OAuthCredential) or name not in FLOWS:
            continue
        entry = config.providers.get(name)
        if entry is not None and ("api_key" in entry.model_fields_set or "auth" in entry.extra):
            continue
        tracks[name] = {
            "expires": credential.expires,
            "explicit_base_url": entry is not None and entry.base_url is not None,
        }
    return stored, {"auth_store_path": str(auth_file), "providers": tracks} if tracks else None


def _plugin_inputs(
    config: Config,
    *,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    use_environment: bool,
    discover_plugins: bool = True,
    stored_credentials: Mapping[str, Credential] | None = None,
    oauth_refresh_payload: Mapping[str, object] | None = None,
) -> _PluginInputs:
    """Resolve entries, providers, runtime plugin inputs, and the private plugin record."""
    workspace = Path(workspace).resolve(strict=True)
    discovered = discover_plugin_entries(workspace) if discover_plugins else None
    entries = merged_entries(config, bundled_sources, discovered)
    provider_entry = entries.get("providers")
    # Recorded admissions use the private snapshot and never read live credentials.
    providers = resolve_providers(
        config,
        use_environment=use_environment,
        discover=provider_entry is not None and provider_entry.enabled and provider_entry.path is None,
        stored_credentials=stored_credentials,
    )
    model_roles = config.model.roles.as_mapping()
    plugins: list[PluginSource] = []
    snapshot_plugins: dict[str, object] = {}
    plugin_metadata: dict[str, dict[str, str]] = {}
    for plugin_id, entry in sorted(entries.items()):
        snapshot_plugins[plugin_id] = {
            "enabled": entry.enabled,
            "path": entry.path,
            "config": dict(entry.config),
        }
        if not entry.enabled:
            continue
        root = _plugin_root(workspace, bundled_sources, plugin_id, entry)
        metadata = _plugin_metadata(root, plugin_id)
        if metadata:
            plugin_metadata[plugin_id] = metadata
        if "providers" in entry.config:
            raise ValueError(f"plugin {plugin_id} must configure provider credentials in the root providers section")
        if "model_roles" in entry.config:
            raise ValueError(f"plugin {plugin_id} must configure model roles in [model.roles]")
        if "oauth_refresh" in entry.config:
            raise ValueError(f"plugin {plugin_id} must not declare reserved oauth_refresh configuration")
        plugin_cfg = _factory_config(entry.config, providers)
        if plugin_id == "providers" and model_roles:
            plugin_cfg["model_roles"] = dict(model_roles)
        if plugin_id == "providers" and oauth_refresh_payload is not None:
            plugin_cfg["oauth_refresh"] = oauth_refresh_payload
        plugins.append(PluginSource(root=root, plugin_id=plugin_id, config=plugin_cfg))
    return _PluginInputs(
        providers=providers,
        plugins=tuple(plugins),
        snapshot_plugins=snapshot_plugins,
        plugin_metadata=plugin_metadata,
    )


def _execution_config(config: Config) -> ExecutionConfig:
    """Runtime view of model/policy: typed and range-checked for the core."""
    sandbox_read_only = config.sandbox is not None and config.sandbox.mode == "read-only"
    return ExecutionConfig(
        model=config.model.model,
        reasoning_effort=config.model.reasoning_effort,
        policy=ExecutionPolicy(
            approval_mode=config.policy.approval_mode,
            read_only=config.policy.read_only or sandbox_read_only,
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


def _private_snapshot(config: Config, inputs: _PluginInputs) -> dict[str, object]:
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
    return snapshot


def _snapshot_digest(snapshot: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()


def preview_config_digest(config: Config, workspace: Path, *, approval_mode: ApprovalMode | None = None, bare: bool = False) -> str:
    """Compute the reload candidate fingerprint without refreshing credentials or activating plugins."""
    effective = _apply_run_overrides(config, approval_mode=approval_mode, bare=bare)
    inputs = _plugin_inputs(
        effective,
        workspace=workspace,
        bundled_sources=bundled_sources(),
        use_environment=True,
        discover_plugins=not bare,
        stored_credentials=AuthStore(auth_path()).read_snapshot(),
    )
    return _snapshot_digest(_private_snapshot(effective, inputs))


def admit_live(
    config: Config,
    *,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    revision_id: str | None = None,
    use_environment: bool = True,
    implicit_default_config: bool = False,
    discover_plugins: bool = True,
) -> Admission:
    """Resolve every enabled configured plugin to a runtime input and build Admission."""
    stored, refresh = _live_credentials(config) if use_environment else (None, None)
    inputs = _plugin_inputs(
        config,
        workspace=workspace,
        bundled_sources=bundled_sources,
        use_environment=use_environment,
        discover_plugins=discover_plugins,
        stored_credentials=stored,
        oauth_refresh_payload=refresh,
    )
    snapshot = _private_snapshot(config, inputs)
    payload: dict[str, object] = {
        "python": sys.implementation.cache_tag,
        "dependencies": _revision_dependencies(),
        "model": snapshot["model"],
        "policy": snapshot["policy"],
        "plugins": sorted(plugin.plugin_id for plugin in inputs.plugins),
        "plugin_metadata": inputs.plugin_metadata,
        "private_config_sha256": _snapshot_digest(snapshot),
    }
    if implicit_default_config:
        payload["implicit_default_config"] = True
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


def _recorded_plugins(payload: Mapping[str, object], snapshot: Mapping[str, object]) -> frozenset[str]:
    digest = _snapshot_digest(snapshot)
    if payload.get("private_config_sha256") != digest:
        raise ValueError("private configuration snapshot does not match the revision it belongs to")
    plugins = payload.get("plugins")
    if not isinstance(plugins, (list, tuple)) or not all(isinstance(name, str) for name in plugins):
        raise ValueError("revision payload has no plugin composition")
    return frozenset(plugins)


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
    recorded = _recorded_plugins(payload, snapshot)
    # Recovery restores the recorded plugin composition verbatim without
    # scanning .voidcode/plugins/ for newly written, not-yet-reloaded plugins.
    inputs = _plugin_inputs(
        config,
        workspace=workspace,
        bundled_sources=bundled_sources,
        use_environment=False,
        discover_plugins=False,
    )
    if recorded != {plugin.plugin_id for plugin in inputs.plugins}:
        raise ValueError("recorded plugin composition does not match the recorded configuration")
    return _build_admission(config, inputs, revision_id=revision_id, payload=payload, snapshot=snapshot)


def _missing_provider_error(label: str, target: str) -> str:
    provider_name, separator, model_name = target.partition("/")
    if not separator or not model_name:
        return f"{label} ({target!r}) must name a configured provider/model"
    from .capabilities.providers.registry import PROVIDER_TABLE_BY_ID

    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is None:
        return f"{label} provider {provider_name!r} requires [providers.{provider_name}] configuration for {target!r}"
    hints: list[str] = []
    if row is not None and row.env_vars:
        hints.append(f"export {row.env_vars[0]}=...")
    hints.append(f"voidcode auth login {provider_name}")
    hints.append(f"configure [providers.{provider_name}] in {CONFIG_FILE_NAME}")
    remediation = "; or ".join(hints)
    return f"{label} provider {provider_name!r} has no configured credential for {target!r} ({remediation})"


def _validate_configured_models(
    config: Config,
    *,
    providers: Mapping[str, object],
    registered: Mapping[str, ProviderConfigurationMode],
    require_registered: bool = True,
) -> None:
    targets = [] if config.model.model is None else [("model", config.model.model)]
    targets.extend((f"model.roles.{role}", target) for role, target in config.model.roles.as_mapping().items())
    for label, target in targets:
        provider_name, separator, model_name = target.partition("/")
        if not separator or not provider_name or not model_name:
            raise ValueError(_missing_provider_error(label, target))
        mode = registered.get(provider_name)
        if mode is None and require_registered:
            raise ValueError(f"{label} provider {provider_name!r} is not registered by any admitted plugin")
        if mode == "workspace" and provider_name not in providers:
            raise ValueError(_missing_provider_error(label, target))


def validate_providers(config: Config, registered: Mapping[str, ProviderConfigurationMode], *, providers: Mapping[str, object]) -> None:
    _validate_configured_models(config, providers=providers, registered=registered)
    if not config.providers:
        return
    missing = sorted(set(config.providers) - registered.keys())
    if missing:
        raise ValueError(f"provider {missing[0]!r} is not registered by any admitted plugin")


def _sandbox_for(config: Config, workspace: Path, state_dir: Path, admission: Admission) -> Sandbox | None:
    if config.sandbox is None:
        return None
    from .extensions.sandbox import NativeSandbox

    protected = (
        workspace / CONFIG_FILE_NAME,
        *(source.root.resolve() for source in admission.plugins),
        state_dir / PRIVATE_DIR_NAME,
        state_dir / DATABASE_FILENAME,
        state_dir / STATE_LOCK_FILENAME,
        state_dir / "process-spool",
    )
    return NativeSandbox.configure(config.sandbox, protected)


def _apply_run_overrides(config: Config, *, approval_mode: ApprovalMode | None, bare: bool) -> Config:
    """Apply invocation-scoped policy/plugin overrides without modifying ``voidcode.toml``."""
    updated = config
    if approval_mode is not None:
        if approval_mode not in APPROVAL_MODES:
            raise ValueError(f"unsupported approval_mode: {approval_mode!r} (expected one of {', '.join(APPROVAL_MODES)})")
        updated = updated.model_copy(update={"policy": updated.policy.model_copy(update={"approval_mode": approval_mode})})
    if bare:
        plugins = dict(updated.plugins)
        for plugin_id in BARE_DISABLED_PLUGIN_IDS:
            existing = plugins.get(plugin_id)
            plugins[plugin_id] = existing.model_copy(update={"enabled": False}) if existing is not None else PluginEntry(enabled=False)
        updated = updated.model_copy(update={"plugins": plugins})
    return updated


def open_core(
    workspace: Path,
    *,
    state_dir: Path | None = None,
    clock: Clock | None = None,
    auto_drain: bool = True,
    approval_mode: ApprovalMode | None = None,
    bare: bool = False,
    initial_session_id: str | None = None,
) -> Core:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    state_dir = state_directory(workspace) if state_dir is None else state_dir.resolve()
    if state_dir.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    if initial_session_id is not None:
        initial_session_id = validated_session_id(initial_session_id)
    with state_directory_lease(state_dir):
        return _open_core(
            workspace, state_dir, clock=clock, auto_drain=auto_drain, approval_mode=approval_mode, bare=bare, initial_session_id=initial_session_id
        )


def _open_core(
    workspace: Path,
    state_dir: Path,
    *,
    clock: Clock | None = None,
    auto_drain: bool = True,
    approval_mode: ApprovalMode | None = None,
    bare: bool = False,
    initial_session_id: str | None = None,
) -> Core:
    database = state_dir / DATABASE_FILENAME

    current_revision, current_payload, recorded_schema = inspect_existing_workspace(database, str(workspace), initial_session_id=initial_session_id)
    fresh_first_adoption = current_revision is None and current_payload is None and recorded_schema is None and not database.exists()

    snapshots = FilePrivateSnapshotStore(state_dir)
    config_file = workspace / CONFIG_FILE_NAME
    if current_revision is None:
        implicit_default = fresh_first_adoption and not config_file.exists()
        config = load_config(workspace, allow_missing=fresh_first_adoption)
        config = _apply_run_overrides(config, approval_mode=approval_mode, bare=bare)
        admission = admit_live(
            config,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            implicit_default_config=implicit_default,
            discover_plugins=not bare,
        )
    else:
        if current_payload is None or recorded_schema is None:
            raise ValueError(f"workspace revision {current_revision} disappeared from the database")
        snapshot = snapshots.load(current_revision)
        config = config_from_snapshot(snapshot)
        if approval_mode is not None:
            if approval_mode not in APPROVAL_MODES:
                raise ValueError(f"unsupported approval_mode: {approval_mode!r} (expected one of {', '.join(APPROVAL_MODES)})")
            if config.policy.approval_mode != approval_mode:
                raise ValueError(
                    f"--approval-mode {approval_mode!r} differs from the recorded revision's "
                    f"approval_mode ({config.policy.approval_mode!r}); use --ephemeral or a fresh --state-dir, "
                    "or update voidcode.toml and run reload"
                )
        if bare:
            recorded = _recorded_plugins(current_payload, snapshot)
            discovered = discover_plugin_entries(workspace)
            conflicts = sorted((recorded & frozenset(BARE_DISABLED_PLUGIN_IDS)) | (recorded & frozenset(discovered)))
            if conflicts:
                raise ValueError(
                    f"--bare requires a fresh state directory (use --ephemeral or a clean --state-dir); "
                    f"existing revision already admits: {', '.join(conflicts)}"
                )
        admission = restore_admission(
            current_payload,
            snapshot,
            revision_id=current_revision,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            config=config,
        )

    sandbox = _sandbox_for(config, workspace, state_dir, admission)
    wrote_snapshot = False
    if current_revision is None:
        raw_providers = admission.private_snapshot.get("providers")
        if isinstance(raw_providers, Mapping):
            # Only the actual bundled providers source has an authoritative
            # native catalog available before executing any plugin factory.
            from .capabilities.providers.registry import PROVIDER_TABLE_BY_ID

            builtin_root = bundled_sources()["providers"].resolve()
            native_enabled = any(source.plugin_id == "providers" and source.root.resolve() == builtin_root for source in admission.plugins)
            native_modes: dict[str, ProviderConfigurationMode] = {name: "workspace" for name in PROVIDER_TABLE_BY_ID} if native_enabled else {}
            _validate_configured_models(config, providers=raw_providers, registered=native_modes, require_registered=False)
        snapshots.write(admission.revision_id, admission.private_snapshot)
        wrote_snapshot = True

    def load_revision(target: str | None, allow_missing: bool) -> tuple[Admission, Sandbox | None]:
        """Use the approved configuration when one is pinned, reading current plugin source."""
        if target is None:
            cfg = load_config(workspace, allow_missing=allow_missing)
            next_implicit = allow_missing and not config_file.exists()
        else:
            cfg = config_from_snapshot(snapshots.load(target))
            next_implicit = False
        candidate = admit_live(
            cfg,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            revision_id=target,
            use_environment=target is None,
            implicit_default_config=next_implicit,
        )
        backend = _sandbox_for(cfg, workspace, state_dir, candidate)
        return candidate, backend

    def persist_revision(candidate: Admission) -> None:
        snapshots.write(candidate.revision_id, candidate.private_snapshot)

    process_host = ProcessHost(spool_dir=state_dir / "process-spool")
    try:
        return Core(
            workspace=workspace,
            state_dir=state_dir,
            config=admission.config,
            plugins=admission.plugins,
            revision_id=admission.revision_id,
            revision_payload=admission.revision_payload,
            admission=admission,
            load_revision=load_revision,
            persist_revision=persist_revision,
            sandbox=sandbox,
            usage_projector_factory=UsageProjector,
            trace_projector_factory=TraceProjector,
            process_host=process_host,
            clock=clock,
            auto_drain=auto_drain,
            initial_session_id=initial_session_id,
        )
    except SessionWorkspaceMismatch:
        # A different workspace may have created the database and claimed this
        # ID while startup built its candidate. Our revision was not adopted;
        # never apply fresh-first-start cleanup to that other workspace's DB.
        raise
    except BaseException:
        if fresh_first_adoption:
            if wrote_snapshot:
                (state_dir / PRIVATE_DIR_NAME / f"{admission.revision_id}.json").unlink(missing_ok=True)
            for suffix in ("", "-wal", "-shm"):
                Path(f"{database}{suffix}").unlink(missing_ok=True)
        raise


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
    if (workspace is None) == (server_url is None):
        raise ValueError("open_session_client needs exactly one of workspace or server_url")
    if workspace is not None:
        from .tui.local_client import CoreLocalClient

        core = open_core(workspace, state_dir=state_dir)
        try:
            yield CoreLocalClient(core, workspace=core.workspace)
        finally:
            core.close()
    else:
        from .tui.client import CoreRpcClient

        assert server_url is not None
        client = CoreRpcClient(server_url, token=token)
        try:
            yield client
        finally:
            client.close()


def adopt_generation(*, workspace: Path, state_dir: Path, session_id: str | None, clock: Clock | None = None) -> dict[str, object]:
    """Adopt this build as the workspace's new generation and return the transition report."""
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    state_dir = state_dir.resolve()
    if state_dir.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    database = state_dir / DATABASE_FILENAME
    with state_directory_lease(state_dir), _workspace_lease(workspace):
        store = SqliteStore(database, create=False, clock=clock)
        try:
            expected_revision = store.workspace_current(str(workspace))
            if expected_revision is None:
                raise ValueError("adoption needs an adopted workspace; run a normal command for first adoption instead")
            session = store.session(session_id) if session_id is not None else None
            if session is not None:
                if session.workspace != str(workspace):
                    raise ValueError("session belongs to another workspace")
                session.require_unarchived()
            snapshot = FilePrivateSnapshotStore(state_dir).load(expected_revision)
            previous_payload = store.revision(expected_revision)
            previous = _recorded_plugins(previous_payload, snapshot)
            config = config_from_snapshot(snapshot)
            plugins_sources = bundled_sources()
            admission = admit_live(
                config,
                workspace=workspace,
                bundled_sources=plugins_sources,
                revision_id=uuid4().hex,
                use_environment=False,
                implicit_default_config=bool(previous_payload.get("implicit_default_config")),
            )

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
                validate(candidate_runtime.provider_configuration_modes)
                fact_observers = dict(candidate_runtime.observer_owners)
                removed = previous - admission.plugin_ids
                for row, _ in store.workspace_plugin_states(str(workspace)):
                    if row.owner in removed:
                        raise ValueError(
                            f"plugin {row.owner} owns stored state but is missing from this build. "
                            "Disable it via reload on the previous build before upgrading."
                        )
                    candidate_runtime.validate_stored_state(row)
            finally:
                if candidate_runtime is not None:
                    candidate_runtime.close()

            FilePrivateSnapshotStore(state_dir).write(admission.revision_id, admission.private_snapshot)

            store.commit_revision(
                Adoption(session, fact_observers),
                workspace=str(workspace),
                expected_revision_id=expected_revision,
                target_revision_id=admission.revision_id,
                target_payload=admission.revision_payload,
                deactivated_owners=tuple(sorted(removed)),
            )
            return {
                "from_revision_id": expected_revision,
                "to_revision_id": admission.revision_id,
                "deactivated_owners": sorted(removed),
            }
        finally:
            store.close()
