"""The MCP slash help and documented JSON invoke the actual local SDK transport."""

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.tui_pty import TuiPty
from tests.integration.test_mcp_http import server
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


@pytest.mark.parametrize("width", [80, 120])
def test_mcp_slash_usage_matches_actual_schema_and_transport(tmp_path: Path, width: int) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with server() as (url, _, responses):
        plugins = bundled_plugin_config("mcp")
        plugins["mcp"] = {"enabled": True, "config": {"servers": {"demo": {"transport": "remote-http", "url": url}}}}
        (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins, "policy": {"approval_mode": "yolo"}}), encoding="utf-8")
        with TuiPty(workspace, tmp_path / "state", width=width, height=30) as term:
            term.until("no model")
            term.send(b"/help mcp.prompt\r")
            term.until('invocation: /mcp prompt {"server":"…","prompt":"…","arguments":{}}')
            term.send(b"/mcp prompt\r")
            term.until('Usage: /mcp prompt {"server":"…","prompt":"…","arguments":{}}')
            term.send(b"\x15")  # Clear a kept invalid-command draft after #559.
            term.send(b"/mcp prompt demo review\r")
            term.until("Arguments must be valid JSON")
            term.send(b"\x15")
            assert responses == []

            # Existing natural bare/server shortcuts and explicit filters are passive.
            term.send(b"/mcp\r")
            term.until("MCP servers")
            term.send(b"\x1b")
            term.until_gone("MCP servers")
            term.send(b"/mcp demo\r")
            term.until("Tools: not discovered")
            term.send(b"\x1b")
            term.until_gone("MCP server details")
            term.send(b'/mcp {"server":"demo","kind":"prompts","offset":0}\r')
            term.until("Prompts: not discovered")
            term.send(b"\x1b")
            term.until_gone("MCP server details")
            assert responses == []

            term.send(b'/mcp prompt {"server":"demo","prompt":"review","arguments":{"text":"file.py"}}\r')
            term.until("Rendered MCP prompt demo/review")
            term.until("review file.py")
            assert any(method == "POST" and status == 200 for method, status in responses)
            assert term.process.poll() is None
            term.quit()


def test_mcp_prompt_discovery_failure_shows_server_not_internal_constructor(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with server() as (url, failures, responses):
        failures["posts"] = True
        plugins = bundled_plugin_config("mcp")
        plugins["mcp"] = {"enabled": True, "config": {"servers": {"broken": {"transport": "remote-http", "url": url}}}}
        (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins, "policy": {"approval_mode": "yolo"}}), encoding="utf-8")
        with TuiPty(workspace, tmp_path / "state", width=100, height=28) as term:
            term.until("no model")
            term.send(b"/mcp prompts\r")
            term.until("MCP prompt discovery failed")
            term.until_screen(
                lambda screen: "broken: MCP server error: Server returned an error response" in " ".join(screen.visible().split()),
                "actual MCP server diagnostic",
            )
            assert r"\x0a" not in term.screen.document
            assert "CommandResult" not in term.screen.document
            assert ("POST", 503) in responses
            term.quit()
