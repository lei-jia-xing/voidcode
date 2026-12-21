"""Old MCP calls and cleanup cannot dispatch through or retire replacements."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

import voidcode.plugins.mcp._session as session_module
import voidcode.plugins.mcp.mcp_manager as mcp_manager_module
from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp._runtime import _CallAttempt, _RunningMcpServer, _ServerKey
from voidcode.plugins.mcp.mcp_manager import ManagedMcpManager
from voidcode.plugins.mcp.types import McpCallError, McpCallStage

_KEY: _ServerKey = ("test-session", "demo")


class _Running(_RunningMcpServer):
    """Stand-in for `_RunningMcpServer` on the paths exercised here.

    The manager duck-types `session`/`session_context`/`transport_context`
    (fake sessions and exitable contexts), so the real `ClientSession` and
    `_OwnedAsyncContext` construction is bypassed; every other field the
    manager reads is populated exactly as the real class populates it.
    """

    def __init__(
        self,
        *,
        key: _ServerKey,
        session: object = None,
        session_context: object | None = None,
        transport_context: object | None = None,
        notification_token: str = "concurrency-token",
    ) -> None:
        self.key = key
        self.server_name = key[1]
        self.io_lock = asyncio.Lock()
        self.session = session
        self.process_id = None
        self.transport = None
        self.notification_token = notification_token
        self.surface_epochs = {"tools": 0, "prompts": 0}
        self.session_context = session_context
        self.transport_context = transport_context
        self.active_elicitation_bridge = None


def _fake_running(server_name="demo"):
    return _Running(
        key=("test-session", server_name),
        session=SimpleNamespace(),
        notification_token="concurrency-token",
    )


def _tool(name, schema):
    from mcp.types import Tool

    return Tool.model_validate({"name": name, "inputSchema": schema})


def _paged_manager(monkeypatch, session):
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    running = _Running(
        key=_KEY,
        session=session,
        notification_token="paged-token",
    )

    async def _install():
        manager._running_servers[_KEY] = running
        manager._set_server_state_owned(key=_KEY, status="running")

    manager._submit(_install())

    async def _ensure(**kwargs):
        _ = kwargs
        return running

    async def _terminate(running):
        _ = running
        return ()

    monkeypatch.setattr(manager, "_ensure_running_owned", _ensure)
    monkeypatch.setattr(manager, "_terminate_running_server_owned", _terminate)
    return manager


def setup_manager(monkeypatch):
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    old = _fake_running()
    replacement = _fake_running()

    async def _install():
        manager._running_servers[_KEY] = old
        manager._set_server_state_owned(key=_KEY, status="running")

    manager._submit(_install())
    terminated = []

    async def _record_terminate(running):
        terminated.append(running)

    monkeypatch.setattr(manager, "_terminate_running_server_owned", _record_terminate)
    return manager, old, replacement, terminated


def test_failed_old_call_does_not_stop_or_poison_a_replacement(monkeypatch):
    manager, old, replacement, terminated = setup_manager(monkeypatch)
    try:
        entered = Event()
        gate = asyncio.Event()

        async def fail_after_replacement():
            entered.set()
            await gate.wait()
            raise RuntimeError("old connection failed")

        def _old_call():
            return manager._submit(manager._call_sdk_owned(old, stage=McpCallStage.CALL, method="tools/call", operation=fail_after_replacement))

        async def _replace():
            manager._running_servers[_KEY] = replacement
            manager._set_server_state_owned(key=_KEY, status="running")

        async def _current():
            return manager._running_servers[_KEY]

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_old_call)
            assert entered.wait(timeout=5)
            manager._submit(_replace())
            manager._loop.call_soon_threadsafe(gate.set)
            with pytest.raises(ValueError, match="old connection failed"):
                future.result(timeout=5)
        assert terminated == []
        assert manager._submit(_current()) is replacement
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()


def test_queued_stale_call_is_not_sent(monkeypatch):
    manager, old, replacement, terminated = setup_manager(monkeypatch)
    try:

        async def _replace():
            manager._running_servers[_KEY] = replacement

        manager._submit(_replace())
        sent = []

        async def _send():
            sent.append(True)

        with pytest.raises(ValueError, match="request was not sent"):
            manager._submit(manager._call_sdk_owned(old, stage=McpCallStage.CALL, method="tools/call", operation=_send))
        assert sent == []
        assert terminated == []
    finally:
        manager.shutdown()


def test_cleanup_finishing_after_restart_preserves_new_running_state(monkeypatch):
    manager, old, replacement, _ = setup_manager(monkeypatch)
    try:

        async def restart_during_cleanup(running):
            assert running is old
            manager._running_servers[_KEY] = replacement
            manager._set_server_state_owned(key=_KEY, status="running")

        async def _current():
            return manager._running_servers[_KEY]

        monkeypatch.setattr(manager, "_terminate_running_server_owned", restart_during_cleanup)
        manager._submit(manager._stop_running_server_owned(_KEY, expected=old))
        assert manager._submit(_current()) is replacement
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        manager.shutdown()


def test_old_discovery_response_cannot_replace_new_connection_inventory(monkeypatch, tmp_path):
    from mcp.types import ListToolsResult, Tool

    manager, old, replacement, _ = setup_manager(monkeypatch)
    try:
        marker = object()

        async def _seed():
            manager._tool_descriptors_by_server[_KEY] = {"new": marker}

        manager._submit(_seed())

        async def _old_server(**kwargs):
            _ = kwargs
            return old

        async def old_response(*args, **kwargs):
            _ = args, kwargs
            manager._running_servers[_KEY] = replacement
            return ListToolsResult(tools=[Tool.model_validate({"name": "old", "inputSchema": {"type": "object"}})])

        monkeypatch.setattr(manager, "_ensure_running_owned", _old_server)
        old.session.list_tools = old_response
        with pytest.raises(McpCallError, match="connection was replaced"):
            manager._submit(
                manager._list_tools_for_server_owned(
                    server_name="demo",
                    workspace=tmp_path,
                    session_id=_KEY[0],
                    process_services=None,
                    attempt=_CallAttempt(),
                )
            )
        assert manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers["demo"].tools == (marker,)
        assert manager.descriptor_for(server_name="demo", tool_name="new", session_id=_KEY[0]) is marker
        assert manager.descriptor_for(server_name="demo", tool_name="old", session_id=_KEY[0]) is None
    finally:
        manager.shutdown()


def test_startup_preserves_control_exception_groups(monkeypatch, tmp_path):
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    try:
        interrupt = BaseExceptionGroup("interrupted startup", [KeyboardInterrupt()])

        async def interrupted_open(**kwargs):
            _ = kwargs
            raise interrupt

        monkeypatch.setattr(manager, "_open_session_owned", interrupted_open)
        with pytest.raises(BaseExceptionGroup) as caught:
            manager._submit(manager._ensure_running_owned(server_name="demo", workspace=tmp_path, session_id=_KEY[0], process_services=None))
        assert caught.value is interrupt
        assert manager.current_state().servers["demo"].status == "stopped"
    finally:
        manager.shutdown()


def test_discovery_reads_every_page_and_caches_complete_surface(monkeypatch, tmp_path):
    pages = {
        None: ([_tool("first", {"type": "object"})], "page-2"),
        "page-2": ([_tool("second", {"type": "object"})], None),
    }
    cursors = []

    class Session:
        async def list_tools(self, *, params=None):
            cursor = None if params is None else params.cursor
            cursors.append(cursor)
            tools, next_cursor = pages[cursor]
            return SimpleNamespace(tools=tools, next_cursor=next_cursor)

    manager = _paged_manager(monkeypatch, Session())
    try:
        tools = manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert [tool.tool_name for tool in tools] == ["first", "second"]
        assert [tool.tool_name for tool in manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers["demo"].tools] == [
            "first",
            "second",
        ]
        assert cursors == [None, "page-2"]
    finally:
        manager.shutdown()


def test_page_two_tool_is_schema_validated_before_dispatch(monkeypatch, tmp_path):
    calls = []

    class Session:
        async def list_tools(self, *, params=None):
            cursor = None if params is None else params.cursor
            if cursor is None:
                return SimpleNamespace(tools=[_tool("first", {"type": "object"})], next_cursor="page-2")
            return SimpleNamespace(
                tools=[
                    _tool(
                        "second",
                        {
                            "type": "object",
                            "properties": {"count": {"type": "integer"}},
                            "required": ["count"],
                            "additionalProperties": False,
                        },
                    )
                ],
                next_cursor=None,
            )

        async def call_tool(self, name, arguments, **kwargs):
            calls.append((name, dict(arguments), kwargs))
            raise AssertionError("invalid page-2 arguments must not reach the server")

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with pytest.raises(ValueError, match=r"MCP\[demo/second\]"):
            manager.call_tool(server_name="demo", tool_name="second", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert calls == []
    finally:
        manager.shutdown()


def test_unknown_tool_is_rejected_after_refresh(monkeypatch, tmp_path):
    calls = []

    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool("known", {"type": "object"})], next_cursor=None)

        async def call_tool(self, name, arguments, **kwargs):
            calls.append((name, dict(arguments), kwargs))
            raise AssertionError("undiscovered tool must not reach the server")

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with pytest.raises(ValueError, match="tool not discovered"):
            manager.call_tool(server_name="demo", tool_name="missing", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert calls == []
    finally:
        manager.shutdown()


def test_repeated_discovery_cursor_fails_visibly(monkeypatch, tmp_path):
    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool("loop", {"type": "object"})], next_cursor="again")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(ValueError, match="repeated cursor"):
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers == {}
    finally:
        manager.shutdown()


@pytest.mark.parametrize(("cap", "reason"), [("_MAX_DISCOVERY_METADATA_BYTES", "metadata exceeds"), ("_MAX_CURSOR_CHARS", "cursor exceeds")])
def test_invalid_first_tool_page_does_not_fetch_or_publish_more(monkeypatch, tmp_path, cap, reason):
    monkeypatch.setattr(session_module, cap, 1)
    cursors = []

    class Session:
        async def list_tools(self, *, params=None):
            cursors.append(params)
            return SimpleNamespace(tools=[_tool("first", {"type": "object"})], next_cursor="page-2")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match=reason) as caught:
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert cursors == [None]
        assert manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers == {}
    finally:
        manager.shutdown()


def test_discovery_page_cap_fails_visibly(monkeypatch, tmp_path):
    monkeypatch.setattr(session_module, "_MAX_DISCOVERY_PAGES", 2)

    class Session:
        def __init__(self):
            self.page = 0

        async def list_tools(self, *, params=None):
            _ = params
            self.page += 1
            return SimpleNamespace(tools=[_tool(f"tool-{self.page}", {"type": "object"})], next_cursor=f"page-{self.page}")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(ValueError, match="exceeded 2 pages"):
            manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert manager.cached_surface(workspace=tmp_path, session_id=_KEY[0]).servers == {}
    finally:
        manager.shutdown()


def test_raw_remote_tool_name_is_used_for_dispatch(monkeypatch, tmp_path):
    raw_name = "raw\nremote name"
    calls = []

    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool(raw_name, {"type": "object"})], next_cursor=None)

        async def call_tool(self, name, arguments, **kwargs):
            calls.append((name, dict(arguments), kwargs))
            return SimpleNamespace(content=[], structured_content=None, is_error=False)

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        result = manager.call_tool(server_name="demo", tool_name=raw_name, arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert result.content == []
        assert calls and calls[0][0] == raw_name
    finally:
        manager.shutdown()


def test_server_state_is_starting_until_initialize_completes(monkeypatch, tmp_path):
    entered = Event()
    release = Event()

    class Context:
        async def exit(self):
            return None

    class Session:
        async def initialize(self):
            entered.set()
            await asyncio.to_thread(release.wait)

    async def _open(**kwargs):
        _ = kwargs
        return Context(), Context(), Session(), None, None

    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    monkeypatch.setattr(manager, "_open_session_owned", _open)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                manager._submit,
                manager._ensure_running_owned(server_name="demo", workspace=tmp_path, session_id=_KEY[0], process_services=None),
            )
            assert entered.wait(timeout=5)
            assert manager.current_state().servers["demo"].status == "starting"
            release.set()
            future.result(timeout=5)
        assert manager.current_state().servers["demo"].status == "running"
    finally:
        release.set()
        manager.shutdown()


def test_shutdown_stops_other_servers_when_one_teardown_hangs(monkeypatch):
    monkeypatch.setattr(mcp_manager_module, "_SERVER_TEARDOWN_TIMEOUT_SECONDS", 0.05)
    started = []
    finished = []

    class Context:
        def __init__(self, label, hang):
            self.label = label
            self.hang = hang

        async def exit(self):
            started.append(self.label)
            if self.hang:
                await asyncio.Event().wait()
            finished.append(self.label)

    manager = ManagedMcpManager(_mcp_config({"servers": {"hang": {"command": ["unused"]}, "ok": {"command": ["unused"]}}}))
    manager._running_servers[("test-session", "hang")] = _Running(
        key=("test-session", "hang"),
        session_context=Context("hang-session", True),
        transport_context=Context("hang-transport", False),
        notification_token="concurrency-token",
    )
    manager._running_servers[("test-session", "ok")] = _Running(
        key=("test-session", "ok"),
        session_context=Context("ok-session", False),
        transport_context=Context("ok-transport", False),
        notification_token="concurrency-token",
    )
    manager._set_server_state_owned(key=("test-session", "hang"), status="running")
    manager._set_server_state_owned(key=("test-session", "ok"), status="running")

    manager.shutdown()

    state = manager.current_state()
    assert "ok-session" in finished
    assert "ok-transport" in finished
    assert state.servers["ok"].status == "stopped"
    assert state.servers["hang"].status == "failed"
    assert "timed out" in (state.servers["hang"].error or "")


def test_abort_cancels_in_flight_call_without_waiting_for_timeout(monkeypatch, tmp_path):
    started = Event()

    class Abort:
        cancelled = False
        reason = None

        def set_cancelled(self, value, *, reason=None):
            self.cancelled = value
            self.reason = reason

    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool("slow", {"type": "object"})], next_cursor=None)

        async def call_tool(self, name, arguments, **kwargs):
            _ = name, arguments, kwargs
            started.set()
            await asyncio.Event().wait()

    manager = _paged_manager(monkeypatch, Session())
    abort = Abort()
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                manager.call_tool,
                server_name="demo",
                tool_name="slow",
                arguments={},
                workspace=tmp_path,
                session_id=_KEY[0],
                abort_signal=abort,
            )
            assert started.wait(timeout=5)
            cancelled_at = time.monotonic()
            abort.cancelled = True
            with pytest.raises(McpCallError) as caught:
                future.result(timeout=2)
            assert time.monotonic() - cancelled_at < 2
        assert caught.value.boundary == "cancelled"
        assert caught.value.cancelled is True
        assert caught.value.request_may_have_started is True
        assert caught.value.timed_out is False
    finally:
        manager.shutdown()


def test_timeout_after_send_is_typed_in_flight(monkeypatch, tmp_path):
    from mcp.shared.exceptions import MCPError

    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool("slow", {"type": "object"})], next_cursor=None)

        async def call_tool(self, name, arguments, **kwargs):
            _ = name, arguments, kwargs
            raise MCPError(-32001, "request timed out")

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with pytest.raises(McpCallError) as caught:
            manager.call_tool(server_name="demo", tool_name="slow", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
        assert caught.value.timed_out is True
        assert caught.value.cancelled is False
    finally:
        manager.shutdown()


def test_invalid_post_send_result_is_typed_in_flight(monkeypatch, tmp_path):
    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(tools=[_tool("bad-result", {"type": "object"})], next_cursor=None)

        async def call_tool(self, name, arguments, **kwargs):
            _ = name, arguments, kwargs
            return SimpleNamespace(content=[], structured_content=object())

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with pytest.raises(McpCallError) as caught:
            manager.call_tool(server_name="demo", tool_name="bad-result", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
        assert caught.value.cancelled is False
    finally:
        manager.shutdown()


def test_pre_send_validation_failure_is_not_in_flight(monkeypatch, tmp_path):
    class Session:
        async def list_tools(self, *, params=None):
            _ = params
            return SimpleNamespace(
                tools=[_tool("needs", {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]})],
                next_cursor=None,
            )

    manager = _paged_manager(monkeypatch, Session())
    try:
        manager.list_tools(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        with pytest.raises(McpCallError) as caught:
            manager.call_tool(server_name="demo", tool_name="needs", arguments={}, workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "pre_send"
        assert caught.value.request_may_have_started is False
        assert caught.value.cancelled is False
    finally:
        manager.shutdown()


def test_managed_mcp_manager_starts_loop_lazily_and_closes_idempotently(tmp_path):
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    assert manager._loop is None and manager._loop_thread is None
    assert manager.current_state().mode == "managed"
    assert manager.cached_surface(workspace=tmp_path, session_id="s").servers == {}
    assert manager.descriptor_for(server_name="demo", tool_name="x", session_id="s") is None
    assert manager._loop is None and manager._loop_thread is None
    manager.shutdown()
    manager.shutdown()
    assert manager._loop is None and manager._loop_thread is None
