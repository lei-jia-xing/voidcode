"""MCP session startup and paginated tool/resource discovery.

This module is composed into the `ManagedMcpManager` facade. It enters SDK
transports/sessions, initializes them, and reads complete ``tools/list`` and
``resources/list`` surfaces within fixed caps, while startup failures remain
inspectable state.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import INVALID_PARAMS, ElicitRequestParams, ElicitResult, ErrorData, Implementation, PaginatedRequestParams, PaginatedResult, Tool
from referencing.exceptions import Unresolvable

from voidcode.sdk.json_values import canonical_json_size
from voidcode.sdk.result_schema import schema_validator

from ._auth import resolve_remote_http_headers
from ._elicitation import PendingElicitation, elicit_params_to_ask
from ._http import _Initial429RetryClient
from ._prompts import prompt_descriptor
from ._resources import resource_descriptor, resource_template_descriptor
from ._runtime import (
    _CallAttempt,
    _flatten_exception_group,
    _is_connection_dropped,
    _is_connection_error,
    _ManagerState,
    _OwnedAsyncContext,
    _RunningMcpServer,
    _SurfaceKind,
)
from ._stdio import core_stdio_transport
from .types import (
    MCP_CLIENT_NAME,
    MCP_CLIENT_VERSION,
    REMOTE_HTTP_TRANSPORT,
    STDIO_TRANSPORT,
    McpCallError,
    McpCallStage,
    McpPromptDescriptor,
    McpResourceDescriptor,
    McpResourceTemplateDescriptor,
    McpServerConfig,
    McpToolDescriptor,
    McpToolSafety,
)

if TYPE_CHECKING:
    from voidcode.sdk.services import ProcessServices, ServiceProcessTransport

_MAX_DISCOVERY_PAGES = 100
_MAX_DISCOVERY_ITEMS = 10_000
_MAX_DISCOVERY_METADATA_BYTES = 4 * 1024 * 1024
_MAX_CURSOR_CHARS = 4096
_MAX_TOOL_NAME_CHARS = 256
_MAX_TOOL_DESCRIPTION_CHARS = 8192
_MAX_TOOL_SCHEMA_BYTES = 1024 * 1024


type _Descriptor = McpToolDescriptor | McpResourceDescriptor | McpResourceTemplateDescriptor | McpPromptDescriptor


class _ListPage[Page: PaginatedResult](Protocol):
    async def __call__(self, *, params: PaginatedRequestParams | None) -> Page: ...


def _descriptor_key(descriptor: _Descriptor) -> tuple[str, str]:
    if isinstance(descriptor, McpToolDescriptor):
        return descriptor.tool_name, "tool name"
    if isinstance(descriptor, McpResourceDescriptor):
        return descriptor.uri, "resource URI"
    if isinstance(descriptor, McpResourceTemplateDescriptor):
        return descriptor.uri_template, "URI template"
    return descriptor.name, "prompt name"


def _validate_input_schema(raw_schema: object) -> dict[str, object]:
    if not isinstance(raw_schema, dict):
        raise ValueError("inputSchema must be a JSON object")
    schema = dict(raw_schema)
    schema_type = schema.get("type")
    if schema_type is not None and schema_type != "object":
        raise ValueError("inputSchema type must be 'object'")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"invalid MCP inputSchema: {exc.message}") from exc
    return schema


@asynccontextmanager
async def _remote_http_transport(server_name: str, server_config: McpServerConfig) -> AsyncGenerator[tuple[Any, ...]]:
    """Enter optional env-authenticated HTTP client plus Streamable HTTP transport cleanly."""
    if server_config.url is None:
        raise ValueError(f"remote-http MCP server {server_name!r} requires a url")
    headers = resolve_remote_http_headers(
        server_name=server_name,
        bearer_token_env=server_config.bearer_token_env,
        headers=server_config.headers,
    )
    async with AsyncExitStack() as stack:
        http_client = await stack.enter_async_context(_Initial429RetryClient(server_name=server_name, headers=headers))
        streams = await stack.enter_async_context(streamable_http_client(server_config.url, http_client=http_client))
        yield streams


def _read_write_streams(transport_streams: tuple[object, ...]) -> tuple[Any, Any]:
    if len(transport_streams) < 2:
        raise ValueError("MCP transport context must provide read and write streams")
    return transport_streams[0], transport_streams[1]


def _validate_call_arguments_against_schema(
    *,
    tool_name: str,
    arguments: dict[str, object],
    input_schema: dict[str, object],
) -> None:
    try:
        # Schemas may use local definitions, but validation must not fetch remote references.
        schema_validator(input_schema).validate(arguments)
    except Unresolvable as exc:
        raise ValueError(f"MCP[{tool_name}]: unresolved schema reference: {exc.ref}") from exc
    except ValidationError as exc:
        path = ".".join(str(part) for part in exc.absolute_path) or "arguments"
        raise ValueError(f"MCP[{tool_name}]: {path}: {exc.message}") from exc


class _SessionMixin(_ManagerState):
    """Start one SDK session and discover complete, bounded tool/resource surfaces."""

    async def _ensure_running_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
    ) -> _RunningMcpServer:
        """Ensure one session's MCP server is running, start if needed."""
        server_config = self._configuration.servers.get(server_name)
        key = (session_id, server_name)
        if server_config is None:
            message = f"MCP[{server_name}]: server not found in configuration. Available servers: {list(self._configuration.servers.keys())}"
            self._set_server_state_owned(key=key, status="failed", error=message)
            raise ValueError(message)

        running = self._running_servers.get(key)
        if running is not None:
            return running

        async with self._startup_lock:
            running = self._running_servers.get(key)
            if running is not None:
                return running

            transport = server_config.transport
            workspace_root = workspace.resolve()
            notification_token = uuid4().hex
            process_id: str | None = None
            live_transport: ServiceProcessTransport | None = None
            transport_context: _OwnedAsyncContext | None = None
            session_context: _OwnedAsyncContext | None = None

            try:
                transport_context, session_context, session, process_id, live_transport = await self._open_session_owned(
                    server_name=server_name,
                    server_config=server_config,
                    workspace_root=workspace_root,
                    process_services=process_services,
                    key=key,
                    notification_token=notification_token,
                )
                self._set_server_state_owned(key=key, status="starting")
                await session.initialize()
                self._set_server_state_owned(key=key, status="running")
            except FileNotFoundError as exc:
                await self._close_partial_server_owned(
                    session_context=session_context,
                    transport_context=transport_context,
                    process_id=process_id,
                    process_services=process_services,
                )
                if transport == STDIO_TRANSPORT:
                    message = f"MCP[{server_name}]: failed to start server - cmd not found (command not found): {server_config.command[0]}"
                    self._set_server_state_owned(key=key, status="failed", error=message)
                else:
                    message = self._report_remote_connect_failure_owned(key=key, server_name=server_name)
                raise ValueError(message) from exc
            except BaseExceptionGroup as exc:
                # SDK transport failures may be grouped. Control exceptions must
                # retain their identity instead of becoming connection errors.
                await self._close_partial_server_owned(
                    session_context=session_context,
                    transport_context=transport_context,
                    process_id=process_id,
                    process_services=process_services,
                )
                if not isinstance(exc, Exception):
                    raise
                leaf = _flatten_exception_group(exc)
                if transport == REMOTE_HTTP_TRANSPORT and _is_connection_error(leaf):
                    message = self._report_remote_connect_failure_owned(key=key, server_name=server_name)
                else:
                    message = self._message_for_exception(leaf, fallback=f"MCP[{server_name}]: failed to initialize server")
                    self._set_server_state_owned(key=key, status="failed", error=message)
                raise ValueError(message) from exc
            except Exception as exc:
                await self._close_partial_server_owned(
                    session_context=session_context,
                    transport_context=transport_context,
                    process_id=process_id,
                    process_services=process_services,
                )
                if transport == REMOTE_HTTP_TRANSPORT and _is_connection_error(exc):
                    message = self._report_remote_connect_failure_owned(key=key, server_name=server_name)
                else:
                    message = self._message_for_exception(exc, fallback=f"MCP[{server_name}]: failed to initialize server")
                    self._set_server_state_owned(key=key, status="failed", error=message)
                raise ValueError(message) from exc

            running = _RunningMcpServer(
                key=key,
                transport_context=transport_context,
                session_context=session_context,
                session=session,
                process_id=process_id,
                transport=live_transport,
                notification_token=notification_token,
            )
            self._running_servers[key] = running
            return running

    async def _open_session_owned(
        self,
        *,
        server_name: str,
        server_config: McpServerConfig,
        workspace_root: Path,
        process_services: ProcessServices | None,
        key: tuple[str, str],
        notification_token: str,
    ) -> tuple[_OwnedAsyncContext, _OwnedAsyncContext, ClientSession, str | None, ServiceProcessTransport | None]:
        """Enter the transport and session contexts for one server start."""
        process_id: str | None = None
        live_transport: ServiceProcessTransport | None = None
        transport_context: _OwnedAsyncContext | None = None
        session_context: _OwnedAsyncContext | None = None
        try:
            if server_config.transport == REMOTE_HTTP_TRANSPORT:
                transport_context = _OwnedAsyncContext(_remote_http_transport(server_name, server_config))
                read_stream, write_stream = _read_write_streams(await transport_context.enter())
            else:
                if process_services is None:
                    raise ValueError(f"MCP[{server_name}]: stdio requires Core process services")
                process_id = f"mcp-{uuid4().hex}"
                try:
                    handle = process_services.spawn_service_process(
                        list(server_config.command),
                        cwd=workspace_root,
                        env=server_config.env,
                        process_id=process_id,
                        live_stdio=True,
                    )
                except ValueError as exc:
                    if isinstance(exc.__cause__, FileNotFoundError):
                        raise FileNotFoundError(str(exc)) from exc
                    raise
                live_transport = process_services.open_service_process_transport(handle.process_id)
                transport_context = _OwnedAsyncContext(core_stdio_transport(live_transport))
                read_stream, write_stream = _read_write_streams(await transport_context.enter())

            async def on_message(message) -> None:
                await self._handle_session_message_owned(message, key=key, notification_token=notification_token)

            async def on_elicitation(context: object, params: ElicitRequestParams) -> ElicitResult | ErrorData:
                _ = context
                return await self._handle_elicitation_owned(params, key=key, notification_token=notification_token)

            session_context = _OwnedAsyncContext(
                ClientSession(
                    read_stream,
                    write_stream,
                    elicitation_callback=on_elicitation,
                    message_handler=on_message,
                    read_timeout_seconds=self._request_timeout_seconds,
                    client_info=Implementation(name=MCP_CLIENT_NAME, version=MCP_CLIENT_VERSION),
                )
            )
            session = await session_context.enter()
        except BaseException:
            if session_context is not None:
                with suppress(BaseException):
                    await session_context.exit()
            if transport_context is not None:
                with suppress(BaseException):
                    await transport_context.exit()
            if live_transport is not None:
                with suppress(BaseException):
                    live_transport.close()
            raise
        return transport_context, session_context, session, process_id, live_transport

    async def _handle_elicitation_owned(
        self,
        params: ElicitRequestParams,
        *,
        key: tuple[str, str],
        notification_token: str,
    ) -> ElicitResult | ErrorData:
        running = self._running_servers.get(key)
        if running is None or running.notification_token != notification_token:
            return ElicitResult(action="decline")
        bridge = running.active_elicitation_bridge
        if bridge is None or not bridge.allow_elicitation:
            return ElicitResult(action="decline")
        try:
            ask_args, accept_builder = elicit_params_to_ask(
                server_name=running.server_name,
                tool_name=bridge.remote_tool_name,
                params=params,
            )
        except ValueError as exc:
            return ErrorData(code=INVALID_PARAMS, message=str(exc))
        response_future = self._ensure_loop().create_future()
        bridge.post_elicitation(PendingElicitation(ask_args=ask_args, accept_builder=accept_builder, response_future=response_future))
        return await response_future

    def _report_remote_connect_failure_owned(
        self,
        *,
        key: tuple[str, str],
        server_name: str,
    ) -> str:
        """Record the startup failure for an unreachable remote-http endpoint.

        Returns the clean user-facing message raised as a ``ValueError``.
        """
        message = f"MCP[{server_name}]: failed to connect to remote server"
        self._set_server_state_owned(key=key, status="failed", error=message)
        return message

    def _descriptor_from_sdk_tool(self, *, server_name: str, tool: Tool) -> McpToolDescriptor:
        annotations = tool.annotations
        safety = (
            McpToolSafety.from_hints(
                read_only_hint=annotations.read_only_hint,
                destructive_hint=annotations.destructive_hint,
                idempotent_hint=annotations.idempotent_hint,
                open_world_hint=annotations.open_world_hint,
            )
            if annotations is not None
            else McpToolSafety()
        )
        try:
            if not isinstance(tool.name, str) or not tool.name or len(tool.name) > _MAX_TOOL_NAME_CHARS:
                raise ValueError(f"MCP tool name must be non-empty text within {_MAX_TOOL_NAME_CHARS} characters")
            description = tool.description or ""
            if not isinstance(description, str) or len(description) > _MAX_TOOL_DESCRIPTION_CHARS:
                raise ValueError(f"MCP tool description exceeds {_MAX_TOOL_DESCRIPTION_CHARS} characters")
            input_schema = _validate_input_schema(tool.input_schema)
            if canonical_json_size(input_schema) > _MAX_TOOL_SCHEMA_BYTES:
                raise ValueError(f"MCP tool input schema exceeds {_MAX_TOOL_SCHEMA_BYTES} bytes")
            return McpToolDescriptor(
                server_name=server_name,
                tool_name=tool.name,
                description=description,
                input_schema=input_schema,
                safety=safety,
                enabled=True,
            )
        except ValueError as exc:
            return McpToolDescriptor(
                server_name=server_name,
                tool_name=tool.name,
                description=tool.description or "",
                input_schema={"type": "object", "properties": {}},
                safety=safety,
                enabled=False,
                disabled_reason=str(exc),
            )

    async def _list_pages_owned[Page: PaginatedResult, Item, Descriptor: _Descriptor](
        self,
        running: _RunningMcpServer,
        *,
        stage: McpCallStage,
        method: Literal["tools/list", "resources/list", "resources/templates/list", "prompts/list"],
        fetch: _ListPage[Page],
        items: Callable[[Page], Sequence[Item]],
        convert: Callable[[Item], Descriptor],
        attempt: _CallAttempt,
        process_services: ProcessServices | None,
        suppress_failure_event_when: Callable[[Exception], bool] | None = None,
    ) -> dict[str, Descriptor]:
        """Validate each page before requesting another. Never cache a partial list."""
        entries: dict[str, Descriptor] = {}
        seen_cursors: set[str] = set()
        metadata_bytes = 0
        cursor: str | None = None
        for _ in range(_MAX_DISCOVERY_PAGES):
            params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
            page = await self._call_sdk_owned(
                running,
                stage=stage,
                method=method,
                operation=lambda params=params: fetch(params=params),
                attempt=attempt,
                process_services=process_services,
                suppress_failure_event_when=suppress_failure_event_when,
            )
            try:
                cursor = page.next_cursor
                if cursor is not None:
                    if not isinstance(cursor, str) or len(cursor) > _MAX_CURSOR_CHARS:
                        raise ValueError(f"{method} cursor exceeds {_MAX_CURSOR_CHARS} characters or is not text")
                    if cursor in seen_cursors:
                        raise ValueError(f"{method} returned a repeated cursor; discovery did not complete")
                    seen_cursors.add(cursor)
                rows = items(page)
                if not isinstance(rows, list | tuple):
                    raise ValueError(f"{method} items must be an array")
                if len(entries) + len(rows) > _MAX_DISCOVERY_ITEMS:
                    raise ValueError(f"{method} returned more than {_MAX_DISCOVERY_ITEMS} entries")
                for row in rows:
                    descriptor = convert(row)
                    key, label = _descriptor_key(descriptor)
                    if key in entries:
                        raise ValueError(f"{method} returned a duplicate {label}")
                    metadata_bytes += canonical_json_size(descriptor.as_payload())
                    if metadata_bytes > _MAX_DISCOVERY_METADATA_BYTES:
                        raise ValueError(f"{method} metadata exceeds {_MAX_DISCOVERY_METADATA_BYTES} bytes")
                    entries[key] = descriptor
                if cursor is None:
                    return entries
            except Exception as exc:
                raise McpCallError(
                    f"MCP[{running.server_name}]: invalid {method} result after dispatch: {exc}",
                    boundary="in_flight",
                    request_may_have_started=True,
                ) from exc
        raise McpCallError(
            f"MCP[{running.server_name}]: {method} exceeded {_MAX_DISCOVERY_PAGES} pages; discovery did not complete",
            boundary="in_flight",
            request_may_have_started=True,
        )

    def _check_discovery_epoch(self, running: _RunningMcpServer, surface: _SurfaceKind, starting_epoch: int) -> None:
        if self._running_servers.get(running.key) is not running:
            raise McpCallError(
                f"MCP[{running.server_name}]: connection was replaced during {surface}/list",
                boundary="in_flight",
                request_may_have_started=True,
            )
        if running.surface_epochs[surface] != starting_epoch:
            raise McpCallError(
                f"MCP[{running.server_name}]: {surface} changed during discovery; retry the operation",
                boundary="in_flight",
                request_may_have_started=True,
            )

    async def _list_with_reconnect_owned[Page: PaginatedResult, Item, Descriptor: _Descriptor](
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
        stage: McpCallStage,
        method: Literal["tools/list", "resources/list", "resources/templates/list", "prompts/list"],
        fetch_for: Callable[[_RunningMcpServer], _ListPage[Page]],
        items: Callable[[Page], Sequence[Item]],
        convert: Callable[[Item], Descriptor],
        surface: _SurfaceKind | None = None,
    ) -> tuple[_RunningMcpServer, dict[str, Descriptor], int]:
        """Run paginated read-only discovery, reconnecting once if the connection drops."""
        retry = True
        while True:
            running = await self._ensure_running_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
            )
            starting_epoch = 0 if surface is None else running.surface_epochs[surface]
            try:
                descriptors = await self._list_pages_owned(
                    running,
                    stage=stage,
                    method=method,
                    fetch=fetch_for(running),
                    items=items,
                    convert=convert,
                    attempt=attempt,
                    process_services=process_services,
                    suppress_failure_event_when=_is_connection_dropped if retry else None,
                )
                return running, descriptors, starting_epoch
            except ValueError as exc:
                if not retry or not _is_connection_dropped(exc.__cause__ or exc):
                    raise
                retry = False
                await self._stop_running_server_owned(running.key, expected=running, process_services=process_services)

    async def _list_tools_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpToolDescriptor, ...]:
        running, descriptors, starting_epoch = await self._list_with_reconnect_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
            attempt=attempt,
            stage=McpCallStage.DISCOVERY,
            method="tools/list",
            fetch_for=lambda active: active.session.list_tools,
            items=lambda page: page.tools,
            convert=lambda tool: self._descriptor_from_sdk_tool(server_name=server_name, tool=tool),
            surface="tools",
        )
        self._check_discovery_epoch(running, "tools", starting_epoch)
        self._tool_descriptors_by_server[running.key] = descriptors
        self._invalidated_tool_surfaces.discard(running.key)
        return tuple(descriptors.values())

    async def _list_resources_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpResourceDescriptor, ...]:
        _running, descriptors, _starting_epoch = await self._list_with_reconnect_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
            attempt=attempt,
            stage=McpCallStage.RESOURCE,
            method="resources/list",
            fetch_for=lambda active: active.session.list_resources,
            items=lambda page: page.resources,
            convert=lambda item: resource_descriptor(server_name=server_name, resource=item),
        )
        return tuple(descriptors.values())

    async def _list_resource_templates_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpResourceTemplateDescriptor, ...]:
        _running, descriptors, _starting_epoch = await self._list_with_reconnect_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
            attempt=attempt,
            stage=McpCallStage.RESOURCE,
            method="resources/templates/list",
            fetch_for=lambda active: active.session.list_resource_templates,
            items=lambda page: page.resource_templates,
            convert=lambda item: resource_template_descriptor(server_name=server_name, template=item),
        )
        return tuple(descriptors.values())

    async def _list_prompts_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpPromptDescriptor, ...]:
        running, descriptors, starting_epoch = await self._list_with_reconnect_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
            attempt=attempt,
            stage=McpCallStage.PROMPT,
            method="prompts/list",
            fetch_for=lambda active: active.session.list_prompts,
            items=lambda page: page.prompts,
            convert=lambda item: prompt_descriptor(server_name=server_name, raw=item.model_dump(mode="json", by_alias=True, exclude_none=True)),
            surface="prompts",
        )
        self._check_discovery_epoch(running, "prompts", starting_epoch)
        self._prompt_descriptors_by_server[running.key] = descriptors
        self._invalidated_prompt_surfaces.discard(running.key)
        return tuple(descriptors.values())
