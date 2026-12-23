"""MCP operation dispatch: scheduling, cancellation, boundaries, and retry classes."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Coroutine, Mapping
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

from mcp.shared.exceptions import MCPError
from mcp.types import InputRequiredResult

from voidcode.sdk.json_values import json_wire_object, own_json_object
from voidcode.sdk.provider import ProviderAbortSignal

from ._elicitation import ElicitationBridge
from ._prompts import prompt_result, validate_prompt_call
from ._resources import resource_read_result
from ._runtime import _CallAttempt, _is_connection_dropped, _ManagerState, _RunningMcpServer, _SurfaceChanged
from ._session import _validate_call_arguments_against_schema
from ._validation import prompt_arguments, resource_uri
from ._validation import prompt_name as validate_prompt_name
from .types import (
    McpCallError,
    McpCallStage,
    McpPromptDescriptor,
    McpPromptResult,
    McpResourceDescriptor,
    McpResourceReadResult,
    McpResourceTemplateDescriptor,
    McpToolCallResult,
    McpToolDescriptor,
)

if TYPE_CHECKING:
    from voidcode.sdk.services import ProcessServices

_MCP_ABORT_POLL_SECONDS = 0.05
_RECOVERABLE_MCP_CALL_ERROR_CODES = frozenset({-32602, -32601, -32600})


class _DispatchMixin(_ManagerState):
    """Dispatch validated MCP operations and classify failure boundaries."""

    def list_tools(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpToolDescriptor, ...]:
        return self._dispatch_operation(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation="tools/list",
            target=server_name,
            make_coroutine=lambda attempt: self._list_tools_for_server_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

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
            session_id=session_id,
            abort_signal=abort_signal,
            operation="tools/call",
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
            session_id=session_id,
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

    def list_resource_templates(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceTemplateDescriptor, ...]:
        return self._dispatch_operation(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation="resources/templates/list",
            target=server_name,
            make_coroutine=lambda attempt: self._list_resource_templates_for_server_owned(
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
            session_id=session_id,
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

    def list_prompts(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpPromptDescriptor, ...]:
        return self._dispatch_operation(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation="prompts/list",
            target=server_name,
            make_coroutine=lambda attempt: self._list_prompts_for_server_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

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
        try:
            exact_name = validate_prompt_name(prompt_name)
            exact_arguments = prompt_arguments(arguments)
        except ValueError as exc:
            raise McpCallError(str(exc), boundary="pre_send", request_may_have_started=False) from exc
        return self._dispatch_operation(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation="prompts/get",
            target=f"{server_name}/{exact_name}",
            make_coroutine=lambda attempt: self._get_prompt_owned(
                server_name=server_name,
                prompt_name=exact_name,
                arguments=exact_arguments,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
                attempt=attempt,
            ),
        )

    def call_tool_or_suspend(
        self,
        *,
        server_name: str,
        tool_name: str,
        public_tool_name: str,
        arguments: dict[str, object],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult | ElicitationBridge:
        self._preflight_dispatch(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation="tools/call",
        )
        loop = self._ensure_loop()
        attempt = _CallAttempt()
        bridge = ElicitationBridge(
            call_id=uuid4().hex,
            server_name=server_name,
            remote_tool_name=tool_name,
            public_tool_name=public_tool_name,
            allow_elicitation=True,
            loop=loop,
        )
        with self._bridge_lock:
            self._elicitation_bridges_by_id[bridge.call_id] = bridge

        async def _run_bridged_call() -> None:
            try:
                result = await self._call_tool_owned(
                    server_name=server_name,
                    tool_name=tool_name,
                    arguments=arguments,
                    workspace=workspace,
                    session_id=session_id,
                    process_services=process_services,
                    attempt=attempt,
                    elicitation_bridge=bridge,
                )
            except BaseException as exc:
                bridge.set_terminal_error(exc)
            else:
                bridge.set_terminal_result(result)

        try:
            future = asyncio.run_coroutine_threadsafe(_run_bridged_call(), loop)
        except Exception as exc:
            self.release_elicitation_bridge(bridge.call_id)
            raise McpCallError(
                f"MCP[{server_name}/{tool_name}]: tools/call could not be scheduled: {exc}",
                boundary="pre_send",
                request_may_have_started=False,
            ) from exc

        event = bridge.wait_next_event(is_aborted=None if abort_signal is None else (lambda: abort_signal.cancelled))
        if event.kind == "elicit":
            return bridge
        if event.kind == "aborted":
            future.cancel()
            self.release_elicitation_bridge(bridge.call_id)
            started = attempt.request_may_have_started
            raise McpCallError(
                "MCP tools/call was cancelled after the request may have reached the server; external effects are unknown"
                if started
                else "MCP tools/call was cancelled before the request was sent",
                boundary="cancelled",
                request_may_have_started=started,
                cancelled=True,
            )
        self.release_elicitation_bridge(bridge.call_id)
        if event.kind == "error":
            assert event.error is not None
            self._raise_mapped_dispatch_error(event.error, attempt=attempt, operation="tools/call")
        assert event.result is not None
        return event.result

    def claim_elicitation_bridge(self, call_id: str) -> ElicitationBridge | None:
        with self._bridge_lock:
            if call_id in self._claimed_elicitation_ids:
                return None
            bridge = self._elicitation_bridges_by_id.get(call_id)
            if bridge is not None:
                self._claimed_elicitation_ids.add(call_id)
            return bridge

    def release_elicitation_bridge(self, call_id: str) -> None:
        with self._bridge_lock:
            bridge = self._elicitation_bridges_by_id.pop(call_id, None)
            self._claimed_elicitation_ids.discard(call_id)
        if bridge is not None:
            bridge.cancel_active("cancel")

    def _preflight_dispatch(
        self,
        *,
        server_name: str,
        session_id: str,
        abort_signal: ProviderAbortSignal | None,
        operation: str,
    ) -> None:
        if self._configuration.servers.get(server_name) is None:
            message = f"MCP[{server_name}]: server not found in configuration"
            self._set_server_state_owned(key=(session_id, server_name), status="failed", error=message)
            raise McpCallError(message, boundary="pre_send", request_may_have_started=False)
        if abort_signal is not None and abort_signal.cancelled:
            raise McpCallError(
                f"MCP {operation} was cancelled before the request was sent",
                boundary="pre_send",
                request_may_have_started=False,
                cancelled=True,
            )

    @staticmethod
    def _raise_mapped_dispatch_error(exc: BaseException, *, attempt: _CallAttempt, operation: str) -> NoReturn:
        if isinstance(exc, FutureCancelledError):
            raise McpCallError(
                f"MCP {operation} was cancelled",
                boundary="cancelled",
                request_may_have_started=attempt.request_may_have_started,
                cancelled=True,
            ) from exc
        if isinstance(exc, McpCallError):
            raise exc
        if isinstance(exc, TimeoutError):
            started = attempt.request_may_have_started
            raise McpCallError(
                str(exc) or f"MCP {operation} timed out",
                boundary="in_flight" if started else "pre_send",
                request_may_have_started=started,
                timed_out=True,
            ) from exc
        if isinstance(exc, ValueError):
            started = attempt.request_may_have_started
            raise McpCallError(
                str(exc),
                boundary="in_flight" if started else "pre_send",
                request_may_have_started=started,
            ) from exc
        raise exc

    def _dispatch_operation[T](
        self,
        *,
        server_name: str,
        session_id: str,
        abort_signal: ProviderAbortSignal | None,
        operation: str,
        target: str,
        make_coroutine: Callable[[_CallAttempt], Coroutine[Any, Any, T]],
    ) -> T:
        self._preflight_dispatch(
            server_name=server_name,
            session_id=session_id,
            abort_signal=abort_signal,
            operation=operation,
        )
        attempt = _CallAttempt()
        try:
            future = asyncio.run_coroutine_threadsafe(make_coroutine(attempt), self._ensure_loop())
        except Exception as exc:
            raise McpCallError(
                f"MCP[{target}]: {operation} could not be scheduled: {exc}",
                boundary="pre_send",
                request_may_have_started=False,
            ) from exc
        try:
            return self._await_call_future(future, abort_signal=abort_signal, attempt=attempt, operation=operation)
        except (FutureCancelledError, McpCallError, TimeoutError, ValueError) as exc:
            self._raise_mapped_dispatch_error(exc, attempt=attempt, operation=operation)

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
        elicitation_bridge: ElicitationBridge | None = None,
    ) -> McpToolCallResult:
        for retry in range(2):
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
                    attempt=_CallAttempt(),
                )
                descriptor = self._tool_descriptors_by_server.get(key, {}).get(tool_name)
            if descriptor is None:
                raise ValueError(f"MCP[{server_name}/{tool_name}]: tool not discovered on this server")
            if not descriptor.enabled:
                message = f"MCP[{server_name}/{tool_name}] is disabled"
                if descriptor.disabled_reason:
                    message = f"{message}: {descriptor.disabled_reason}"
                raise ValueError(message)
            _validate_call_arguments_against_schema(
                tool_name=f"{server_name}/{tool_name}",
                arguments=arguments,
                input_schema=descriptor.input_schema,
            )
            surface_epoch = running.surface_epochs["tools"]

            def _guard_surface(key=key, running=running, surface_epoch=surface_epoch) -> None:
                if self._running_servers.get(key) is not running or running.surface_epochs["tools"] != surface_epoch:
                    raise _SurfaceChanged("tools changed before dispatch")

            async def _call_remote(running: _RunningMcpServer = running) -> Any:
                running.active_elicitation_bridge = elicitation_bridge
                try:
                    if elicitation_bridge is None:
                        return await running.session.call_tool(tool_name, dict(arguments), read_timeout_seconds=self._request_timeout_seconds)
                    return await self._call_tool_with_paused_budget(
                        running=running,
                        tool_name=tool_name,
                        arguments=arguments,
                        bridge=elicitation_bridge,
                    )
                finally:
                    running.active_elicitation_bridge = None

            try:
                result = await self._call_sdk_owned(
                    running,
                    stage=McpCallStage.CALL,
                    method="tools/call",
                    operation=_call_remote,
                    attempt=attempt,
                    process_services=process_services,
                    pre_send_guard=_guard_surface,
                )
            except _SurfaceChanged:
                if retry == 0:
                    continue
                raise McpCallError(
                    f"MCP[{server_name}/{tool_name}]: tools changed repeatedly before dispatch; retry the operation",
                    boundary="pre_send",
                    request_may_have_started=False,
                ) from None
            break
        else:
            raise AssertionError("tool dispatch retry loop must return or raise")
        try:
            raw_structured_content = result.structured_content
            if raw_structured_content is None:
                structured_content = None
            elif isinstance(raw_structured_content, Mapping):
                structured_content = json_wire_object(own_json_object(raw_structured_content))
            else:
                raise ValueError("MCP structured content must be a JSON object")
            content = [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in result.content]
        except (TypeError, ValueError) as exc:
            raise McpCallError(
                f"MCP[{server_name}/{tool_name}]: invalid result after dispatch: {exc}",
                boundary="in_flight",
                request_may_have_started=True,
            ) from exc
        return McpToolCallResult(
            content=content,
            structured_content=structured_content,
            is_error=result.is_error,
            safety=descriptor.safety,
        )

    async def _call_tool_with_paused_budget(
        self,
        *,
        running: _RunningMcpServer,
        tool_name: str,
        arguments: dict[str, object],
        bridge: ElicitationBridge,
    ) -> Any:
        """Enforce ``request_timeout_seconds`` across active server execution while pausing during human ``ask``."""
        task = asyncio.create_task(running.session.call_tool(tool_name, dict(arguments), read_timeout_seconds=math.inf))
        budget = self._request_timeout_seconds
        last_tick = time.monotonic()
        try:
            while not task.done():
                paused = bridge.has_pending_elicitation()
                step = 0.05 if paused else min(0.05, max(0.005, budget))
                done, _ = await asyncio.wait({task}, timeout=step)
                if done:
                    break
                now = time.monotonic()
                if not paused and not bridge.has_pending_elicitation():
                    budget -= now - last_tick
                last_tick = now
                if budget <= 0:
                    task.cancel()
                    with suppress(BaseException):
                        await task
                    raise TimeoutError(f"MCP server timed out after {self._request_timeout_seconds:.1f}s. The server may be unresponsive.")
            return await task
        except BaseException:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
            raise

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
        # Read-only resource reads reconnect once if the connection or stdio process drops.
        retry = True
        while True:
            running = await self._ensure_running_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
            )

            def _read_remote(running=running):
                return running.session.read_resource(uri)

            try:
                result = await self._call_sdk_owned(
                    running,
                    stage=McpCallStage.RESOURCE,
                    method="resources/read",
                    operation=_read_remote,
                    attempt=attempt,
                    process_services=process_services,
                    suppress_failure_event_when=_is_connection_dropped if retry else None,
                )
                break
            except McpCallError as exc:
                if not retry or not _is_connection_dropped(exc.__cause__ or exc):
                    raise
                retry = False
                await self._stop_running_server_owned(running.key, expected=running, process_services=process_services)
        try:
            return resource_read_result(result)
        except Exception as exc:
            raise McpCallError(
                f"MCP[{server_name}]: invalid resources/read result after dispatch: {exc}",
                boundary="in_flight",
                request_may_have_started=True,
            ) from exc

    async def _get_prompt_owned(
        self,
        *,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> McpPromptResult:
        surface_retries = 0
        reconnect_retry = True
        while True:
            running = await self._ensure_running_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
            )
            key = (session_id, server_name)
            descriptor = self._prompt_descriptors_by_server.get(key, {}).get(prompt_name)
            if descriptor is None:
                _ = await self._list_prompts_for_server_owned(
                    server_name=server_name,
                    workspace=workspace,
                    session_id=session_id,
                    process_services=process_services,
                    attempt=_CallAttempt(),
                )
                running = await self._ensure_running_owned(
                    server_name=server_name,
                    workspace=workspace,
                    session_id=session_id,
                    process_services=process_services,
                )
                descriptor = self._prompt_descriptors_by_server.get(key, {}).get(prompt_name)
            if descriptor is None:
                raise ValueError(f"MCP[{server_name}/{prompt_name}]: prompt not discovered on this server")
            validate_prompt_call(descriptor, arguments)
            surface_epoch = running.surface_epochs["prompts"]

            def _guard_surface(key=key, running=running, surface_epoch=surface_epoch) -> None:
                if self._running_servers.get(key) is not running or running.surface_epochs["prompts"] != surface_epoch:
                    raise _SurfaceChanged("prompts changed before dispatch")

            def _get_remote(running=running):
                return running.session.get_prompt(prompt_name, dict(arguments), allow_input_required=True)

            try:
                result = await self._call_sdk_owned(
                    running,
                    stage=McpCallStage.PROMPT,
                    method="prompts/get",
                    operation=_get_remote,
                    attempt=attempt,
                    process_services=process_services,
                    pre_send_guard=_guard_surface,
                    suppress_failure_event_when=_is_connection_dropped if reconnect_retry else None,
                )
            except _SurfaceChanged:
                if surface_retries == 0:
                    surface_retries += 1
                    continue
                raise McpCallError(
                    f"MCP[{server_name}/{prompt_name}]: prompts changed repeatedly before dispatch; retry the operation",
                    boundary="pre_send",
                    request_may_have_started=False,
                ) from None
            except McpCallError as exc:
                if not reconnect_retry or not _is_connection_dropped(exc.__cause__ or exc):
                    raise
                reconnect_retry = False
                await self._stop_running_server_owned(running.key, expected=running, process_services=process_services)
                continue
            break
        if isinstance(result, InputRequiredResult):
            raise McpCallError(
                f"MCP[{server_name}/{prompt_name}]: prompts/get requires unsupported client input",
                boundary="in_flight",
                request_may_have_started=True,
            )
        try:
            return prompt_result(result)
        except Exception as exc:
            raise McpCallError(
                f"MCP[{server_name}/{prompt_name}]: invalid prompts/get result after dispatch: {exc}",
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
        pre_send_guard: Callable[[], None] | None = None,
    ) -> T:
        async with running.io_lock:
            if self._running_servers.get(running.key) is not running:
                raise ValueError(f"MCP[{running.server_name}]: connection was replaced before {method}; the request was not sent")
            if pre_send_guard is not None:
                pre_send_guard()
            try:
                if running.process_id is not None:
                    if process_services is None:
                        raise ValueError(f"MCP[{running.server_name}]: stdio requires Core process services")
                    process_services.open_service_process_transport(running.process_id)
                if attempt is not None:
                    attempt.mark_request_started()
                return await operation()
            except Exception as exc:
                message = self._message_for_exception(exc, fallback=f"MCP[{running.server_name}]: {method} failed")
                if not self._is_recoverable_call_error(exc, stage=stage):
                    await self._stop_running_server_owned(running.key, expected=running, process_services=process_services)
                    if suppress_failure_event_when is None or not suppress_failure_event_when(exc):
                        if running.key not in self._running_servers:
                            self._set_server_state_owned(key=running.key, status="failed", error=message)
                if stage in (McpCallStage.CALL, McpCallStage.RESOURCE, McpCallStage.PROMPT):
                    started = attempt is not None and attempt.request_may_have_started
                    raise McpCallError(
                        message,
                        boundary="in_flight" if started else "pre_send",
                        request_may_have_started=started,
                        timed_out=self._is_timeout_error(exc),
                    ) from exc
                raise ValueError(message) from exc

    def _is_recoverable_call_error(self, exc: Exception, *, stage: McpCallStage) -> bool:
        if (
            stage not in (McpCallStage.CALL, McpCallStage.RESOURCE, McpCallStage.PROMPT)
            or not isinstance(exc, MCPError)
            or self._is_timeout_error(exc)
        ):
            return False
        return exc.code in _RECOVERABLE_MCP_CALL_ERROR_CODES
