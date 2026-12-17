"""Product wiring: admission assembly, generation adoption, and core bootstrap."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import uuid4

from ._paths import state_directory as state_directory
from .auth_store import AuthStore, auth_path
from .config import (
    CONFIG_FILE_NAME,
    PLUGIN_ID_PATTERN,
    Config,
    PluginEntry,
    load_config,
    parse_config,
    resolve_providers,
)
from .core.activation import Admission, ExecutionConfig, ExecutionPolicy, SandboxPolicy
from .core.clock import Clock
from .core.engine import Core
from .core.plugins import PluginRuntime, PluginSource
from .core.processes import ProcessHost
from .core.sandbox import ENV_BASELINE_KEYS, SandboxBackend, check_helper
from .core.state_lock import STATE_LOCK_FILENAME, state_directory_lease
from .core.storage.store import (
    DATABASE_FILENAME,
    Adoption,
    SqliteStore,
    canonical_json,
    inspect_existing_workspace,
)
from .core.workspace_lock import workspace_lease as _workspace_lease
from .private_snapshots import PRIVATE_DIR_NAME, FilePrivateSnapshotStore
from .projections.trace import TraceProjector
from .projections.usage import UsageProjector
from .sdk.json_values import json_wire_object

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


def _plugin_inputs(
    config: Config,
    *,
    workspace: Path,
    bundled_sources: Mapping[str, Path],
    use_environment: bool,
    discover_plugins: bool = True,
) -> _PluginInputs:
    """Resolve entries, providers, runtime plugin inputs, and the private plugin record."""
    workspace = Path(workspace).resolve(strict=True)
    discovered = discover_plugin_entries(workspace) if discover_plugins else None
    entries = merged_entries(config, bundled_sources, discovered)
    provider_entry = entries.get("providers")
    # Stored logins are live credentials like environment keys: a recorded
    # admission (use_environment=False) never reads them, and the resolved
    # value is captured into that revision's private snapshot. An expired
    # OAuth credential is refreshed under the store lock before resolution;
    # a failed refresh fails admission visibly instead of dispatching on a
    # dead token.
    stored_credentials = None
    oauth_refresh_payload: dict[str, object] | None = None
    if use_environment:
        from .capabilities.providers.native.credentials import OAuthCredential
        from .capabilities.providers.native.oauth_flows import FLOWS, refresh_stored_credentials

        auth_file = auth_path()
        store = AuthStore(auth_file)
        stored_credentials = refresh_stored_credentials(store, store.read_all())
        oauth_tracks: dict[str, dict[str, object]] = {}
        for name, credential in stored_credentials.items():
            if not isinstance(credential, OAuthCredential) or name not in FLOWS:
                continue
            cfg_entry = config.providers.get(name)
            if cfg_entry is not None and ("api_key" in cfg_entry.model_fields_set or "auth" in cfg_entry.extra):
                continue
            oauth_tracks[name] = {
                "expires": credential.expires,
                "explicit_base_url": cfg_entry is not None and cfg_entry.base_url is not None,
            }
        if oauth_tracks:
            oauth_refresh_payload = {
                "auth_store_path": str(auth_file),
                "providers": oauth_tracks,
            }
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
    implicit_default_config: bool = False,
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
        "dependencies": _revision_dependencies(),
        "model": model,
        "policy": policy,
        "plugins": sorted(plugin.plugin_id for plugin in inputs.plugins),
        "plugin_metadata": inputs.plugin_metadata,
        "private_config_sha256": hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest(),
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
    digest = hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()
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
    clock: Clock | None = None,
    auto_drain: bool = True,
) -> Core:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    state_dir = state_directory(workspace) if state_dir is None else state_dir.resolve()
    if state_dir.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    with state_directory_lease(state_dir):
        return _open_core(workspace, state_dir, clock=clock, auto_drain=auto_drain)


def _open_core(workspace: Path, state_dir: Path, *, clock: Clock | None = None, auto_drain: bool = True) -> Core:
    database = state_dir / DATABASE_FILENAME

    current_revision, current_payload, recorded_schema = inspect_existing_workspace(database, str(workspace))
    fresh_first_adoption = current_revision is None and current_payload is None and recorded_schema is None and not database.exists()

    snapshots = FilePrivateSnapshotStore(state_dir)
    config_file = workspace / CONFIG_FILE_NAME
    if current_revision is None:
        implicit_default = fresh_first_adoption and not config_file.exists()
        config = load_config(workspace, allow_missing=fresh_first_adoption)
        admission = admit_live(
            config,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            implicit_default_config=implicit_default,
        )
        snapshots.write(admission.revision_id, admission.private_snapshot)
    else:
        if current_payload is None or recorded_schema is None:
            raise ValueError(f"workspace revision {current_revision} disappeared from the database")
        implicit_default = bool(current_payload.get("implicit_default_config"))
        snapshot = snapshots.load(current_revision)
        config = config_from_snapshot(snapshot)
        admission = restore_admission(
            current_payload,
            snapshot,
            revision_id=current_revision,
            workspace=workspace,
            bundled_sources=bundled_sources(),
            config=config,
        )

    def load_revision(target: str | None) -> tuple[Admission, SandboxBackend | None]:
        """Use the approved configuration when one is pinned, reading current plugin source."""
        nonlocal implicit_default
        if target is None:
            cfg = load_config(workspace, allow_missing=implicit_default)
            next_implicit = implicit_default and not config_file.exists()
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
        backend = sandbox_backend_for(config=cfg, workspace=workspace, state_dir=state_dir, admission=candidate)
        if target is None:
            snapshots.write(candidate.revision_id, candidate.private_snapshot)
            implicit_default = next_implicit
        return candidate, backend

    process_host = ProcessHost(spool_dir=state_dir / "process-spool")
    return Core(
        workspace=workspace,
        state_dir=state_dir,
        config=admission.config,
        plugins=admission.plugins,
        revision_id=admission.revision_id,
        revision_payload=admission.revision_payload,
        admission=admission,
        load_revision=load_revision,
        sandbox_backend=sandbox_backend_for(config=config, workspace=workspace, state_dir=state_dir, admission=admission),
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        process_host=process_host,
        clock=clock,
        auto_drain=auto_drain,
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
        store = SqliteStore(database, clock=clock)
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
                validate(candidate_runtime.providers)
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
