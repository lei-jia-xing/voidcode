"""MCP prompt discovery, argument validation, rendering, and bounds."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import GetPromptResult, ImageContent, InputRequiredResult, ListPromptsResult, Prompt, PromptMessage, TextContent

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import DisabledMcpManager, ManagedMcpManager
from voidcode.plugins.mcp.prompt_command import mcp_prompt_command
from voidcode.plugins.mcp.types import McpCallError, McpPromptMessage, McpPromptResult
from voidcode.sdk.commands import CommandInvocation
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ProcessServices

_KEY = ("prompt-session", "demo")


def _prompt(name: str = "review", **kwargs: object) -> Prompt:
    return Prompt.model_validate({"name": name, **kwargs})


def _manager(monkeypatch: pytest.MonkeyPatch, session: object) -> ManagedMcpManager:
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    running = SimpleNamespace(
        key=_KEY,
        server_name="demo",
        io_lock=asyncio.Lock(),
        session=session,
        process_id=None,
        transport=None,
        notification_token="prompt-token",
        surface_epochs={"tools": 0, "prompts": 0},
    )

    async def install() -> None:
        manager._running_servers[_KEY] = running  # ty: ignore[invalid-assignment]
        manager._set_server_state_owned(key=_KEY, status="running")

    async def ensure(**_kwargs: object) -> object:
        return running

    async def terminate(_running: object) -> tuple[()]:
        return ()

    manager._submit(install())
    monkeypatch.setattr(manager, "_ensure_running_owned", ensure)
    monkeypatch.setattr(manager, "_terminate_running_server_owned", terminate)
    return manager


def test_list_prompts_reads_all_pages_and_caches_for_get(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cursors: list[str | None] = []
    get_calls: list[tuple[str, dict[str, str]]] = []

    class Session:
        async def list_prompts(self, *, params=None):
            cursor = None if params is None else params.cursor
            cursors.append(cursor)
            if cursor is None:
                return ListPromptsResult(
                    prompts=[_prompt("review", arguments=[{"name": "path", "required": True}])],
                    next_cursor="opaque-page-2",
                )
            return ListPromptsResult(prompts=[_prompt("summarize", arguments=[])])

        async def get_prompt(self, name, arguments, **kwargs):
            get_calls.append((name, dict(arguments)))
            return GetPromptResult(messages=[PromptMessage(role="user", content=TextContent(text="reviewed"))])

    manager = _manager(monkeypatch, Session())
    try:
        prompts = manager.list_prompts(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert cursors == [None, "opaque-page-2"]
        assert [prompt.name for prompt in prompts] == ["review", "summarize"]
        assert prompts[0].arguments is not None and prompts[0].arguments[0].required is True
        assert prompts[1].arguments == ()
        result = manager.get_prompt(
            server_name="demo",
            prompt_name="review",
            arguments={"path": "README.md"},
            workspace=tmp_path,
            session_id=_KEY[0],
        )
        assert result.messages[0].content["text"] == "reviewed"
        assert get_calls == [("review", {"path": "README.md"})]
        assert cursors == [None, "opaque-page-2"]
    finally:
        manager.shutdown()


@pytest.mark.parametrize("name", ["a" * 257, "line\nbreak"])
def test_discovery_rejects_prompt_argument_names_that_cannot_be_sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    class Session:
        async def list_prompts(self, *, params=None):
            return ListPromptsResult(prompts=[_prompt("review", arguments=[{"name": name, "required": True}])])

    manager = _manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="prompt argument name") as caught:
            manager.list_prompts(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers == {}
    finally:
        manager.shutdown()


@pytest.mark.parametrize("arguments", [{}, {"unknown": "x"}, {"path": 1}, {"path": None}])
def test_get_prompt_validates_required_unknown_and_string_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: dict[str, object]
) -> None:
    calls: list[object] = []

    class Session:
        async def list_prompts(self, *, params=None):
            return ListPromptsResult(prompts=[_prompt("review", arguments=[{"name": "path", "required": True}])])

        async def get_prompt(self, name, arguments, **kwargs):
            calls.append((name, arguments))
            return GetPromptResult(messages=[])

    manager = _manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError) as caught:
            manager.get_prompt(
                server_name="demo",
                prompt_name="review",
                arguments=arguments,  # ty: ignore[invalid-argument-type]
                workspace=tmp_path,
                session_id=_KEY[0],
            )
        assert caught.value.boundary == "pre_send"
        assert calls == []
    finally:
        manager.shutdown()


def test_get_prompt_input_required_is_visible_without_teardown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def list_prompts(self, *, params=None):
            return ListPromptsResult(prompts=[_prompt("review")])

        async def get_prompt(self, name, arguments, **kwargs):
            return InputRequiredResult.model_validate({"resultType": "input_required", "requestState": "need-input"})

    manager = _manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="unsupported client input") as caught:
            manager.get_prompt(server_name="demo", prompt_name="review", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()


def test_prompt_result_preserves_role_and_content_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    image = base64.b64encode(b"not-an-image").decode()

    class Session:
        async def list_prompts(self, *, params=None):
            return ListPromptsResult(prompts=[_prompt("mixed")])

        async def get_prompt(self, name, arguments, **kwargs):
            return GetPromptResult(
                description="mixed prompt",
                messages=[
                    PromptMessage(role="user", content=TextContent(text="first")),
                    PromptMessage(role="assistant", content=ImageContent(data=image, mime_type="image/png")),
                    PromptMessage(role="user", content=TextContent(text="last")),
                ],
            )

    manager = _manager(monkeypatch, Session())
    try:
        result = manager.get_prompt(server_name="demo", prompt_name="mixed", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert [message.role for message in result.messages] == ["user", "assistant", "user"]
        assert result.messages[0].content["text"] == "first"
        assert result.messages[1].content["type"] == "image"
        assert result.messages[2].content["text"] == "last"
    finally:
        manager.shutdown()


class CommandServices(FakeServices):
    """In-memory plugin services retaining continuations and spilled artifacts."""


class PromptManager(DisabledMcpManager):
    def get_prompt(
        self,
        *,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpPromptResult:
        _ = server_name, prompt_name, arguments, workspace, session_id, process_services, abort_signal
        return McpPromptResult(description=None, messages=(McpPromptMessage(role="user", content={"type": "text", "text": "rendered"}),))


def test_prompt_command_enqueues_rendered_user_message(tmp_path: Path) -> None:
    services = CommandServices()
    context = ToolContext(workspace=tmp_path, session_id="s", run_id="r", invocation_id="i", revision_id="v", actor="client")
    result = mcp_prompt_command(PromptManager()).invoke(
        CommandInvocation(context=context, name="mcp.prompt", arguments={"server": "demo", "prompt": "review"}),
        services,
    )
    assert result.status == "ok"
    assert services.staged_continuations[0][2] == "user"
    text = services.staged_continuations[0][0]["text"]
    assert isinstance(text, str)
    assert "rendered" in text
    assert "artifact://" in text
