"""MCP runtime plumbing: the owned event loop, SDK contexts, and connection teardown.

This module is composed into the `ManagedMcpManager` facade. It holds the
serve/submit primitives and the per-server connection lifecycle, but no
startup, discovery, dispatch, or snapshot policy.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import httpx2
from mcp import ClientSession
from mcp.client import IncomingMessage
from mcp.shared.exceptions import MCPError
from mcp.types import PromptListChangedNotification, ResourceListChangedNotification, ToolListChangedNotification

from .types import (
    McpCachedServerSurface,
    McpCachedSurface,
    McpCallStage,
    McpConfigState,
    McpManagerState,
    McpPromptDescriptor,
    McpResourceDescriptor,
    McpResourceTemplateDescriptor,
    McpServerRuntimeState,
    McpServerStatus,
    McpToolDescriptor,
)

if TYPE_CHECKING:
    from mcp import types as mcp_types

    from voidcode.sdk.services import ProcessServices, ServiceProcessTransport

    from ._elicitation import ElicitationBridge
    from ._shutdown import _ShutdownSnapshot

logger = logging.getLogger(__name__)
_MCP_REQUEST_TIMEOUT_CODES = frozenset({-32001, 408})
#: The SDK's CONNECTION_CLOSED JSON-RPC error code (mcp_types.CONNECTION_CLOSED).
#: The streamable-http transport resolves an in-flight request with this error
#: when the underlying connection dies (e.g. the connect POST failed), which is
#: how an unreachable endpoint surfaces through ``ClientSession.initialize``.
_MCP_CONNECTION_CLOSED_CODE = -32000

_T = TypeVar("_T")

type _ServerKey = tuple[str, str]
type _SurfaceKind = Literal["tools", "prompts"]


class _SurfaceChanged(RuntimeError):
    """A list-changed notification invalidated a descriptor before send."""


def _flatten_exception_group(exc: BaseExceptionGroup) -> BaseException:
    """Select the first leaf for diagnostics; callers preserve control exceptions."""
    leaf: BaseException = exc
    while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
        leaf = leaf.exceptions[0]
    return leaf


def _is_connection_error(exc: BaseException) -> bool:
    """True for errors indicating the remote endpoint could not be reached.

    A dead remote-http endpoint surfaces either as an ``httpx2.ConnectError``
    (or ``httpx2.ConnectTimeout``) wrapped in an exception group, or -
    when the transport teardown resolves the in-flight initialize request - as
    an ``MCPError`` carrying the SDK's CONNECTION_CLOSED code.
    """
    if isinstance(exc, httpx2.ConnectError | httpx2.ConnectTimeout):
        return True
    if isinstance(exc, MCPError):
        return exc.code == _MCP_CONNECTION_CLOSED_CODE
    return False


def _is_connection_dropped(exc: BaseException) -> bool:
    """True when an operation failed because the transport or stdio process dropped."""
    if isinstance(exc, BaseExceptionGroup):
        exc = _flatten_exception_group(exc)
    if _is_connection_error(exc):
        return True
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, EOFError)):
        return True
    if isinstance(exc, ValueError):
        message = str(exc)
        if "service process" in message and "has exited" in message:
            return True
    return False


def _is_discovery_connection_closed(exc: BaseException) -> bool:
    """True when a read-only call failed because the connection was dropped."""
    return _is_connection_dropped(exc)


class _OwnedAsyncContext:
    """One SDK context whose enter and exit both run in a single dedicated loop task.

    The SDK transports require same-task exit (anyio cancel scopes), and the
    parked task absorbs scope cancellations from a collapsing transport, so
    SDK calls made from other tasks observe the real transport error instead
    of a cancellation.
    """

    def __init__(self, context: AbstractAsyncContextManager[Any]) -> None:
        self._context = context
        self._entered_event = asyncio.Event()
        self._exit_requested = asyncio.Event()
        self._exited_event = asyncio.Event()
        self._entered_ok = False
        self._task: asyncio.Task[None] | None = None
        self._value: Any = None
        self._enter_error: BaseException | None = None
        self._exit_error: BaseException | None = None
        self._exit_result: Any = None

    @property
    def entered(self) -> bool:
        return self._entered_ok

    async def enter(self) -> Any:
        self._task = asyncio.create_task(self._run())
        await self._entered_event.wait()
        if self._enter_error is not None:
            with suppress(BaseException):
                await self._task
            self._task = None
            raise self._enter_error
        return self._value

    async def _run(self) -> None:
        try:
            value = await self._context.__aenter__()
        except BaseException as exc:
            self._enter_error = exc
            self._entered_event.set()
            return
        self._value = value
        self._entered_ok = True
        self._entered_event.set()
        try:
            # Parked mid-context until teardown. A collapsing transport may
            # cancel this wait; the exit below still runs in this same task.
            await self._exit_requested.wait()
        finally:
            try:
                self._exit_result = await self._context.__aexit__(None, None, None)
            except BaseException as exc:
                self._exit_error = exc
            finally:
                self._exited_event.set()

    async def exit(self) -> Any:
        if not self._entered_ok:
            return None
        self._exit_requested.set()
        await self._exited_event.wait()
        task = self._task
        self._task = None
        if task is not None:
            with suppress(BaseException):
                await task
        exit_result = self._exit_result
        exit_error = self._exit_error
        self._value = None
        self._exit_result = None
        if exit_error is not None:
            raise exit_error
        return exit_result


class _RunningMcpServer:
    """One SDK session and its context-manager handles, owned by the manager's loop."""

    def __init__(
        self,
        *,
        key: _ServerKey,
        transport_context: _OwnedAsyncContext,
        session_context: _OwnedAsyncContext,
        session: ClientSession,
        process_id: str | None,
        transport: ServiceProcessTransport | None,
        notification_token: str,
    ) -> None:
        self.key = key
        self.server_name = key[1]
        self.transport_context = transport_context
        self.session_context = session_context
        self.session = session
        self.process_id = process_id
        self.transport = transport
        self.notification_token = notification_token
        self.surface_epochs: dict[_SurfaceKind, int] = {"tools": 0, "prompts": 0}
        # The Python SDK ClientSession is shared per configured server process.
        # Serialize list/read/call operations per server so concurrent loop tasks
        # do not interleave mutable SDK session state.
        self.io_lock = asyncio.Lock()
        self.active_elicitation_bridge: ElicitationBridge | None = None


class _CallAttempt:
    """Thread-safe marker for whether an SDK operation may have reached the server."""

    def __init__(self) -> None:
        self._started = threading.Event()

    @property
    def request_may_have_started(self) -> bool:
        return self._started.is_set()

    def mark_request_started(self) -> None:
        self._started.set()


class _ManagerState:
    """Shared manager state and cross-mixin contracts.

    The facade supplies these at runtime; declaring them on one base keeps each
    responsibility module independently type-checkable.
    """

    _configuration: McpConfigState
    _running_servers: dict[_ServerKey, _RunningMcpServer]
    _server_states: dict[str, McpServerRuntimeState]
    _request_timeout_seconds: float
    _tool_descriptors_by_server: dict[_ServerKey, dict[str, McpToolDescriptor]]
    _prompt_descriptors_by_server: dict[_ServerKey, dict[str, McpPromptDescriptor]]
    _invalidated_tool_surfaces: set[_ServerKey]
    _invalidated_prompt_surfaces: set[_ServerKey]
    _startup_lock: asyncio.Lock
    _shutdown_called: bool
    _shutdown_snapshot: _ShutdownSnapshot | None
    _loop_lock: threading.Lock
    _loop: asyncio.AbstractEventLoop | None
    _loop_thread: threading.Thread | None
    _bridge_lock: threading.Lock
    _elicitation_bridges_by_id: dict[str, ElicitationBridge]
    _claimed_elicitation_ids: set[str]

    if TYPE_CHECKING:

        async def _handle_elicitation_owned(
            self,
            params: mcp_types.ElicitRequestParams,
            *,
            key: _ServerKey,
            notification_token: str,
        ) -> mcp_types.ElicitResult | mcp_types.ErrorData: ...

        def _set_server_state_owned(self, *, key: _ServerKey, status: McpServerStatus, error: str | None = None) -> None: ...

        def _message_for_exception(self, exc: BaseException, *, fallback: str) -> str: ...

        def _is_timeout_error(self, exc: BaseException) -> bool: ...

        async def _close_partial_server_owned(
            self,
            *,
            session_context: _OwnedAsyncContext | None,
            transport_context: _OwnedAsyncContext | None,
            process_id: str | None,
            process_services: ProcessServices | None,
        ) -> None: ...

        async def _stop_running_server_owned(
            self,
            key: _ServerKey,
            *,
            expected: _RunningMcpServer | None = None,
            timeout: float | None = None,
            process_services: ProcessServices | None = None,
        ) -> None: ...

        async def _ensure_running_owned(
            self, *, server_name: str, workspace: Path, session_id: str, process_services: ProcessServices | None
        ) -> _RunningMcpServer: ...

        async def _list_tools_for_server_owned(
            self,
            *,
            server_name: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None,
            attempt: _CallAttempt,
        ) -> tuple[McpToolDescriptor, ...]: ...

        async def _handle_session_message_owned(self, message: IncomingMessage, *, key: _ServerKey, notification_token: str) -> None: ...

        async def _list_resources_for_server_owned(
            self,
            *,
            server_name: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None,
            attempt: _CallAttempt,
        ) -> tuple[McpResourceDescriptor, ...]: ...

        async def _list_resource_templates_for_server_owned(
            self,
            *,
            server_name: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None,
            attempt: _CallAttempt,
        ) -> tuple[McpResourceTemplateDescriptor, ...]: ...

        async def _list_prompts_for_server_owned(
            self,
            *,
            server_name: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None,
            attempt: _CallAttempt,
        ) -> tuple[McpPromptDescriptor, ...]: ...

        async def _call_sdk_owned(
            self,
            running: _RunningMcpServer,
            *,
            stage: McpCallStage,
            method: str,
            operation: Callable[[], Coroutine[Any, Any, _T]],
            suppress_failure_event_when: Callable[[Exception], bool] | None = None,
            attempt: _CallAttempt | None = None,
            process_services: ProcessServices | None = None,
            pre_send_guard: Callable[[], None] | None = None,
        ) -> _T: ...

        def _teardown_timeout_seconds(self) -> float: ...

        def _ensure_loop(self) -> asyncio.AbstractEventLoop: ...

        def _snapshot_owned(self, surfaces: dict[_ServerKey, Any]) -> _ShutdownSnapshot: ...


class _ServerRuntimeMixin(_ManagerState):
    """Serve the manager loop and own connection replacement/teardown."""

    def _serve_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        if loop is not None:
            return loop
        with self._loop_lock:
            if self._shutdown_called:
                raise RuntimeError("MCP manager is shut down")
            if self._loop is None:
                created = asyncio.new_event_loop()
                thread = threading.Thread(target=self._serve_loop, args=(created,), name="mcp-loop", daemon=True)
                self._loop = created
                self._loop_thread = thread
                thread.start()
            return self._loop

    def _submit(self, coro: Coroutine[Any, Any, _T]) -> _T:
        """Run one coroutine on the owned loop and return its result (sync callers only)."""
        return asyncio.run_coroutine_threadsafe(coro, self._ensure_loop()).result()

    def _passive(self, make_coro: Callable[[], Coroutine[Any, Any, _T]], project: Callable[[_ShutdownSnapshot], _T]) -> _T:
        """Serve a passive state read without starting a loop thread before first use."""
        snapshot = self._shutdown_snapshot
        if snapshot is not None:
            return project(snapshot)
        with self._loop_lock:
            if self._loop is None:
                return project(self._snapshot_owned({}))
        try:
            return self._submit(make_coro())
        except RuntimeError:
            snapshot = self._shutdown_snapshot
            if snapshot is None:
                raise
            return project(snapshot)

    async def _current_state_owned(self) -> McpManagerState:
        return McpManagerState(
            mode="managed",
            configuration=self._configuration,
            servers=dict(self._server_states),
        )

    async def _handle_session_message_owned(self, message: IncomingMessage, *, key: _ServerKey, notification_token: str) -> None:
        """Invalidate synchronously; never perform SDK I/O inside the receive callback."""
        if self._shutdown_called or isinstance(message, Exception):
            return
        if isinstance(message, ToolListChangedNotification):
            kind: _SurfaceKind = "tools"
        elif isinstance(message, PromptListChangedNotification):
            kind = "prompts"
        elif isinstance(message, ResourceListChangedNotification):
            return
        else:
            return
        running = self._running_servers.get(key)
        if running is None or running.notification_token != notification_token:
            return
        running.surface_epochs[kind] += 1
        if kind == "tools":
            self._tool_descriptors_by_server.pop(key, None)
            self._invalidated_tool_surfaces.add(key)
        else:
            self._prompt_descriptors_by_server.pop(key, None)
            self._invalidated_prompt_surfaces.add(key)

    async def _cached_surface_owned(self, *, workspace: Path, session_id: str) -> McpCachedSurface:
        _ = workspace
        servers: dict[str, McpCachedServerSurface] = {}
        for server_name in self._configuration.servers:
            key = (session_id, server_name)
            tools = self._tool_descriptors_by_server.get(key)
            prompts = self._prompt_descriptors_by_server.get(key)
            if key in self._invalidated_tool_surfaces:
                tools = None
            if key in self._invalidated_prompt_surfaces:
                prompts = None
            if tools is not None or prompts is not None or key in self._invalidated_tool_surfaces or key in self._invalidated_prompt_surfaces:
                servers[server_name] = McpCachedServerSurface(
                    tools=None if tools is None else tuple(tools.values()),
                    prompts=None if prompts is None else tuple(prompts.values()),
                )
        return McpCachedSurface(servers=servers)

    async def _descriptor_for_owned(self, *, server_name: str, tool_name: str, session_id: str) -> McpToolDescriptor | None:
        return self._tool_descriptors_by_server.get((session_id, server_name), {}).get(tool_name)

    def _set_server_state_owned(self, *, key: _ServerKey, status: McpServerStatus, error: str | None = None) -> None:
        server_name = key[1]
        another_running = any(candidate[1] == server_name for candidate in self._running_servers)
        if status != "running" and another_running:
            self._server_states[server_name] = McpServerRuntimeState(status="running")
            return
        self._server_states[server_name] = McpServerRuntimeState(status=status, error=error)

    def _message_for_exception(self, exc: BaseException, *, fallback: str) -> str:
        if self._is_timeout_error(exc):
            return f"MCP server timed out after {self._request_timeout_seconds:.1f}s. The server may be unresponsive."
        if isinstance(exc, MCPError):
            return f"MCP server error: {exc}"
        return f"{fallback}: {exc}"

    @staticmethod
    def _is_timeout_error(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        if isinstance(exc, MCPError):
            return exc.code in _MCP_REQUEST_TIMEOUT_CODES
        return False

    @staticmethod
    async def _close_partial_server_owned(
        *,
        session_context: _OwnedAsyncContext | None,
        transport_context: _OwnedAsyncContext | None,
        process_id: str | None,
        process_services: ProcessServices | None,
    ) -> None:
        if session_context is not None:
            with suppress(BaseException):
                await session_context.exit()
        if transport_context is not None:
            with suppress(BaseException):
                await transport_context.exit()
        if process_id is not None and process_services is not None:
            with suppress(BaseException):
                process_services.cancel_process(process_id)

    async def _stop_running_server_owned(
        self,
        key: _ServerKey,
        *,
        expected: _RunningMcpServer | None = None,
        timeout: float | None = None,
        process_services: ProcessServices | None = None,
    ) -> None:
        running = self._running_servers.get(key)
        if running is None or (expected is not None and running is not expected):
            return
        self._tool_descriptors_by_server.pop(key, None)
        self._prompt_descriptors_by_server.pop(key, None)
        self._invalidated_tool_surfaces.add(key)
        self._invalidated_prompt_surfaces.add(key)
        self._running_servers.pop(key)
        running.active_elicitation_bridge = None
        try:
            if timeout is None:
                errors = await self._terminate_running_server_owned(running)
            else:
                errors = await asyncio.wait_for(self._terminate_running_server_owned(running), timeout)
        except TimeoutError:
            errors = (f"teardown timed out after {timeout or 0.0:.1f}s",)
            if running.transport is not None:
                with suppress(BaseException):
                    running.transport.close()
        except Exception as exc:
            errors = (f"teardown failed: {type(exc).__name__}: {exc}",)
            if running.transport is not None:
                with suppress(BaseException):
                    running.transport.close()
        if running.process_id is not None and process_services is not None:
            try:
                process_services.cancel_process(running.process_id)
            except Exception as exc:
                errors = (*errors, f"process stop failed: {type(exc).__name__}: {exc}")
        running.transport = None
        if errors:
            message = f"MCP[{key[1]}]: {'; '.join(errors)}"
            logger.warning("%s", message)
            if key not in self._running_servers:
                self._set_server_state_owned(key=key, status="failed", error=message)
        elif key not in self._running_servers:
            self._set_server_state_owned(key=key, status="stopped")

    @staticmethod
    async def _terminate_running_server_owned(running: _RunningMcpServer) -> tuple[str, ...]:
        errors: list[str] = []
        for label, context in (("session", running.session_context), ("transport", running.transport_context)):
            try:
                await context.exit()
            except asyncio.CancelledError:
                raise
            except KeyboardInterrupt, SystemExit:
                raise
            except BaseException as exc:
                errors.append(f"{label} teardown failed: {type(exc).__name__}: {exc}")
        if running.transport is not None:
            try:
                running.transport.close()
            except KeyboardInterrupt, SystemExit:
                raise
            except BaseException as exc:
                errors.append(f"transport close failed: {type(exc).__name__}: {exc}")
        return tuple(errors)
