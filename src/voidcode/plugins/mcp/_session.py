"""MCP session startup and paginated tool/resource discovery.

This module is composed into the `ManagedMcpManager` facade. It enters SDK
transports/sessions, initializes them, and reads complete ``tools/list`` and
``resources/list`` surfaces within fixed caps, while startup failures remain
inspectable state.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import INVALID_PARAMS, ElicitRequestParams, ElicitResult, ErrorData, Implementation, PaginatedRequestParams, Tool
from referencing import Registry
from referencing.exceptions import Unresolvable

from voidcode.sdk.json_values import json_wire_object

from ._auth import resolve_remote_http_headers
from ._elicitation import PendingElicitation, elicit_params_to_ask
from ._prompts import MAX_DISCOVERY_PROMPTS, MAX_PROMPT_METADATA_BYTES, prompt_descriptor
from ._resources import (
    MAX_DISCOVERY_RESOURCES,
    MAX_RESOURCE_CURSOR_CHARS,
    MAX_RESOURCE_METADATA_BYTES,
    descriptor_payload_bytes,
    resource_descriptor,
    resource_template_descriptor,
)
from ._runtime import (
    _CallAttempt,
    _flatten_exception_group,
    _is_connection_error,
    _is_discovery_connection_closed,
    _ManagerState,
    _OwnedAsyncContext,
    _RunningMcpServer,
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

_MAX_DISCOVERY_TOOLS = 10_000
_MAX_TOOL_METADATA_BYTES = 4 * 1024 * 1024
_MAX_TOOL_NAME_CHARS = 256
_MAX_TOOL_DESCRIPTION_CHARS = 8192
_MAX_TOOL_SCHEMA_BYTES = 1024 * 1024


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
        http_client = None
        if headers is not None:
            http_client = await stack.enter_async_context(create_mcp_http_client(headers=headers))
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
        Draft202012Validator(input_schema, registry=Registry()).validate(arguments)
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
        response_future = self._loop.create_future()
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

    async def _list_tools_owned(
        self,
        *,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        server_name: str | None,
    ) -> tuple[McpToolDescriptor, ...]:
        server_names = (server_name,) if server_name is not None else tuple(self._configuration.servers)
        tools: list[McpToolDescriptor] = []
        for name in server_names:
            tools.extend(
                await self._list_tools_for_server_owned(
                    server_name=name,
                    workspace=workspace,
                    session_id=session_id,
                    process_services=process_services,
                    attempt=_CallAttempt(),
                )
            )
        return tuple(tools)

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
            if len(json.dumps(json_wire_object(input_schema), ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > _MAX_TOOL_SCHEMA_BYTES:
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

    async def _list_tools_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpToolDescriptor, ...]:
        server_config = self._configuration.servers.get(server_name)
        key = (session_id, server_name)
        if server_config is None:
            message = f"MCP[{server_name}]: server not found in configuration. Available servers: {list(self._configuration.servers.keys())}"
            self._set_server_state_owned(key=key, status="failed", error=message)
            raise ValueError(message)
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )
        starting_epoch = running.surface_epochs["tools"]
        try:
            sdk_tools = await self._list_tools_pages_owned(
                running,
                server_name=server_name,
                process_services=process_services,
                attempt=attempt,
                suppress_failure_event_when=_is_discovery_connection_closed,
            )
        except ValueError as exc:
            underlying = exc.__cause__ if isinstance(exc.__cause__, BaseException) else exc
            if not _is_discovery_connection_closed(underlying):
                raise
            # The streamable-http transport resolved an in-flight tools/list
            # POST with CONNECTION_CLOSED (-32000): the upstream connection
            # dropped mid-request (e.g. a Cloudflare-flapped remote-http
            # endpoint). That is transient, so retry the whole paginated
            # discovery once with a fresh connection before failing. The
            # failure event was suppressed on the probe attempt and is only
            # recorded if the retry also fails.
            await self._stop_running_server_owned(key, expected=running, process_services=process_services)
            running = await self._ensure_running_owned(
                server_name=server_name,
                workspace=workspace,
                session_id=session_id,
                process_services=process_services,
            )
            starting_epoch = running.surface_epochs["tools"]
            sdk_tools = await self._list_tools_pages_owned(
                running,
                server_name=server_name,
                process_services=process_services,
                attempt=attempt,
            )
        server_descriptors: dict[str, McpToolDescriptor] = {}
        descriptors: list[McpToolDescriptor] = []
        metadata_bytes = 0
        for tool in sdk_tools:
            descriptor = self._descriptor_from_sdk_tool(server_name=server_name, tool=tool)
            if descriptor.tool_name in server_descriptors:
                raise ValueError(f"MCP[{server_name}]: tools/list returned a duplicate tool name")
            server_descriptors[descriptor.tool_name] = descriptor
            descriptors.append(descriptor)
            metadata_bytes += descriptor_payload_bytes(descriptor.as_payload())
            if metadata_bytes > _MAX_TOOL_METADATA_BYTES:
                raise ValueError(f"MCP[{server_name}]: tools/list metadata exceeds {_MAX_TOOL_METADATA_BYTES} bytes")
        discovered = tuple(descriptors)
        if self._running_servers.get(key) is not running:
            raise McpCallError(
                f"MCP[{server_name}]: connection was replaced during tools/list",
                boundary="in_flight",
                request_may_have_started=True,
            )
        if running.surface_epochs["tools"] != starting_epoch:
            raise McpCallError(
                f"MCP[{server_name}]: tools changed during discovery; retry the operation",
                boundary="in_flight",
                request_may_have_started=True,
            )
        self._tool_descriptors_by_server[key] = server_descriptors
        self._invalidated_tool_surfaces.discard(key)
        return discovered

    async def _list_tools_pages_owned(
        self,
        running: _RunningMcpServer,
        *,
        server_name: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
        suppress_failure_event_when: Callable[[Exception], bool] | None = None,
    ) -> list[Tool]:
        """Read every ``tools/list`` page, bounded by page and tool caps."""
        tools: list[Tool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(self._max_discovery_pages()):
            params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
            result = await self._call_sdk_owned(
                running,
                stage=McpCallStage.DISCOVERY,
                method="tools/list",
                operation=lambda params=params: running.session.list_tools(params=params),
                attempt=attempt,
                process_services=process_services,
                suppress_failure_event_when=suppress_failure_event_when,
            )
            tools.extend(result.tools)
            if len(tools) > _MAX_DISCOVERY_TOOLS:
                raise ValueError(f"MCP[{server_name}]: tools/list returned more than {_MAX_DISCOVERY_TOOLS} tools")
            next_cursor = result.next_cursor
            if next_cursor is None:
                return tools
            if next_cursor in seen_cursors:
                raise ValueError(f"MCP[{server_name}]: tools/list returned a repeated cursor; discovery did not complete")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ValueError(f"MCP[{server_name}]: tools/list exceeded {self._max_discovery_pages()} pages; discovery did not complete")

    async def _list_resources_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpResourceDescriptor, ...]:
        if self._configuration.servers.get(server_name) is None:
            message = f"MCP[{server_name}]: server not found in configuration. Available servers: {list(self._configuration.servers.keys())}"
            self._set_server_state_owned(key=(session_id, server_name), status="failed", error=message)
            raise ValueError(message)
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )
        return await self._list_resource_pages_owned(running, server_name=server_name, process_services=process_services, attempt=attempt)

    async def _list_resource_pages_owned(
        self,
        running: _RunningMcpServer,
        *,
        server_name: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpResourceDescriptor, ...]:
        """Read every resources/list page without caching or exposing remote cursors."""
        resources: list[McpResourceDescriptor] = []
        seen_uris: set[str] = set()
        seen_cursors: set[str] = set()
        metadata_bytes = 0
        cursor: str | None = None
        for _ in range(self._max_discovery_pages()):
            params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
            result = await self._call_sdk_owned(
                running,
                stage=McpCallStage.RESOURCE,
                method="resources/list",
                operation=lambda params=params: running.session.list_resources(params=params),
                attempt=attempt,
                process_services=process_services,
            )
            try:
                raw_resources = result.resources
                if not isinstance(raw_resources, list | tuple):
                    raise ValueError("resources/list resources must be an array")
                for raw_resource in raw_resources:
                    descriptor = resource_descriptor(server_name=server_name, resource=raw_resource)
                    if descriptor.uri in seen_uris:
                        raise ValueError("resources/list returned a duplicate resource URI")
                    seen_uris.add(descriptor.uri)
                    resources.append(descriptor)
                    metadata_bytes += descriptor_payload_bytes(descriptor.as_payload())
                    if len(resources) > MAX_DISCOVERY_RESOURCES:
                        raise ValueError(f"resources/list returned more than {MAX_DISCOVERY_RESOURCES} resources")
                    if metadata_bytes > MAX_RESOURCE_METADATA_BYTES:
                        raise ValueError(f"resources/list metadata exceeds {MAX_RESOURCE_METADATA_BYTES} bytes")
                next_cursor = result.next_cursor
                if next_cursor is not None:
                    if not isinstance(next_cursor, str) or len(next_cursor) > MAX_RESOURCE_CURSOR_CHARS:
                        raise ValueError(f"resources/list cursor exceeds {MAX_RESOURCE_CURSOR_CHARS} characters or is not text")
                    if next_cursor in seen_cursors:
                        raise ValueError("resources/list returned a repeated cursor; discovery did not complete")
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                else:
                    return tuple(resources)
            except Exception as exc:
                raise McpCallError(
                    f"MCP[{server_name}]: invalid resources/list result after dispatch: {exc}",
                    boundary="in_flight",
                    request_may_have_started=True,
                ) from exc
        raise McpCallError(
            f"MCP[{server_name}]: resources/list exceeded {self._max_discovery_pages()} pages; discovery did not complete",
            boundary="in_flight",
            request_may_have_started=True,
        )

    async def _list_resource_templates_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpResourceTemplateDescriptor, ...]:
        if self._configuration.servers.get(server_name) is None:
            message = f"MCP[{server_name}]: server not found in configuration. Available servers: {list(self._configuration.servers.keys())}"
            self._set_server_state_owned(key=(session_id, server_name), status="failed", error=message)
            raise ValueError(message)
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )
        templates: list[McpResourceTemplateDescriptor] = []
        seen_templates: set[str] = set()
        seen_cursors: set[str] = set()
        metadata_bytes = 0
        cursor: str | None = None
        for _ in range(self._max_discovery_pages()):
            params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
            result = await self._call_sdk_owned(
                running,
                stage=McpCallStage.RESOURCE,
                method="resources/templates/list",
                operation=lambda params=params: running.session.list_resource_templates(params=params),
                attempt=attempt,
                process_services=process_services,
            )
            try:
                raw_templates = result.resource_templates
                if not isinstance(raw_templates, list | tuple):
                    raise ValueError("resources/templates/list resourceTemplates must be an array")
                for raw_template in raw_templates:
                    descriptor = resource_template_descriptor(server_name=server_name, template=raw_template)
                    if descriptor.uri_template in seen_templates:
                        raise ValueError("resources/templates/list returned a duplicate URI template")
                    seen_templates.add(descriptor.uri_template)
                    templates.append(descriptor)
                    metadata_bytes += descriptor_payload_bytes(descriptor.as_payload())
                    if len(templates) > MAX_DISCOVERY_RESOURCES:
                        raise ValueError(f"resources/templates/list returned more than {MAX_DISCOVERY_RESOURCES} templates")
                    if metadata_bytes > MAX_RESOURCE_METADATA_BYTES:
                        raise ValueError(f"resources/templates/list metadata exceeds {MAX_RESOURCE_METADATA_BYTES} bytes")
                next_cursor = result.next_cursor
                if next_cursor is None:
                    return tuple(templates)
                if not isinstance(next_cursor, str) or len(next_cursor) > MAX_RESOURCE_CURSOR_CHARS:
                    raise ValueError(f"resources/templates/list cursor exceeds {MAX_RESOURCE_CURSOR_CHARS} characters or is not text")
                if next_cursor in seen_cursors:
                    raise ValueError("resources/templates/list returned a repeated cursor; discovery did not complete")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            except Exception as exc:
                raise McpCallError(
                    f"MCP[{server_name}]: invalid resources/templates/list result after dispatch: {exc}",
                    boundary="in_flight",
                    request_may_have_started=True,
                ) from exc
        raise McpCallError(
            f"MCP[{server_name}]: resources/templates/list exceeded {self._max_discovery_pages()} pages; discovery did not complete",
            boundary="in_flight",
            request_may_have_started=True,
        )

    async def _list_prompts_for_server_owned(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None,
        attempt: _CallAttempt,
    ) -> tuple[McpPromptDescriptor, ...]:
        if self._configuration.servers.get(server_name) is None:
            message = f"MCP[{server_name}]: server not found in configuration. Available servers: {list(self._configuration.servers.keys())}"
            self._set_server_state_owned(key=(session_id, server_name), status="failed", error=message)
            raise ValueError(message)
        running = await self._ensure_running_owned(
            server_name=server_name,
            workspace=workspace,
            session_id=session_id,
            process_services=process_services,
        )
        key = (session_id, server_name)
        starting_epoch = running.surface_epochs["prompts"]
        prompts: list[McpPromptDescriptor] = []
        seen_prompts: set[str] = set()
        seen_cursors: set[str] = set()
        metadata_bytes = 0
        cursor: str | None = None
        for _ in range(self._max_discovery_pages()):
            params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
            result = await self._call_sdk_owned(
                running,
                stage=McpCallStage.PROMPT,
                method="prompts/list",
                operation=lambda params=params: running.session.list_prompts(params=params),
                attempt=attempt,
                process_services=process_services,
            )
            try:
                raw_prompts = result.prompts
                if not isinstance(raw_prompts, list | tuple):
                    raise ValueError("prompts/list prompts must be an array")
                for raw_prompt in raw_prompts:
                    descriptor = prompt_descriptor(server_name=server_name, prompt=raw_prompt)
                    if descriptor.name in seen_prompts:
                        raise ValueError("prompts/list returned a duplicate prompt name")
                    seen_prompts.add(descriptor.name)
                    prompts.append(descriptor)
                    metadata_bytes += descriptor_payload_bytes(descriptor.as_payload())
                    if len(prompts) > MAX_DISCOVERY_PROMPTS:
                        raise ValueError(f"prompts/list returned more than {MAX_DISCOVERY_PROMPTS} prompts")
                    if metadata_bytes > MAX_PROMPT_METADATA_BYTES:
                        raise ValueError(f"prompts/list metadata exceeds {MAX_PROMPT_METADATA_BYTES} bytes")
                next_cursor = result.next_cursor
                if next_cursor is None:
                    break
                if not isinstance(next_cursor, str) or len(next_cursor) > MAX_RESOURCE_CURSOR_CHARS:
                    raise ValueError(f"prompts/list cursor exceeds {MAX_RESOURCE_CURSOR_CHARS} characters or is not text")
                if next_cursor in seen_cursors:
                    raise ValueError("prompts/list returned a repeated cursor; discovery did not complete")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            except Exception as exc:
                raise McpCallError(
                    f"MCP[{server_name}]: invalid prompts/list result after dispatch: {exc}",
                    boundary="in_flight",
                    request_may_have_started=True,
                ) from exc
        else:
            raise McpCallError(
                f"MCP[{server_name}]: prompts/list exceeded {self._max_discovery_pages()} pages; discovery did not complete",
                boundary="in_flight",
                request_may_have_started=True,
            )
        if self._running_servers.get(key) is not running:
            raise McpCallError(
                f"MCP[{server_name}]: connection was replaced during prompts/list",
                boundary="in_flight",
                request_may_have_started=True,
            )
        if running.surface_epochs["prompts"] != starting_epoch:
            raise McpCallError(
                f"MCP[{server_name}]: prompts changed during discovery; retry the operation",
                boundary="in_flight",
                request_may_have_started=True,
            )
        discovered = tuple(prompts)
        self._prompt_descriptors_by_server[key] = {prompt.name: prompt for prompt in discovered}
        self._invalidated_prompt_surfaces.discard(key)
        return discovered
