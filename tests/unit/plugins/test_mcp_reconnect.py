"""MCP single-shot reconnect for read-only ops, stdio restart, no tool replay, and HTTP 429 backoff."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import (
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    Prompt,
    PromptMessage,
    ReadResourceResult,
    Resource,
    ResourceTemplate,
    TextContent,
    TextResourceContents,
    Tool,
)

from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp._http import _Initial429RetryClient
from voidcode.plugins.mcp.mcp_manager import ManagedMcpManager
from voidcode.plugins.mcp.remote_tools import mcp_remote_tool
from voidcode.plugins.mcp.types import McpCallError, McpTextResourceContents, McpToolDescriptor

_SESSION_ID = "reconnect-session"
_KEY = (_SESSION_ID, "demo")


class _AbortSignal:
    def __init__(self, cancelled: bool = False) -> None:
        self.cancelled = cancelled
        self.reason: str | None = None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self.cancelled = value
        self.reason = reason


def _make_running(session: object, *, token: str, process_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        key=_KEY,
        server_name="demo",
        io_lock=asyncio.Lock(),
        session=session,
        process_id=process_id,
        transport=SimpleNamespace(closed=False, close=lambda: None),
        notification_token=token,
        surface_epochs={"tools": 0, "prompts": 0},
        active_elicitation_bridge=None,
    )


def _reconnect_manager(
    monkeypatch: pytest.MonkeyPatch,
    sessions: list[object],
    *,
    process_ids: list[str | None] | None = None,
) -> tuple[ManagedMcpManager, list[str], list[str]]:
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    starts: list[str] = []
    terminated: list[str] = []

    async def ensure(**_kwargs: object) -> Any:
        existing = manager._running_servers.get(_KEY)
        if existing is not None:
            return existing
        idx = len(starts)
        assert idx < len(sessions), f"unexpected reconnect #{idx + 1}"
        token = f"tok-{idx + 1}"
        pid = process_ids[idx] if process_ids is not None else None
        starts.append(token)
        running = _make_running(sessions[idx], token=token, process_id=pid)
        manager._running_servers[_KEY] = running  # ty: ignore[invalid-assignment]
        manager._set_server_state_owned(key=_KEY, status="running")
        return running

    async def terminate(running: Any) -> tuple[()]:
        terminated.append(running.notification_token)
        running.transport.closed = True
        return ()

    monkeypatch.setattr(manager, "_ensure_running_owned", ensure)
    monkeypatch.setattr(manager, "_terminate_running_server_owned", terminate)
    return manager, starts, terminated


@pytest.mark.parametrize(
    ("op_name", "drop_exc"),
    [
        ("list_resources", MCPError(-32000, "Connection closed")),
        ("read_resource", MCPError(-32000, "Connection closed")),
        ("list_resource_templates", MCPError(-32000, "Connection closed")),
        ("list_prompts", MCPError(-32000, "Connection closed")),
        ("get_prompt", MCPError(-32000, "Connection closed")),
        ("list_tools", BrokenPipeError("broken stdio pipe")),
    ],
)
def test_read_only_operations_reconnect_once_and_release_old_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    op_name: str,
    drop_exc: Exception,
) -> None:
    calls: list[str] = []

    class DroppingSession:
        async def list_tools(self, *, params=None):
            _ = params
            calls.append("drop:list_tools")
            raise drop_exc

        async def list_resources(self, *, params=None):
            _ = params
            calls.append("drop:list_resources")
            raise drop_exc

        async def read_resource(self, uri):
            _ = uri
            calls.append("drop:read_resource")
            raise drop_exc

        async def list_resource_templates(self, *, params=None):
            _ = params
            calls.append("drop:list_resource_templates")
            raise drop_exc

        async def list_prompts(self, *, params=None):
            _ = params
            calls.append("drop:list_prompts")
            raise drop_exc

        async def get_prompt(self, name, arguments, **kwargs):
            _ = name, arguments, kwargs
            calls.append("drop:get_prompt")
            raise drop_exc

    class HealthySession:
        async def list_tools(self, *, params=None):
            _ = params
            calls.append("ok:list_tools")
            return ListToolsResult(tools=[Tool(name="echo", input_schema={"type": "object"})])

        async def list_resources(self, *, params=None):
            _ = params
            calls.append("ok:list_resources")
            return ListResourcesResult(resources=[Resource(uri="test://one", name="one")])

        async def read_resource(self, uri):
            calls.append(f"ok:read_resource:{uri}")
            return ReadResourceResult(contents=[TextResourceContents(uri=uri, text="recovered")])

        async def list_resource_templates(self, *, params=None):
            _ = params
            calls.append("ok:list_resource_templates")
            return ListResourceTemplatesResult(resource_templates=[ResourceTemplate(uri_template="test://item/{id}", name="item")])

        async def list_prompts(self, *, params=None):
            _ = params
            calls.append("ok:list_prompts")
            return ListPromptsResult(prompts=[Prompt(name="review")])

        async def get_prompt(self, name, arguments, **kwargs):
            _ = arguments, kwargs
            calls.append(f"ok:get_prompt:{name}")
            return GetPromptResult(messages=[PromptMessage(role="user", content=TextContent(text="prompt ok"))])

    manager, starts, terminated = _reconnect_manager(monkeypatch, [DroppingSession(), HealthySession()])
    if op_name == "get_prompt":

        async def _seed_prompt() -> None:
            manager._running_servers[_KEY] = _make_running(DroppingSession(), token="tok-1")  # ty: ignore[invalid-assignment]
            starts.append("tok-1")
            manager._set_server_state_owned(key=_KEY, status="running")
            from voidcode.plugins.mcp.types import McpPromptDescriptor

            manager._prompt_descriptors_by_server[_KEY] = {"review": McpPromptDescriptor(server_name="demo", name="review")}

        manager._submit(_seed_prompt())
    try:
        if op_name == "list_tools":
            result = manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_SESSION_ID)
            assert [item.tool_name for item in result] == ["echo"]
        elif op_name == "list_resources":
            result = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_SESSION_ID)
            assert [item.uri for item in result] == ["test://one"]
        elif op_name == "read_resource":
            result = manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id=_SESSION_ID)
            first = result.contents[0]
            assert isinstance(first, McpTextResourceContents)
            assert first.text == "recovered"
        elif op_name == "list_resource_templates":
            result = manager.list_resource_templates(server_name="demo", workspace=tmp_path, session_id=_SESSION_ID)
            assert [item.uri_template for item in result] == ["test://item/{id}"]
        elif op_name == "list_prompts":
            result = manager.list_prompts(server_name="demo", workspace=tmp_path, session_id=_SESSION_ID)
            assert [item.name for item in result] == ["review"]
        elif op_name == "get_prompt":
            result = manager.get_prompt(server_name="demo", prompt_name="review", arguments={}, workspace=tmp_path, session_id=_SESSION_ID)
            assert result.messages[0].content["text"] == "prompt ok"
        assert starts == ["tok-1", "tok-2"]
        assert terminated == ["tok-1"]
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()


def test_read_only_reconnect_stops_after_second_drop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    attempts = 0

    class AlwaysDrop:
        async def read_resource(self, uri):
            nonlocal attempts
            _ = uri
            attempts += 1
            raise MCPError(-32000, "Connection closed")

    manager, starts, terminated = _reconnect_manager(monkeypatch, [AlwaysDrop(), AlwaysDrop()])
    try:
        with pytest.raises(McpCallError, match="Connection closed"):
            manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id=_SESSION_ID)
        assert attempts == 2
        assert starts == ["tok-1", "tok-2"]
        assert terminated == ["tok-1", "tok-2"]
        assert manager.current_state().servers["demo"].status == "failed"
    finally:
        manager.shutdown()


def test_crashed_stdio_process_restarts_on_next_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cancelled: list[str] = []
    dead_pids = {"mcp-dead"}

    class FakeProcessServices:
        def open_service_process_transport(self, process_id: str) -> object:
            if process_id in dead_pids:
                raise ValueError(f"service process {process_id!r} has exited; read its spool instead")
            return SimpleNamespace(close=lambda: None)

        def cancel_process(self, process_id: str) -> None:
            cancelled.append(process_id)

    class HealthySession:
        async def list_resources(self, *, params=None):
            _ = params
            return ListResourcesResult(resources=[Resource(uri="test://restarted", name="ok")])

    manager, starts, terminated = _reconnect_manager(
        monkeypatch,
        [HealthySession(), HealthySession()],
        process_ids=["mcp-dead", "mcp-fresh"],
    )
    try:
        resources = manager.list_resources(
            server_name="demo",
            workspace=tmp_path,
            session_id=_SESSION_ID,
            process_services=FakeProcessServices(),  # ty: ignore[invalid-argument-type]
        )
        assert [item.uri for item in resources] == ["test://restarted"]
        assert starts == ["tok-1", "tok-2"]
        assert terminated == ["tok-1"]
        assert cancelled == ["mcp-dead"]
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()


def test_tools_call_never_auto_replays_after_connection_drop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    call_count = 0

    class DroppingToolSession:
        async def call_tool(self, name, arguments, **kwargs):
            nonlocal call_count
            _ = name, arguments, kwargs
            call_count += 1
            raise MCPError(-32000, "Connection closed")

    class HealthyToolSession:
        async def call_tool(self, name, arguments, **kwargs):
            nonlocal call_count
            _ = name, arguments, kwargs
            call_count += 1
            raise AssertionError("tools/call must never auto-replay onto a replacement session")

    manager, starts, terminated = _reconnect_manager(monkeypatch, [DroppingToolSession(), HealthyToolSession()])
    descriptor = McpToolDescriptor(server_name="demo", tool_name="mutate", description="writes state", input_schema={"type": "object"})
    remote_tool = mcp_remote_tool(manager=manager, descriptor=descriptor, name="mcp__demo__mutate")
    assert remote_tool.definition.replay_policy == "never"

    async def _seed_tool() -> None:
        running = _make_running(DroppingToolSession(), token="tok-1")
        manager._running_servers[_KEY] = running  # ty: ignore[invalid-assignment]
        starts.append("tok-1")
        manager._set_server_state_owned(key=_KEY, status="running")
        manager._tool_descriptors_by_server[_KEY] = {"mutate": descriptor}

    manager._submit(_seed_tool())
    try:
        with pytest.raises(McpCallError, match="Connection closed") as caught:
            manager.call_tool(
                server_name="demo",
                tool_name="mutate",
                arguments={},
                workspace=tmp_path,
                session_id=_SESSION_ID,
            )
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
        assert call_count == 1
        assert starts == ["tok-1"]
        assert terminated == ["tok-1"]
        assert manager.current_state().servers["demo"].status == "failed"
    finally:
        manager.shutdown()


def test_http_initial_429_retries_with_retry_after_and_respects_caps_and_non_init() -> None:
    async def run() -> None:
        # 1. Retry-After honored and recovers on second attempt.
        sleeps: list[float] = []
        responses_1 = [
            httpx2.Response(429, headers={"Retry-After": "2"}, content=b"slow down"),
            httpx2.Response(200, headers={"content-type": "application/json"}, content=b'{"jsonrpc":"2.0","id":1,"result":{}}'),
        ]
        attempts_1 = 0

        async def handler_1(request: httpx2.Request) -> httpx2.Response:
            nonlocal attempts_1
            _ = request
            resp = responses_1[attempts_1]
            attempts_1 += 1
            return resp

        async def record_sleep(delay: float) -> None:
            sleeps.append(delay)

        init_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
        async with _Initial429RetryClient(
            server_name="remote",
            transport=httpx2.MockTransport(handler_1),
            sleep=record_sleep,
        ) as client:
            req = client.build_request("POST", "https://example.test/mcp", content=init_body)
            resp = await client.send(req)
            assert resp.status_code == 200
            assert attempts_1 == 2
            assert sleeps == [2.0]

        # 2. Exhausts after 3 attempts with exponential fallback when Retry-After is absent.
        sleeps_2: list[float] = []
        attempts_2 = 0

        async def handler_2(request: httpx2.Request) -> httpx2.Response:
            nonlocal attempts_2
            _ = request
            attempts_2 += 1
            return httpx2.Response(429, content=b"rate limited")

        async def record_sleep_2(delay: float) -> None:
            sleeps_2.append(delay)

        async with _Initial429RetryClient(
            server_name="remote",
            transport=httpx2.MockTransport(handler_2),
            sleep=record_sleep_2,
        ) as client:
            req = client.build_request("POST", "https://example.test/mcp", content=init_body)
            resp = await client.send(req)
            body = json.loads(resp.content)
            assert resp.status_code == 429
            assert attempts_2 == 3
            assert sleeps_2 == [1.0, 2.0]
            assert "429 Too Many Requests after 3 attempts" in body["error"]["message"]

        # 3. Retry-After above cap fails visibly immediately without sleeping.
        sleeps_3: list[float] = []
        attempts_3 = 0

        async def handler_3(request: httpx2.Request) -> httpx2.Response:
            nonlocal attempts_3
            _ = request
            attempts_3 += 1
            return httpx2.Response(429, headers={"Retry-After": "45"}, content=b"too slow")

        async def record_sleep_3(delay: float) -> None:
            sleeps_3.append(delay)

        async with _Initial429RetryClient(
            server_name="remote",
            transport=httpx2.MockTransport(handler_3),
            sleep=record_sleep_3,
        ) as client:
            req = client.build_request("POST", "https://example.test/mcp", content=init_body)
            resp = await client.send(req)
            body = json.loads(resp.content)
            assert resp.status_code == 429
            assert attempts_3 == 1
            assert sleeps_3 == []
            assert "exceeds 30s cap" in body["error"]["message"]

        # 4. Cancellation during backoff stops cleanly.
        signal = _AbortSignal()

        async def handler_4(request: httpx2.Request) -> httpx2.Response:
            _ = request
            return httpx2.Response(429, headers={"Retry-After": "1"}, content=b"wait")

        async def cancel_on_sleep(_delay: float) -> None:
            signal.cancelled = True

        async with _Initial429RetryClient(
            server_name="remote",
            transport=httpx2.MockTransport(handler_4),
            abort_signal=signal,
            sleep=cancel_on_sleep,
        ) as client:
            req = client.build_request("POST", "https://example.test/mcp", content=init_body)
            resp = await client.send(req)
            body = json.loads(resp.content)
            assert resp.status_code == 429
            assert "cancelled" in body["error"]["message"]

        # 5. Non-initialize POSTs (e.g. tools/call) are NEVER retried on 429.
        tool_attempts = 0

        async def handler_5(request: httpx2.Request) -> httpx2.Response:
            nonlocal tool_attempts
            _ = request
            tool_attempts += 1
            return httpx2.Response(429, headers={"Retry-After": "1"}, content=b"busy")

        async with _Initial429RetryClient(
            server_name="remote",
            transport=httpx2.MockTransport(handler_5),
            sleep=record_sleep,
        ) as client:
            tool_body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mutate"}}).encode("utf-8")
            req = client.build_request("POST", "https://example.test/mcp", content=tool_body)
            resp = await client.send(req)
            assert resp.status_code == 429
            assert tool_attempts == 1

    asyncio.run(run())
