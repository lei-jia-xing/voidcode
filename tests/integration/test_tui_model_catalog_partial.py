"""A partial model catalog is distinguishable from a complete or failed one."""

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.tui_pty import TuiPty
from voidcode.capabilities.providers.native.model_catalog import static_catalog_model_ids
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml, load_config

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


def _isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for variable, suffix in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
        monkeypatch.setenv(variable, str(home / suffix))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def _write_config(workspace: Path, url: str, *, mixed: bool) -> bytes:
    endpoint = {"api_key": "fake-local-model-catalog-secret", "base_url": url}
    providers = {"endpoint": endpoint}
    if mixed:
        providers["openai"] = endpoint
    path = workspace / "voidcode.toml"
    path.write_text(
        dumps_toml({"plugins": bundled_plugin_config("providers"), "providers": providers, "model": {"model": "endpoint/custom-model"}}),
        encoding="utf-8",
    )
    return path.read_bytes()


def test_mixed_catalog_reports_failed_provider_without_losing_valid_choices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    error = {"error": {"message": "fake-local-model-catalog-secret", "type": "server_error"}}
    with loopback_server([error, error]) as server:
        server.model_listing_status = 503
        before = _write_config(workspace, f"http://127.0.0.1:{server.server_port}/v1", mixed=True)
        target = f"openai/{static_catalog_model_ids('openai')[0]}"
        with TuiPty(workspace, tmp_path / "state", width=100, height=28) as term:
            term.until("endpoint/custom-model")
            term.send(b"/model\r")
            term.until("Choose a model · partial catalog")
            term.until(target)
            term.send(b"endpoint")
            term.until("No matches")
            assert "partial catalog" in term.screen.visible()
            term.send(b"\x1b")
            term.until_gone("No matches")
            term.send(b"\x1b")
            term.until_gone("Choose a model")
            term.until("Model catalog incomplete:")
            term.until("HTTP 503")
            term.until("Use /model <provider/model>")
            assert b"fake-local-model-catalog-secret" not in term.output
            assert (workspace / "voidcode.toml").read_bytes() == before
            assert server.requests == [{"method": "GET", "path": "/v1/models"}]

            term.send(b"/model\r")
            term.until("Choose a model · partial catalog")
            term.send(target.encode())
            term.until_screen(
                lambda screen: f"Filter: {target}" in screen.visible() and f"[1] {target}" in screen.visible(), "valid filtered model option"
            )
            term.send(b"\r")
            term.until("Model switched:")
            assert load_config(workspace).model.model == target
            assert server.requests == [{"method": "GET", "path": "/v1/models"}] * 2
            term.quit()


@pytest.mark.parametrize("healthy", [True, False])
def test_single_provider_full_success_or_failure_keeps_existing_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, healthy: bool) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    response = (
        {"data": [{"id": "custom-model", "object": "model", "created": 1, "owned_by": "loopback"}]} if healthy else {"error": {"message": "outage"}}
    )
    with loopback_server([response]) as server:
        server.model_listing_status = 200 if healthy else 503
        _write_config(workspace, f"http://127.0.0.1:{server.server_port}/v1", mixed=False)
        with TuiPty(workspace, tmp_path / "state", width=80, height=24) as term:
            term.until("endpoint/custom-model")
            term.send(b"/model\r")
            if healthy:
                term.until("endpoint/custom-model [current]")
                assert "partial catalog" not in term.screen.visible()
                term.send(b"\x1b")
                term.until_gone("Choose a model")
            else:
                term.until("Cannot load model catalog:")
                term.until("HTTP 503")
            assert b"Model catalog incomplete:" not in term.output
            assert server.requests == [{"method": "GET", "path": "/v1/models"}]
            term.quit()
