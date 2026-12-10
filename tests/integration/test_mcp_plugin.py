"""Exercise discovery and calls over a real SDK-owned stdio server."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from threading import Thread

import pytest

from tests.fixtures.mcp_processes import CoreMcpProcessServices
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import build_mcp_manager
from voidcode.plugins.mcp.types import McpBlobResourceContents, McpTextResourceContents


def _server_source(tmp_path: Path, *, expose_tool: bool = True) -> tuple[Path, Path]:
    source = tmp_path / "server.py"
    pid_file = tmp_path / "server.pid"
    source.write_text(
        "from pathlib import Path\nimport os\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('audit-test')\n"
        + ("@server.tool()\ndef echo(text: str) -> str:\n    return 'echo: ' + text\n" if expose_tool else "")
        + "server.run()\n",
        encoding="utf-8",
    )
    return source, pid_file


def _resource_server_source(tmp_path: Path, *, notifications: bool = False) -> tuple[Path, Path]:
    source = tmp_path / "resource_server.py"
    pid_file = tmp_path / "resource_server.pid"
    source.write_text(
        "from pathlib import Path\nimport os\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "from mcp.server.mcpserver import MCPServer, Context\n"
        "server = MCPServer('resource-test')\n"
        "@server.resource('test://text', name='text', title='Text', description='plain text', mime_type='text/plain')\n"
        "def text_resource() -> str:\n    return 'resource text'\n"
        "@server.resource('test://blob', name='blob', mime_type='application/octet-stream')\n"
        "def blob_resource() -> bytes:\n    return b'\\x00\\xff'\n"
        "@server.resource('test://pid', name='pid', mime_type='text/plain')\n"
        "def pid_resource() -> str:\n    return str(os.getpid())\n"
        "@server.resource('test://item/{item_id}', name='item', mime_type='text/plain')\n"
        "def item_resource(item_id: str) -> str:\n    return 'item:' + item_id\n"
        "@server.prompt('review', description='review a path')\n"
        "def review_prompt(path: str, tone: str = 'brief') -> str:\n    return f'review {path} in {tone} tone'\n"
        + (
            "@server.tool()\n"
            "async def change(ctx: Context) -> str:\n"
            "    server.add_tool(lambda: 'added tool', name='added')\n"
            "    server.prompt('added')(lambda: 'added prompt')\n"
            "    server.resource('test://added', name='added')(lambda: 'added resource')\n"
            "    await ctx.session.send_tool_list_changed()\n"
            "    await ctx.session.send_prompt_list_changed()\n"
            "    await ctx.session.send_resource_list_changed()\n"
            "    return 'changed'\n"
            if notifications
            else ""
        )
        + "server.run()\n",
        encoding="utf-8",
    )
    return source, pid_file


@pytest.mark.parametrize("expose_tool", [True, False])
def test_stdio_discovery_call_passive_inventory_and_shutdown(tmp_path: Path, expose_tool: bool) -> None:
    source, pid_file = _server_source(tmp_path, expose_tool=expose_tool)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        assert manager.cached_surface(workspace=tmp_path, session_id=processes.session_id).servers == {}
        tools = manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        assert [tool.tool_name for tool in tools] == (["echo"] if expose_tool else [])
        assert manager.cached_surface(workspace=tmp_path, session_id=processes.session_id).servers["demo"].tools == tools
        if expose_tool:
            result = manager.call_tool(
                server_name="demo",
                tool_name="echo",
                arguments={"text": "hello"},
                workspace=tmp_path,
                session_id=processes.session_id,
                process_services=processes,
            )
            assert result.is_error is False
            assert result.content[0]["text"] == "echo: hello"
    finally:
        manager.shutdown()
        processes.close()
    assert manager.current_state().servers["demo"].status == "stopped"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_stdio_resources_only_server_lists_and_reads_without_tools(tmp_path: Path) -> None:
    source, pid_file = _resource_server_source(tmp_path)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        assert manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes) == ()
        resources = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        assert [resource.uri for resource in resources] == ["test://text", "test://blob", "test://pid"]
        assert resources[0].title == "Text"
        text = manager.read_resource(
            server_name="demo", uri="test://text", workspace=tmp_path, session_id=processes.session_id, process_services=processes
        )
        blob = manager.read_resource(
            server_name="demo", uri="test://blob", workspace=tmp_path, session_id=processes.session_id, process_services=processes
        )
        text_content = text.contents[0]
        assert isinstance(text_content, McpTextResourceContents)
        assert text_content.text == "resource text"
        blob_content = blob.contents[0]
        assert isinstance(blob_content, McpBlobResourceContents)
        assert blob_content.blob == b"\x00\xff"
    finally:
        manager.shutdown()
        processes.close()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_stdio_prompts_templates_and_list_change_refresh(tmp_path: Path) -> None:
    source, _pid_file = _resource_server_source(tmp_path, notifications=True)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        templates = manager.list_resource_templates(
            server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes
        )
        assert [template.uri_template for template in templates] == ["test://item/{item_id}"]
        item = manager.read_resource(
            server_name="demo", uri="test://item/42", workspace=tmp_path, session_id=processes.session_id, process_services=processes
        )
        item_content = item.contents[0]
        assert isinstance(item_content, McpTextResourceContents)
        assert item_content.text == "item:42"

        prompts = manager.list_prompts(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        assert [prompt.name for prompt in prompts] == ["review"]
        rendered = manager.get_prompt(
            server_name="demo",
            prompt_name="review",
            arguments={"path": "README.md", "tone": "strict"},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert rendered.messages[0].content["text"] == "review README.md in strict tone"
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)

        changed = manager.call_tool(
            server_name="demo",
            tool_name="change",
            arguments={},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert changed.content[0]["text"] == "changed"

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            surface = manager.cached_surface(workspace=tmp_path, session_id=processes.session_id).servers.get("demo")
            if surface is None or surface.tools is None or surface.prompts is None:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("list-changed notifications did not invalidate manager caches")

        added = manager.call_tool(
            server_name="demo",
            tool_name="added",
            arguments={},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert added.content[0]["text"] == "added tool"
        added_prompt = manager.get_prompt(
            server_name="demo",
            prompt_name="added",
            arguments={},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert added_prompt.messages[0].content["text"] == "added prompt"
        resources = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        assert "test://added" in {resource.uri for resource in resources}
    finally:
        manager.shutdown()
        processes.close()


def test_stdio_resource_reads_are_session_scoped(tmp_path: Path) -> None:
    source, _pid_file = _resource_server_source(tmp_path)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    first = CoreMcpProcessServices(tmp_path / "spool-a", session_id="session-a")
    second = CoreMcpProcessServices(tmp_path / "spool-b", session_id="session-b")
    try:
        first_result = manager.read_resource(
            server_name="demo", uri="test://pid", workspace=tmp_path, session_id=first.session_id, process_services=first
        )
        second_result = manager.read_resource(
            server_name="demo", uri="test://pid", workspace=tmp_path, session_id=second.session_id, process_services=second
        )
        first_content = first_result.contents[0]
        second_content = second_result.contents[0]
        assert isinstance(first_content, McpTextResourceContents)
        assert isinstance(second_content, McpTextResourceContents)
        assert first_content.text != second_content.text
        assert (
            first.registry.list_background(owner=first.owner, session_id=first.session_id)[0].pid
            != second.registry.list_background(owner=second.owner, session_id=second.session_id)[0].pid
        )
    finally:
        manager.shutdown()
        first.close()
        second.close()


def test_stdio_sessions_use_independent_core_processes(tmp_path: Path) -> None:
    source, _pid_file = _server_source(tmp_path)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    first = CoreMcpProcessServices(tmp_path / "spool-a", session_id="session-a")
    second = CoreMcpProcessServices(tmp_path / "spool-b", session_id="session-b")
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=first.session_id, process_services=first)
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=second.session_id, process_services=second)
        first_handle = first.registry.list_background(owner=first.owner, session_id=first.session_id)[0]
        second_handle = second.registry.list_background(owner=second.owner, session_id=second.session_id)[0]
        assert first_handle.pid != second_handle.pid

        assert first.cancel_process(first_handle.process_id)
        result = manager.call_tool(
            server_name="demo",
            tool_name="echo",
            arguments={"text": "still alive"},
            workspace=tmp_path,
            session_id=second.session_id,
            process_services=second,
        )
        assert result.content[0]["text"] == "echo: still alive"
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()
        first.close()
        second.close()


def test_stdio_stderr_is_retained_in_the_core_spool(tmp_path: Path) -> None:
    source, _pid_file = _server_source(tmp_path)
    source.write_text("import sys\nsys.stderr.write('core-spool-trace\\n')\n" + source.read_text(encoding="utf-8"), encoding="utf-8")
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        handle = processes.registry.list_background(owner=processes.owner, session_id=processes.session_id)[0]
        assert "core-spool-trace" in Path(handle.stderr_path).read_text(encoding="utf-8")
    finally:
        manager.shutdown()
        processes.close()


def test_partial_stdio_initialization_failure_leaves_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp import ClientSession

    source, _pid_file = _server_source(tmp_path)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")

    async def fail_initialize(self, *args, **kwargs):
        _ = self, args, kwargs
        raise RuntimeError("initialize refused")

    monkeypatch.setattr(ClientSession, "initialize", fail_initialize)
    try:
        with pytest.raises(ValueError, match="initialize refused"):
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        assert all(not handle.running for handle in processes.registry.list_background(owner=processes.owner, session_id=processes.session_id))
    finally:
        manager.shutdown()
        processes.close()


def test_failed_server_start_keeps_an_inspectable_error(tmp_path: Path) -> None:
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [str(tmp_path / "missing-executable")]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        with pytest.raises(ValueError, match="failed to start server"):
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        state = manager.current_state().servers["demo"]
        assert state.status == "failed"
        assert "missing-executable" in (state.error or "")
        assert manager.cached_surface(workspace=tmp_path, session_id=processes.session_id).servers == {}
    finally:
        manager.shutdown()
        processes.close()


def test_unknown_server_discovery_is_a_visible_error(tmp_path: Path) -> None:
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, "-c", "pass"]}}}))
    try:
        with pytest.raises(ValueError, match="server not found in configuration"):
            manager.list_tools(server_name="missing", workspace=tmp_path, session_id="missing-session")
        state = manager.current_state().servers["missing"]
        assert state.status == "failed"
        assert "missing" in (state.error or "")
        assert manager.cached_surface(workspace=tmp_path, session_id="missing-session").servers == {}
    finally:
        manager.shutdown()


def test_mcp_order_lookup_completes_customer_task_through_core(tmp_path: Path) -> None:
    source = tmp_path / "support_server.py"
    pid_file = tmp_path / "support_server.pid"
    source.write_text(
        "from pathlib import Path\nimport os\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('support-test')\n"
        "@server.tool()\n"
        "def lookup_order(order_id: str) -> str:\n"
        "    if order_id != 'VC-204':\n"
        "        return 'unknown order: ' + order_id\n"
        "    return 'VC-204 is packed and waiting for carrier pickup; customer action: none.'\n"
        "server.run()\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = OpenAILoopbackServer(
        [
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "discover-call",
                            "type": "function",
                            "function": {"name": "mcp_discover", "arguments": "{}"},
                        }
                    ],
                },
                finish="tool_calls",
            ),
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "order-call",
                            "type": "function",
                            "function": {
                                "name": "mcp__demo__lookup_order",
                                "arguments": json.dumps({"order_id": "VC-204"}),
                            },
                        }
                    ],
                },
                finish="tool_calls",
            ),
            openai_response(
                message={
                    "role": "assistant",
                    "content": "Order VC-204 is packed and waiting for carrier pickup. No customer action is needed.",
                },
                finish="stop",
            ),
        ]
    )
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        config = {
            "model": {"model": "endpoint/test-model"},
            "policy": {"approval_mode": "yolo"},
            "providers": {"endpoint": {"api_key": "test-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": {
                **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
                "providers": {"enabled": True},
                "mcp": {"config": {"servers": {"demo": {"command": [sys.executable, str(source)]}}}},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            session_id = core.create_session().session_id
            result = core.run("Check order VC-204's status and tell me whether I need to do anything.", session_id=session_id)
            assert result.status == "completed"
            assert result.output == "Order VC-204 is packed and waiting for carrier pickup. No customer action is needed."
            tools = server.requests[1]["tools"]
            assert isinstance(tools, list)
            assert any(
                isinstance(tool, Mapping)
                and isinstance(function := tool.get("function"), Mapping)
                and function.get("name") == "mcp__demo__lookup_order"
                for tool in tools
            )
            assert "VC-204 is packed and waiting for carrier pickup; customer action: none." in json.dumps(server.requests[2]["messages"])
            inventory = core.invoke_command(session_id, "mcp", {}, expected_revision=core.revision_id)
            assert inventory.status == "ok"
            assert "lookup_order" in (inventory.output or "")
            old_pid = int(pid_file.read_text())
            reloaded = core.invoke_command(session_id, "reload", {}, expected_revision=core.revision_id)
            assert reloaded.status == "ok"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(old_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("MCP service survived generation retirement")
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


def test_admitted_mcp_resource_operations_reach_the_model(tmp_path: Path) -> None:
    source, _pid_file = _resource_server_source(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = OpenAILoopbackServer(
        [
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "list-call",
                            "type": "function",
                            "function": {"name": "mcp_list_resources", "arguments": json.dumps({"server": "demo"})},
                        }
                    ],
                },
                finish="tool_calls",
            ),
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "read-call",
                            "type": "function",
                            "function": {
                                "name": "mcp_read_resource",
                                "arguments": json.dumps({"server": "demo", "uri": "test://text"}),
                            },
                        }
                    ],
                },
                finish="tool_calls",
            ),
            openai_response(message={"role": "assistant", "content": "done"}, finish="stop"),
        ]
    )
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        config = {
            "model": {"model": "endpoint/test-model"},
            "policy": {"approval_mode": "yolo"},
            "providers": {"endpoint": {"api_key": "test-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": {
                **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
                "providers": {"enabled": True},
                "mcp": {"config": {"servers": {"demo": {"command": [sys.executable, str(source)]}}}},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            session_id = core.create_session().session_id
            assert core.run("list MCP resources and read test://text", session_id=session_id).status == "completed"
            assert any("test://text" in json.dumps(request["messages"]) for request in server.requests)
            assert any("resource text" in json.dumps(request["messages"]) for request in server.requests)
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


def test_connection_loss_preserves_failure_and_next_call_restarts(tmp_path: Path) -> None:
    source = tmp_path / "crashing_server.py"
    source.write_text(
        "import os\nfrom mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('crash-test')\n"
        "@server.tool()\ndef crash() -> str:\n    os._exit(7)\n"
        "@server.tool()\ndef echo(text: str) -> str:\n    return text\n"
        "server.run()\n",
        encoding="utf-8",
    )
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        with pytest.raises(ValueError):
            manager.call_tool(
                server_name="demo",
                tool_name="crash",
                arguments={},
                workspace=tmp_path,
                session_id=processes.session_id,
                process_services=processes,
            )
        state = manager.current_state().servers["demo"]
        assert state.status == "failed"
        assert state.error
        result = manager.call_tool(
            server_name="demo",
            tool_name="echo",
            arguments={"text": "restarted"},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert result.content[0]["text"] == "restarted"
        assert manager.current_state().servers["demo"].status == "running"
        assert manager.current_state().servers["demo"].error is None
    finally:
        manager.shutdown()
        processes.close()


def test_recoverable_rpc_error_keeps_connection_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp import ClientSession
    from mcp.shared.exceptions import MCPError

    source, pid_file = _server_source(tmp_path)
    source.write_text(
        source.read_text().replace(
            "server.run()",
            "@server.tool()\ndef bad() -> str:\n    return 'bad'\nserver.run()",
        ),
        encoding="utf-8",
    )
    original = ClientSession.call_tool

    async def fail_bad_call(self, name, *args, **kwargs):
        if name == "bad":
            raise MCPError(-32602, "invalid params")
        return await original(self, name, *args, **kwargs)

    monkeypatch.setattr(ClientSession, "call_tool", fail_bad_call)
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=processes.session_id, process_services=processes)
        pid = pid_file.read_text()
        with pytest.raises(ValueError, match="invalid params"):
            manager.call_tool(
                server_name="demo",
                tool_name="bad",
                arguments={},
                workspace=tmp_path,
                session_id=processes.session_id,
                process_services=processes,
            )
        assert manager.current_state().servers["demo"].status == "running"
        result = manager.call_tool(
            server_name="demo",
            tool_name="echo",
            arguments={"text": "still alive"},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert result.content[0]["text"] == "echo: still alive"
        assert pid_file.read_text() == pid
    finally:
        manager.shutdown()
        processes.close()


def test_sdk_resource_uris_are_projected_as_wire_json(tmp_path: Path) -> None:
    source, _ = _server_source(tmp_path, expose_tool=False)
    source.write_text(
        source.read_text().replace(
            "server.run()",
            """
from mcp.types import CallToolResult, EmbeddedResource, BlobResourceContents
@server.tool()
def blob() -> CallToolResult:
    return CallToolResult(content=[EmbeddedResource(type="resource", resource=BlobResourceContents(uri="custom://bytes", blob="YQ=="))])
server.run()
""",
        ),
        encoding="utf-8",
    )
    manager = build_mcp_manager(_mcp_config({"servers": {"demo": {"command": [sys.executable, str(source)]}}}))
    processes = CoreMcpProcessServices(tmp_path / "spool")
    try:
        result = manager.call_tool(
            server_name="demo",
            tool_name="blob",
            arguments={},
            workspace=tmp_path,
            session_id=processes.session_id,
            process_services=processes,
        )
        assert result.is_error is False
        assert result.content == [{"type": "resource", "resource": {"uri": "custom://bytes", "blob": "YQ=="}}]
        assert json.loads(json.dumps(result.content)) == result.content
    finally:
        manager.shutdown()
        processes.close()
