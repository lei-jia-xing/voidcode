"""First-run onboarding through real terminal input, no paid APIs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.auth_store import AuthStore, auth_path
from voidcode.bootstrap import bundled_sources
from voidcode.capabilities.providers.native.credentials import ApiKeyCredential
from voidcode.capabilities.providers.native.model_catalog import static_catalog_model_ids
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml, load_config
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


def isolate_provider_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for row in PROVIDER_TABLE:
        for variable in (*row.env_vars, f"{row.id.upper().replace('-', '_')}_API_KEY"):
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "auth-state"))


def test_fresh_workspace_does_not_commit_unconfigured_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_provider_env(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    with TuiPty(workspace, state, width=100) as terminal:
        terminal.until("/model to choose")
        terminal.send(b"/model\r")
        terminal.until("No models available. Use /login")
        terminal.send(b"/login\r")
        terminal.until("Sign in to a provider")
        terminal.send(b"\x1b")
        terminal.until_gone("Sign in to a provider")
        terminal.send(b"My unsent prompt\r")
        terminal.until("Set up a model")
        terminal.send(b"\x1b")
        terminal.until("My unsent prompt")
        terminal.send(b"\x03")
        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0
    store = SqliteStore(state / "voidcode.db")
    try:
        row = store.sessions(workspace=str(workspace))[0]
        assert row.turn == 0
        assert not any(event.event_type == "core.user_message" for event in store.events(row.session_id))
    finally:
        store.close()
    assert not (workspace / "voidcode.toml").exists()
    assert not auth_path().exists()


def test_explicit_setup_reaches_model_turn_with_preserved_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_provider_env(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    replies = [
        {"object": "list", "data": [{"id": "loopback-model", "object": "model", "created": 0, "owned_by": "local"}]},
        openai_response(message={"role": "assistant", "content": "first useful response"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "configured restart response"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        plugins = {name: {"enabled": name == "providers"} for name in bundled_sources()}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {"plugins": plugins, "providers": {"endpoint": {"base_url": f"http://127.0.0.1:{server.server_port}/v1"}}},
            )
        )
        with TuiPty(workspace, state, width=120) as terminal:
            terminal.until("/model to choose")
            terminal.send(b"first useful prompt\r")
            terminal.until("Set up a model")
            assert not server.requests
            terminal.send(b"\x1b[B\r")
            terminal.until("Sign in to a provider")
            terminal.send(b"endpoint\r")
            terminal.until("Enter Endpoint API key")
            terminal.send(b"\r")
            terminal.until("Login did not complete")
            assert not auth_path().exists()
            assert not server.requests
            terminal.until("first useful prompt")
            terminal.send(b"\r")
            terminal.until("Set up a model")
            terminal.send(b"\x1b[B\r")
            terminal.until("Sign in to a provider")
            terminal.send(b"endpoint\r")
            # The first prompt remains in terminal scrollback after the rejected login.
            # Wait for the new child to actually disable echo and issue its own prompt.
            terminal.until_screen(
                lambda _screen: terminal.output.count(b"Enter Endpoint API key") >= 2,
                "second login prompt",
            )
            terminal.send(b"local-only-test-credential\r")
            terminal.until("Set up a model")
            assert b"local-only-test-credential" not in terminal.output
            assert not server.requests
            terminal.send(b"\r")
            terminal.until("endpoint/loopback-model")
            terminal.send(b"\r")
            terminal.until("Model switched")
            terminal.until("first useful prompt")
            terminal.until_gone("/model to choose")
            terminal.send(b"\r")
            terminal.until("first useful response")
            terminal.quit()
        assert load_config(workspace).model.model == "endpoint/loopback-model"
        assert AuthStore(auth_path()).read("endpoint") is not None
        assert len(server.requests) == 2
        assert server.requests[-1]["model"] == "loopback-model"
        assert "first useful prompt" in str(server.requests[-1]["messages"])
        with TuiPty(workspace, state, width=120) as terminal:
            terminal.until("endpoint/loopback-model")
            terminal.settle()
            assert "/model to choose" not in terminal.screen.visible()
            terminal.send(b"configured restart prompt\r")
            terminal.until("configured restart response")
            terminal.quit()
        assert len(server.requests) == 3


def test_existing_stored_credential_offers_model_choice_without_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_provider_env(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    credential = ApiKeyCredential(key="stored-offline-test")
    store = AuthStore(auth_path())
    store.put("deepseek", credential)
    candidate = static_catalog_model_ids("deepseek")[0]
    with TuiPty(workspace, tmp_path / "state", width=120) as terminal:
        terminal.until("/model to choose")
        terminal.send(b"/model\r")
        terminal.until(f"deepseek/{candidate}")
        terminal.send(b"\x1b")
        terminal.until_gone("Choose a model")
        assert b"Enter DeepSeek API key" not in terminal.output
        assert b"stored-offline-test" not in terminal.output
        terminal.quit()
    assert store.read("deepseek") == credential
    assert not (workspace / "voidcode.toml").exists()


def test_session_model_override_is_not_blocked_by_unset_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_provider_env(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins = {name: {"enabled": name in {"providers", "plan"}} for name in bundled_sources()}
    with loopback_server([openai_response(message={"role": "assistant", "content": "plan route is ready"}, finish="stop")]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": plugins,
                    "providers": {"endpoint": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "offline"}},
                    "model": {"roles": {"plan": "endpoint/plan-model"}},
                }
            )
        )
        with TuiPty(workspace, tmp_path / "state", width=120) as terminal:
            terminal.until("/model to choose")
            terminal.send(b"/plan review scope\r")
            terminal.until("Plan mode enabled")
            terminal.send(b"Only analyze the plan\r")
            terminal.until("plan route is ready")
            terminal.quit()
        assert server.requests[-1]["model"] == "plan-model"
