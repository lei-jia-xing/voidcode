"""Shared Core lifecycle and loopback-provider scaffolding for tests.

Tests that drive a real Core against a scripted model endpoint all repeat the
same four steps: script a loopback server, write the workspace's
``voidcode.toml``, open the Core over a per-test state directory, and close it
afterward. These helpers keep that contract in one place; a test keeps only the
parts that are specific to what it proves.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

from tests.provider_loopback import OpenAILoopbackServer
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.activation import ExecutionConfig
from voidcode.core.clock import Clock
from voidcode.core.engine import Core
from voidcode.core.engine.governance import GovernanceHost
from voidcode.core.plugins import CatalogSnapshot, EffectiveTool, LeaseContext, PluginRuntime
from voidcode.core.services import RuntimeServices
from voidcode.sdk.invocation import ToolContext

_CREATED: list[Core] = []


def bundled_plugin_config(*enabled: str) -> dict[str, object]:
    """Keep only the listed bundled plugins enabled in a test workspace."""
    return {name: {"enabled": name in enabled} for name in BUNDLED_PLUGIN_IDS}


@contextmanager
def loopback_server(replies: list[dict[str, object]] | None = None) -> Generator[OpenAILoopbackServer]:
    """Serve ``replies`` on a daemon thread and stop it on exit."""
    server = OpenAILoopbackServer(replies if replies is not None else [])
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


@contextmanager
def readonly_services(runtime: PluginRuntime, context: ToolContext, *, owner: str) -> Generator[tuple[LeaseContext, RuntimeServices]]:
    """Exercise the same scoped read services as an admitted plugin."""
    lease = runtime._open_lease(
        owner=owner,
        session_id=context.session_id,
        run_id=context.run_id,
        invocation_id=context.invocation_id,
        readonly=True,
        actor=context.actor,
        origin_visible_tools=context.origin_visible_tools,
        origin_readonly=context.origin_readonly,
        abort_signal=context.abort_signal,
    )
    try:
        yield lease, RuntimeServices(runtime, lease)
    finally:
        runtime._revoke_lease(lease)


def register_core(core: Core) -> Core:
    """Register an already-opened Core for the autouse ``close_cores`` teardown."""
    _CREATED.append(core)
    return core


def discard_core(core: Core) -> None:
    """Stop tracking a Core the test closed itself, avoiding a double close."""
    if core in _CREATED:
        _CREATED.remove(core)


def open_core_for_test(tmp_path: Path, *, clock: Clock | None = None, auto_drain: bool = True) -> Core:
    """Open a Core at ``tmp_path/workspace`` with state in ``tmp_path/state``.

    The workspace is created when absent, so a test with no ``voidcode.toml``
    can use the helper directly. The Core is registered for the autouse
    ``close_cores`` teardown, so a test that fails mid-turn still releases its
    processes and database handles.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    core = open_core(workspace, state_dir=tmp_path / "state", clock=clock, auto_drain=auto_drain)
    _CREATED.append(core)
    return core


def write_loopback_config(
    workspace: Path,
    server: OpenAILoopbackServer,
    source: Path,
    *,
    plugin_id: str,
    bundled: tuple[str, ...] = (),
    read_only: bool = False,
    enabled: bool = True,
    approval_mode: str = "yolo",
    api_key: str = "loopback-secret-not-for-storage",
) -> None:
    """Write the ``voidcode.toml`` for a guardrailed test workspace.

    The workspace enables the loopback provider and the path plugin at
    ``source`` when ``enabled`` is true.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/exact-model"},
        "policy": {"approval_mode": approval_mode, "read_only": read_only},
        "providers": {
            "endpoint": {
                "api_key": api_key,
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            }
        },
        "plugins": {**bundled_plugin_config("providers", *bundled), plugin_id: {"path": str(source), "enabled": enabled}},
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def close_cores() -> Iterator[None]:
    """Fixture body closing every Core registered by ``open_core_for_test``."""
    try:
        yield
    finally:
        while _CREATED:
            core = _CREATED.pop()
            if not core.closed:
                core.close()


@dataclass(frozen=True, slots=True)
class ToolSnapshotStub:
    plugin_runtime: PluginRuntime
    catalog: CatalogSnapshot
    config: ExecutionConfig = field(default_factory=ExecutionConfig)
    admission: None = None
    revision_id: str = "rev"


def tool_catalog(*bindings: EffectiveTool) -> CatalogSnapshot:
    tools = {binding.definition.name: binding for binding in bindings}
    return CatalogSnapshot(bindings=tools, visible=tools, commands=(), providers=(), views=(), queries=(), observers=(), hooks=())


def tool_snapshot(runtime: PluginRuntime, *bindings: EffectiveTool) -> ToolSnapshotStub:
    return ToolSnapshotStub(runtime, tool_catalog(*bindings))


def governance_host() -> Mock:
    host = Mock(spec_set=GovernanceHost)
    host.policy_read_only = False
    host.approval_mode = "yolo"
    host.default_abort = None
    host.active_abort.return_value = None
    host.store.session_overlays.return_value = ()
    host.store.session_overlay_records.return_value = ()
    host.commit_pipeline.commit_hook_events.side_effect = AssertionError("unexpected hook commit")
    return host
