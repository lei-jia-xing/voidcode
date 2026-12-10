"""Remote HTTP MCP env-ref authentication and secret redaction tests."""

from __future__ import annotations

import socket
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import build_mcp_manager


@contextmanager
def _auth_http_mcp_server(*, expected_bearer: str, expected_custom: str) -> Generator[tuple[str, list[dict[str, str]]]]:
    mcp = MCPServer("auth-audit")

    @mcp.tool()
    def echo(text: str) -> str:
        return f"auth-echo: {text}"

    app = mcp.streamable_http_app(json_response=True)
    observed_headers: list[dict[str, str]] = []

    async def application(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
        observed_headers.append(headers)
        if headers.get("authorization") != f"Bearer {expected_bearer}" or headers.get("x-tenant-key") != expected_custom:
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"unauthorized"})
            return
        await app(scope, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        http = uvicorn.Server(uvicorn.Config(application, log_level="critical", timeout_graceful_shutdown=2))
        worker = Thread(target=http.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not http.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert http.started, "HTTP auth fixture did not start"
            yield f"http://127.0.0.1:{port}/mcp", observed_headers
        finally:
            http.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "HTTP auth fixture did not stop"


def test_remote_http_missing_env_var_fails_visibly_without_touching_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VOIDCODE_TEST_MISSING_BEARER", raising=False)
    monkeypatch.delenv("VOIDCODE_TEST_MISSING_CUSTOM", raising=False)

    with _auth_http_mcp_server(expected_bearer="never", expected_custom="never") as (url, observed_headers):
        manager = build_mcp_manager(
            _mcp_config(
                {
                    "servers": {
                        "remote": {
                            "transport": "remote-http",
                            "url": url,
                            "bearer_token_env": "VOIDCODE_TEST_MISSING_BEARER",
                        }
                    }
                }
            )
        )
        try:
            with pytest.raises(ValueError, match="VOIDCODE_TEST_MISSING_BEARER"):
                manager.list_tools(server_name="remote", workspace=tmp_path, session_id="s-missing")
            assert observed_headers == []
            state = manager.current_state().servers["remote"]
            assert state.status == "failed"
            assert state.error is not None and "VOIDCODE_TEST_MISSING_BEARER" in state.error
        finally:
            manager.shutdown()

        manager2 = build_mcp_manager(
            _mcp_config(
                {
                    "servers": {
                        "remote": {
                            "transport": "remote-http",
                            "url": url,
                            "headers": {"X-Tenant-Key": "prefix-${VOIDCODE_TEST_MISSING_CUSTOM}"},
                        }
                    }
                }
            )
        )
        try:
            with pytest.raises(ValueError, match="VOIDCODE_TEST_MISSING_CUSTOM"):
                manager2.list_tools(server_name="remote", workspace=tmp_path, session_id="s-missing-2")
            assert observed_headers == []
        finally:
            manager2.shutdown()


def test_remote_http_env_auth_sends_headers_and_never_persists_secret_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_bearer = "secret-bearer-token-value-123"
    secret_tenant = "secret-tenant-key-value-456"
    monkeypatch.setenv("VOIDCODE_TEST_BEARER", secret_bearer)
    monkeypatch.setenv("VOIDCODE_TEST_TENANT", secret_tenant)

    config = _mcp_config(
        {
            "servers": {
                "remote": {
                    "transport": "remote-http",
                    "url": "http://127.0.0.1:9999/mcp",
                    "bearer_token_env": "VOIDCODE_TEST_BEARER",
                    "headers": {"X-Tenant-Key": "v2-${VOIDCODE_TEST_TENANT}"},
                }
            }
        }
    )
    with _auth_http_mcp_server(expected_bearer=secret_bearer, expected_custom=f"v2-{secret_tenant}") as (url, observed_headers):
        manager = build_mcp_manager(
            _mcp_config(
                {
                    "servers": {
                        "remote": {
                            "transport": "remote-http",
                            "url": url,
                            "bearer_token_env": "VOIDCODE_TEST_BEARER",
                            "headers": {"X-Tenant-Key": "v2-${VOIDCODE_TEST_TENANT}"},
                        }
                    }
                }
            )
        )
        try:
            tools = manager.list_tools(server_name="remote", workspace=tmp_path, session_id="s-auth")
            assert [tool.tool_name for tool in tools] == ["echo"]
            result = manager.call_tool(
                server_name="remote",
                tool_name="echo",
                arguments={"text": "ok"},
                workspace=tmp_path,
                session_id="s-auth",
            )
            assert result.content[0]["text"] == "auth-echo: ok"
            assert observed_headers
            assert all(h["authorization"] == f"Bearer {secret_bearer}" for h in observed_headers)
            assert all(h["x-tenant-key"] == f"v2-{secret_tenant}" for h in observed_headers)

            # Secret values never leak into config repr, state, or configuration digest
            assert secret_bearer not in repr(config)
            assert secret_tenant not in repr(config)
            assert secret_bearer not in repr(manager.current_state())
            assert secret_tenant not in repr(manager.current_state())
            assert secret_bearer not in manager.configuration_digest
            assert secret_tenant not in manager.configuration_digest
        finally:
            manager.shutdown()
