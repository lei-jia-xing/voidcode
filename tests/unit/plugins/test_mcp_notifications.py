"""MCP list-changed notifications invalidate only the exact session surface."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import ListToolsResult, PromptListChangedNotification, ResourceListChangedNotification, Tool, ToolListChangedNotification

from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import ManagedMcpManager
from voidcode.plugins.mcp.types import McpCallError, McpPromptDescriptor, McpToolDescriptor

_KEY_A = ("session-a", "demo")
_KEY_B = ("session-b", "demo")


def _tool(name: str, schema: dict[str, object] | None = None) -> Tool:
    return Tool.model_validate({"name": name, "inputSchema": schema or {"type": "object"}})


def _descriptor(name: str) -> McpToolDescriptor:
    return McpToolDescriptor(server_name="demo", tool_name=name, description="", input_schema={"type": "object"})


class _Running:
    """Typed stand-in for `_RunningMcpServer` on the exercised notification paths."""

    def __init__(self, key: tuple[str, str], token: str, session: object | None = None) -> None:
        self.key = key
        self.server_name = key[1]
        self.io_lock = asyncio.Lock()
        self.session: object = session if session is not None else SimpleNamespace()
        self.process_id: str | None = None
        self.transport: object | None = None
        self.notification_token = token
        self.surface_epochs: dict[str, int] = {"tools": 0, "prompts": 0}
        self.transport_context: object | None = None
        self.session_context: object | None = None
        self.active_elicitation_bridge: object | None = None


def _running(key: tuple[str, str], token: str, session: object | None = None) -> _Running:
    return _Running(key, token, session)


def _manager(monkeypatch: pytest.MonkeyPatch, session: object, *, token: str = "token-a") -> tuple[ManagedMcpManager, _Running]:
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    running = _running(_KEY_A, token, session)

    async def install() -> None:
        manager._running_servers[_KEY_A] = running  # ty: ignore[invalid-assignment]

    async def ensure(**_kwargs: object) -> object:
        return running

    async def terminate(_running: object) -> tuple[()]:
        return ()

    manager._submit(install())
    monkeypatch.setattr(manager, "_ensure_running_owned", ensure)
    monkeypatch.setattr(manager, "_terminate_running_server_owned", terminate)
    return manager, running


def test_tool_notification_invalidates_only_exact_session(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, running = _manager(monkeypatch, SimpleNamespace())
    other = _running(_KEY_B, "token-b")

    async def install_other() -> None:
        manager._running_servers[_KEY_B] = other  # ty: ignore[invalid-assignment]
        manager._tool_descriptors_by_server[_KEY_A] = {"a": _descriptor("a")}
        manager._tool_descriptors_by_server[_KEY_B] = {"b": _descriptor("b")}
        manager._prompt_descriptors_by_server[_KEY_A] = {"p": McpPromptDescriptor(server_name="demo", name="p")}

    manager._submit(install_other())
    try:
        manager._submit(
            manager._handle_session_message_owned(
                ToolListChangedNotification.model_validate({"method": "notifications/tools/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
        )
        assert running.surface_epochs["tools"] == 1
        assert running.surface_epochs["prompts"] == 0
        assert _KEY_A not in manager._tool_descriptors_by_server
        assert manager._tool_descriptors_by_server[_KEY_B] == {"b": manager._tool_descriptors_by_server[_KEY_B]["b"]}
        assert _KEY_A in manager._prompt_descriptors_by_server
        assert other.surface_epochs["tools"] == 0
        assert _KEY_A in manager._invalidated_tool_surfaces
    finally:
        manager.shutdown()


def test_prompt_and_resource_notifications_have_distinct_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, running = _manager(monkeypatch, SimpleNamespace())

    async def seed() -> None:
        manager._tool_descriptors_by_server[_KEY_A] = {"a": _descriptor("a")}
        manager._prompt_descriptors_by_server[_KEY_A] = {"p": McpPromptDescriptor(server_name="demo", name="p")}

    manager._submit(seed())
    try:
        manager._submit(
            manager._handle_session_message_owned(
                PromptListChangedNotification.model_validate({"method": "notifications/prompts/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
        )
        assert running.surface_epochs["prompts"] == 1
        assert _KEY_A not in manager._prompt_descriptors_by_server
        assert _KEY_A in manager._tool_descriptors_by_server
        manager._submit(
            manager._handle_session_message_owned(
                ResourceListChangedNotification.model_validate({"method": "notifications/resources/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
        )
        assert running.surface_epochs == {"tools": 0, "prompts": 1}
    finally:
        manager.shutdown()


def test_old_connection_notification_cannot_touch_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, old = _manager(monkeypatch, SimpleNamespace(), token="old-token")
    replacement = _running(_KEY_A, "new-token")

    async def replace() -> None:
        manager._running_servers[_KEY_A] = replacement  # ty: ignore[invalid-assignment]
        manager._tool_descriptors_by_server[_KEY_A] = {"new": _descriptor("new")}

    manager._submit(replace())
    try:
        manager._submit(
            manager._handle_session_message_owned(
                ToolListChangedNotification.model_validate({"method": "notifications/tools/list_changed"}),
                key=_KEY_A,
                notification_token="old-token",
            )
        )
        assert old.surface_epochs["tools"] == 0
        assert replacement.surface_epochs["tools"] == 0
        assert manager._tool_descriptors_by_server[_KEY_A] == {"new": manager._tool_descriptors_by_server[_KEY_A]["new"]}
    finally:
        manager.shutdown()


def test_notification_during_discovery_prevents_stale_cache_commit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def list_tools(self, *, params=None):
            await manager._handle_session_message_owned(
                ToolListChangedNotification.model_validate({"method": "notifications/tools/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
            return ListToolsResult(tools=[_tool("stale")])

    manager, running = _manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="tools changed during discovery"):
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY_A[0])
        assert running.surface_epochs["tools"] == 1
        assert _KEY_A not in manager._tool_descriptors_by_server
    finally:
        manager.shutdown()


def test_notification_before_send_forces_rediscovery_and_revalidation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    list_calls = 0
    call_calls = 0

    class Session:
        async def list_tools(self, *, params=None):
            nonlocal list_calls
            list_calls += 1
            schema: dict[str, object] = (
                {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
                if list_calls == 1
                else {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
            )
            return ListToolsResult(tools=[_tool("changing", schema)])

        async def call_tool(self, name, arguments, **kwargs):
            nonlocal call_calls
            call_calls += 1
            return SimpleNamespace(content=[], structured_content=None, is_error=False)

    manager, _running = _manager(monkeypatch, Session())
    original = manager._call_sdk_owned

    async def raced(*args, **kwargs):
        if kwargs.get("method") == "tools/call":
            await manager._handle_session_message_owned(
                ToolListChangedNotification.model_validate({"method": "notifications/tools/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager, "_call_sdk_owned", raced)
    try:
        with pytest.raises(McpCallError) as caught:
            manager.call_tool(
                server_name="demo",
                tool_name="changing",
                arguments={"value": "old-shape"},
                workspace=tmp_path,
                session_id=_KEY_A[0],
            )
        assert caught.value.boundary == "pre_send"
        assert list_calls == 2
        assert call_calls == 0
    finally:
        manager.shutdown()


def test_shutdown_notification_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, running = _manager(monkeypatch, SimpleNamespace())

    async def seed() -> None:
        manager._tool_descriptors_by_server[_KEY_A] = {"a": _descriptor("a")}
        manager._shutdown_called = True

    manager._submit(seed())
    try:
        manager._submit(
            manager._handle_session_message_owned(
                ToolListChangedNotification.model_validate({"method": "notifications/tools/list_changed"}),
                key=_KEY_A,
                notification_token="token-a",
            )
        )
        assert running.surface_epochs["tools"] == 0
        assert _KEY_A in manager._tool_descriptors_by_server
    finally:

        async def reset_shutdown_flag() -> None:
            manager._shutdown_called = False

        manager._submit(reset_shutdown_flag())
        manager.shutdown()
