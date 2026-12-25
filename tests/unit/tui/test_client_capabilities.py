"""Client capability declarations, not transport identity, drive the TUI."""

from __future__ import annotations

import ast
import dataclasses
import re
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.sdk._client_common import (
    HealthModel,
    HealthStatus,
)
from voidcode.sdk._client_protocol import (
    ClientCapabilities,
    ClientCapability,
)
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandResult,
)
from voidcode.tui import catalog, rendering
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.keys import Key
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp

_LOCAL = ClientCapabilities(frozenset({ClientCapability.EMBEDDED, ClientCapability.MODEL_SWITCH, ClientCapability.THINKING_SWITCH}))


def _Terminal() -> StubTerminal:
    return StubTerminal(width=120, height=30)


class _Client(StubClient):
    def __init__(self, capabilities: ClientCapabilities) -> None:
        super().__init__()
        self.capabilities = capabilities
        self.invoked: list[tuple[str, str, str]] = []

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())

    def health(self) -> HealthStatus:
        # Undriven: refresh_health drops failures and keeps the upgrade each test installs directly.
        raise NotImplementedError("health refresh is not driven by this stub")

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult:
        self.invoked.append((session_id, name, expected_revision))
        return CommandResult(status="ok", data={"to_revision_id": "rev-2"})


def _health(workspace: str, *, levels: tuple[str, ...] = ("low", "high")) -> HealthStatus:
    return HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace=workspace,
        revision_id="rev-1",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt",
            provider="openai",
            model="gpt",
            reasoning_effort="low",
            reasoning_levels=levels,
            context_window=200000,
        ),
    )


def _plain(rows: list[str]) -> str:
    return "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", row) for row in rows)


def _settle(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("app background work never settled")


def test_client_arms_declare_their_capabilities() -> None:
    assert CoreLocalClient.capabilities == _LOCAL
    remote = CoreRpcClient("http://127.0.0.1:1")
    assert remote.capabilities == ClientCapabilities()
    try:
        remote.capabilities.supported = frozenset({ClientCapability.EMBEDDED})  # ty: ignore[invalid-assignment]
    except dataclasses.FrozenInstanceError:
        pass
    else:  # pragma: no cover - a mutable declaration would be a contract break
        raise AssertionError("client capabilities must be frozen")


def test_footer_shortens_workspace_only_when_embedded_is_declared() -> None:
    workspace = str(Path.home() / "capability-workspace")
    embedded = CoreTuiApp(_Client(_LOCAL), session_id="s1", terminal=_Terminal())
    embedded.state.upgrade = _health(workspace)
    assert rendering.footer_context(embedded, 160).startswith("~/capability-workspace")

    remote = CoreTuiApp(_Client(ClientCapabilities()), session_id="s1", terminal=_Terminal())
    remote.state.upgrade = _health(workspace)
    assert workspace in rendering.footer_context(remote, 160)
    assert "~/" not in rendering.footer_context(remote, 160)


def test_remote_arm_refuses_model_and_effort_switches_visibly(tmp_path: Path) -> None:
    terminal = _Terminal()
    client = _Client(ClientCapabilities())
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app.state.upgrade = _health("/srv/ws")

    app._tui_model("openai/gpt")
    app._tui_effort("high")

    error = "Model config lives with the server: switch from the server workspace"
    assert _plain(terminal.committed).count(error) == 2
    assert not (tmp_path / "voidcode.toml").exists()
    assert client.invoked == []
    assert app._work.pending == 0


def test_remote_arm_still_shows_the_admitted_model_and_levels() -> None:
    terminal = _Terminal()
    app = CoreTuiApp(_Client(ClientCapabilities()), session_id="s1", terminal=terminal)
    app.state.upgrade = _health("/srv/ws")

    app._tui_model("")
    app._tui_effort("")
    assert app._dispatch_slash_command("/thinking high") is True
    assert app._dispatch_slash_command("/exit") is True

    text = _plain(terminal.committed)
    assert "=== Model (admitted) ===" in text
    assert "=== Effort (admitted) ===" in text
    assert "openai/gpt" in text
    assert "low, high" in text
    assert "Usage: /thinking [on|off|toggle] (use /effort for reasoning level)" in text
    assert "Unknown command: /exit" in text


def test_local_bare_effort_opens_picker_when_levels_declared(tmp_path: Path) -> None:
    from voidcode.tui.views import InteractiveChoices, TuiOverlayAction

    terminal = _Terminal()
    client = _Client(ClientCapabilities(frozenset({ClientCapability.THINKING_SWITCH})))
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app.state.upgrade = _health("/srv/ws")
    catalog.cache(app, (), "rev-1")
    app._tui_effort("")
    assert isinstance(app.state.overlays.active, InteractiveChoices)
    assert app.state.overlays.active.view.action == TuiOverlayAction.SELECT_EFFORT
    assert [opt.id for opt in app.state.overlays.active.view.options] == ["low", "high"]
    app._handle_overlay_key(Key("down"))
    app._handle_overlay_key(Key("enter"))
    _settle(app)
    assert "[Effort set: high (rev rev-2)]" in _plain(terminal.committed)


@pytest.mark.parametrize(
    ("config", "notice"),
    [
        ("[providers.endpoint]\nbase_url = 'http://127.0.0.1:1'\napi_key = false\n", "Use /model <provider/model>"),
        ("[model", "Cannot load model catalog: invalid configuration TOML"),
    ],
)
def test_model_picker_explains_unavailable_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str, notice: str) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    (tmp_path / "voidcode.toml").write_text(config, encoding="utf-8")
    terminal = _Terminal()
    client = _Client(_LOCAL)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app._tui_model("")
    _settle(app)
    assert app.active_overlay is None
    assert notice in _plain(terminal.committed)
    assert client.invoked == []


def test_model_picker_refuses_selection_after_a_revision_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    config_path = tmp_path / "voidcode.toml"
    original = "[providers.openai]\napi_key = 'test-key'\n"
    config_path.write_text(original, encoding="utf-8")
    terminal = _Terminal()
    client = _Client(_LOCAL)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app._tui_model("")
    _settle(app)
    catalog.cache(app, (), "rev-2")
    app._handle_overlay_key(Key("enter"))
    _settle(app)
    assert "Model catalog is stale; reopen /model" in _plain(terminal.committed)
    assert config_path.read_text(encoding="utf-8") == original
    assert client.invoked == []


def test_declared_effort_capability_switches_and_reloads(tmp_path: Path) -> None:
    terminal = _Terminal()
    client = _Client(_LOCAL)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app.state.upgrade = _health("/srv/ws")
    catalog.cache(app, (), "rev-1")

    assert app._dispatch_slash_command("/effort high") is True
    assert app.status_line == "Switching effort..."
    _settle(app)

    import tomllib

    payload = tomllib.loads((tmp_path / "voidcode.toml").read_text(encoding="utf-8"))
    assert payload["model"]["reasoning_effort"] == "high"
    assert client.invoked == [("s1", "reload", "rev-1")]
    assert "[Effort set: high (rev rev-2)]" in _plain(terminal.committed)


def test_tui_client_dispatch_has_no_transport_identity_checks() -> None:
    root = Path(__file__).resolve().parents[3] / "src" / "voidcode" / "tui"
    for name in ("terminal_app.py", "rendering.py", "command_actions.py"):
        source = (root / name).read_text(encoding="utf-8")
        assert "CoreLocalClient" not in source, name
        assert "CoreRpcClient" not in source, name
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module in {"voidcode.tui.local_client", "voidcode.tui.client"}:
                pytest.fail(f"{name}:{node.lineno}: imports a concrete transport client")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance":
                assert not any(isinstance(argument, ast.Attribute) and argument.attr == "client" for argument in node.args), (
                    name,
                    node.lineno,
                )


def test_explicit_effort_remains_available_without_declared_ladder(tmp_path: Path) -> None:
    terminal = _Terminal()
    client = _Client(_LOCAL)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app.state.upgrade = _health("/srv/ws", levels=())
    catalog.cache(app, (), "rev-1")
    app._tui_effort("off")
    _settle(app)
    assert "[Effort set: off (rev rev-2)]" in _plain(terminal.committed)
    assert client.invoked == [("s1", "reload", "rev-1")]
