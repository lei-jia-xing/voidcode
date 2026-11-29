"""MCP operation dispatch: scheduling, cancellation, boundaries, and retry classes.

This module is composed into the `ManagedMcpManager` facade. Discovery and
session startup stay in `_session`; this module turns validated tool/resource
operations into SDK dispatches and maps failures to typed call errors.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp.shared.exceptions import MCPError

from voidcode.sdk.json_values import json_wire_object, own_json_object
from voidcode.sdk.provider import ProviderAbortSignal

from ._resources import resource_read_result
from ._runtime import _CallAttempt, _ManagerState, _RunningMcpServer
from ._session import _validate_call_arguments_against_schema
from ._validation import resource_uri
from .types import McpCallError, McpCallStage, McpResourceDescriptor, McpResourceReadResult, McpToolCallResult

if TYPE_CHECKING:
    from voidcode.sdk.services import ProcessServices

_MCP_ABORT_POLL_SECONDS = 0.05
_RECOVERABLE_MCP_CALL_ERROR_CODES = frozenset(
    {
        -32602,  # JSON-RPC invalid params
        -32601,  # JSON-RPC method not found
        -32600,  # JSON-RPC invalid request
    }
)


class _DispatchMixin(_ManagerState):
    """Dispatch validated tool/resource operations and classify failure boundaries."""

    def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, object],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult:
        return self._dispatch_operation(
            server_name=server_name,
            abort_signal=abort_signal,
            operation="call",
            target=f"{server_name}/{tool_name}",
            make_coroutine=lambda attempt: self._call_tool_owned(
                server_name=server_name,
                tool_name=tool_name,
                arguments=arguments,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

    def list_resources(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceDescriptor, ...]:
        return self._dispatch_operation(
            server_name=server_name,
            abort_signal=abort_signal,
            operation="resources/list",
            target=server_name,
            make_coroutine=lambda attempt: self._list_resources_for_server_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

    def read_resource(
        self,
        *,
        server_name: str,
        uri: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpResourceReadResult:
        try:
            exact_uri = resource_uri(uri)
        except ValueError as exc:
            raise McpCallError(str(exc), boundary="pre_send", request_may_have_started=False) from exc
        return self._dispatch_operation(
            server_name=server_name,
            abort_signal=abort_signal,
            operation="resources/read",
            target=server_name,
            make_coroutine=lambda attempt: self._read_resource_owned(
                server_name=server_name,
                uri=exact_uri,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

    def _dispatch_operation[T](
        self,
        *,
        server_name: str,
        abort_signal: ProviderAbortSignal | None,
        operation: str,
        target: str,
        make_coroutine: Callable[[_CallAttempt], Coroutine[Any, Any, T]],
    ) -> T:
        if self._configuration.servers.get(server_name) is None:
            raise McpCallError(
                f"MCP[{server_name}]: server not found in configuration",
                boundary="pre_send",
                request_may_have_started=False,
            )
        if abort_signal is not None and abort_signal.cancelled:
            raise McpCallError(
                f"MCP {operation} was cancelled before the request was sent",
                boundary="pre_send",
                request_may_have_started=False,
                cancelled=True,
            )
        attempt = _CallAttempt()
        try:
            future = asyncio.run_coroutine_threadsafe(make_coroutine(attempt), self._loop)
        except Exception as exc:
            raise McpCallError(
                f"MCP[{target}]: {operation} could not be scheduled: {exc}",
                boundary="pre_send",
                request_may_have_started=False,
            ) from exc
        try:
            return self._await_call_future(future, abort_signal=abort_signal, attempt=attempt, operation=operation)
        except FutureCancelledError as exc:
            raise McpCallError(
                f"MCP {operation} was cancelled",
                boundary="cancelled",
                request_may_have_started=attempt.request_may_have_started,
                cancelled=True,
            ) from exc
        except McpCallError:
            raise
        except TimeoutError as exc:
            started = attempt.request_may_have_started
            raise McpCallError(
                str(exc) or f"MCP {operation} timed out",
                boundary="in_flight" if started else "pre_send",
                request_may_have_started=started,
                timed_out=True,
            ) from exc
        except ValueError as exc:
            started = attempt.request_may_have_started
            raise McpCallError(
                str(exc),
                boundary="in_flight" if started else "pre_send",
                request_may_have_started=started,
            ) from exc

    @staticmethod
    def _await_call_future[T](
        future: Future[T],
        *,
        abort_signal: ProviderAbortSignal | None,
        attempt: _CallAttempt,
        operation: str = "call",
    ) -> T:
        if abort_signal is None:
            return future.result()
        while True:
            try:
                return future.result(timeout=_MCP_ABORT_POLL_SECONDS)
            except FutureTimeoutError:
                if future.done():
                    raise
                if not abort_signal.cancelled:
                    continue
                future.cancel()
                started = attempt.request_may_have_started
                raise McpCallError(
                    f"MCP {operation} was cancelled after the request may have reached the server; external effects are unknown"
                    if started
                    else f"MCP {operation} was cancelled before the request was sent",
                    boundary="cancelled",
                    request_may_have_started=started,
                    cancelled=True,
                ) from None

    async def _call_tool_owned(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, object],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> McpToolCallResult:
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )
        key = (session_id, server_name)
        descriptor = self._tool_descriptors_by_server.get(key, {}).get(tool_name)
        if descriptor is None:
            _ = await self._list_tools_for_server_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
            )
            descriptor = self._tool_descriptors_by_server.get(key, {}).get(tool_name)

        if descriptor is None:
            raise ValueError(f"MCP[{server_name}/{tool_name}]: tool not discovered on this server")

        if not descriptor.enabled:
            disabled_reason = descriptor.disabled_reason
            message = f"MCP[{server_name}/{tool_name}] is disabled"
            if disabled_reason:
                message = f"{message}: {disabled_reason}"
            raise ValueError(message)

        _validate_call_arguments_against_schema(
            tool_name=f"{server_name}/{tool_name}",
            arguments=arguments,
            input_schema=descriptor.input_schema,
        )

        def _call_remote():
            return running.session.call_tool(
                tool_name,
                dict(arguments),
                read_timeout_seconds=self._request_timeout_seconds,
            )

        result = await self._call_sdk_owned(
            running,
            stage=McpCallStage.CALL,
            method="tools/call",
            operation=_call_remote,
            attempt=attempt,
            process_services=process_services,
        )
        call_result = result
        try:
            raw_structured_content = call_result.structured_content
            if raw_structured_content is None:
                structured_content = None
            elif isinstance(raw_structured_content, Mapping):
                structured_content = json_wire_object(own_json_object(raw_structured_content))
            else:
                raise ValueError("MCP structured content must be a JSON object")
            content = [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in call_result.content]
        except (TypeError, ValueError) as exc:
            raise McpCallError(
                f"MCP[{server_name}/{tool_name}]: invalid result after dispatch: {exc}",
                boundary="in_flight",
                request_may_have_started=True,
            ) from exc
        return McpToolCallResult(
            content=content,
            structured_content=structured_content,
            is_error=call_result.is_error,
        )

    async def _read_resource_owned(
        self,
        *,
        server_name: str,
        uri: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> McpResourceReadResult:
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )

        def _read_remote():
            return running.session.read_resource(uri)

        result = await self._call_sdk_owned(
            running,
            stage=McpCallStage.RESOURCE,
            method="resources/read",
            operation=_read_remote,
            attempt=attempt,
            process_services=process_services,
        )
        try:
            return resource_read_result(result)
        except Exception as exc:
            raise McpCallError(
                f"MCP[{server_name}]: invalid resources/read result after dispatch: {exc}",
                boundary="in_flight",
                request_may_have_started=True,
            ) from exc

    async def _call_sdk_owned[T](
        self,
        running: _RunningMcpServer,
        *,
        stage: McpCallStage,
        method: str,
        operation: Callable[[], Coroutine[Any, Any, T]],
        suppress_failure_event_when: Callable[[Exception], bool] | None = None,
        attempt: _CallAttempt | None = None,
        process_services: ProcessServices | None = None,
    ) -> T:
        async with running.io_lock:
            if self._running_servers.get(running.key) is not running:
                raise ValueError(f"MCP[{running.server_name}]: connection was replaced before {method}; the request was not sent")
            try:
                if running.process_id is not None:
                    if process_services is None:
                        raise ValueError(f"MCP[{running.server_name}]: stdio requires Core process services")
                    process_services.open_service_process_transport(running.process_id)
                if attempt is not None:
                    attempt.mark_request_started()
                return await operation()
            except Exception as exc:
                message = self._message_for_exception(
                    exc,
                    fallback=f"MCP[{running.server_name}]: {method} failed",
                )
                if not self._is_recoverable_call_error(exc, stage=stage):
                    await self._stop_running_server_owned(running.key, expected=running, process_services=process_services)
                    if suppress_failure_event_when is None or not suppress_failure_event_when(exc):
                        if running.key not in self._running_servers:
                            self._set_server_state_owned(key=running.key, status="failed", error=message)
                if stage in (McpCallStage.CALL, McpCallStage.RESOURCE):
                    started = attempt is not None and attempt.request_may_have_started
                    raise McpCallError(
                        message,
                        boundary="in_flight" if started else "pre_send",
                        request_may_have_started=started,
                        timed_out=self._is_timeout_error(exc),
                    ) from exc
                raise ValueError(message) from exc

    def _is_recoverable_call_error(self, exc: Exception, *, stage: McpCallStage) -> bool:
        if stage not in (McpCallStage.CALL, McpCallStage.RESOURCE) or not isinstance(exc, MCPError) or self._is_timeout_error(exc):
            return False
        return exc.code in _RECOVERABLE_MCP_CALL_ERROR_CODES
