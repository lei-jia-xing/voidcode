"""MCP manager facade: configuration, public API, and factory."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import ProviderAbortSignal

from ._dispatch import _DispatchMixin
from ._runtime import _RunningMcpServer, _ServerRuntimeMixin
from ._session import _SessionMixin
from ._session import _validate_call_arguments_against_schema as _validate_call_arguments_against_schema
from ._session import _validate_input_schema as _validate_input_schema
from ._shutdown import _ShutdownMixin, _ShutdownSnapshot

if TYPE_CHECKING:
    from voidcode.sdk.services import ProcessServices

from .types import (
    McpCachedSurface,
    McpCallError,
    McpConfig,
    McpConfigState,
    McpManager,
    McpManagerState,
    McpPromptDescriptor,
    McpPromptResult,
    McpResourceDescriptor,
    McpResourceReadResult,
    McpResourceTemplateDescriptor,
    McpServerRuntimeState,
    McpToolCallResult,
    McpToolDescriptor,
)

DEFAULT_MCP_REQUEST_TIMEOUT_SECONDS = 30.0
_MAX_DISCOVERY_PAGES = 100
_SERVER_TEARDOWN_TIMEOUT_SECONDS = 10.0


def _configuration_digest(config: McpConfigState) -> str:
    servers = {
        name: {
            "transport": server.transport,
            "command": list(server.command),
            "env": dict(server.env),
            "url": server.url,
            "bearer_token_env": server.bearer_token_env,
            "headers": dict(sorted(server.headers.items())),
        }
        for name, server in sorted(config.servers.items())
    }
    payload = json_wire_object({"enabled": config.configured_enabled, "servers": servers})
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class DisabledMcpManager:
    def __init__(self, config: McpConfig | None = None) -> None:
        self._configuration = McpConfigState.from_config(config)
        self._configuration_digest = _configuration_digest(self._configuration)

    @property
    def configuration(self) -> McpConfigState:
        return self._configuration

    @property
    def configuration_digest(self) -> str:
        return self._configuration_digest

    def current_state(self) -> McpManagerState:
        return McpManagerState(configuration=self._configuration)

    def list_tools(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpToolDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

    def list_resources(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

    def list_resource_templates(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceTemplateDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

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
        _ = server_name, uri, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

    def list_prompts(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpPromptDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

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
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

    def cached_surface(self, *, workspace: Path, session_id: str) -> McpCachedSurface:
        _ = workspace, session_id
        return McpCachedSurface()

    def descriptor_for(self, *, server_name: str, tool_name: str, session_id: str) -> McpToolDescriptor | None:
        _ = server_name, tool_name, session_id
        return None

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
        _ = server_name, tool_name, arguments, workspace, session_id, process_services, abort_signal
        raise McpCallError("MCP support is disabled", boundary="pre_send", request_may_have_started=False)

    def shutdown(self) -> None:
        return None


class ManagedMcpManager(
    _ServerRuntimeMixin,
    _SessionMixin,
    _DispatchMixin,
    _ShutdownMixin,
):
    """Plugin-owned MCP lifecycle management backed by the official SDK."""

    def __init__(self, config: McpConfig) -> None:
        self._configuration = McpConfigState.from_config(config)
        self._configuration_digest = _configuration_digest(self._configuration)
        self._running_servers: dict[tuple[str, str], _RunningMcpServer] = {}
        self._server_states = {name: McpServerRuntimeState() for name in self._configuration.servers}
        self._request_timeout_seconds = config.request_timeout_seconds or DEFAULT_MCP_REQUEST_TIMEOUT_SECONDS
        self._tool_descriptors_by_server: dict[tuple[str, str], dict[str, McpToolDescriptor]] = {}
        self._prompt_descriptors_by_server: dict[tuple[str, str], dict[str, McpPromptDescriptor]] = {}
        self._invalidated_tool_surfaces: set[tuple[str, str]] = set()
        self._invalidated_prompt_surfaces: set[tuple[str, str]] = set()
        self._startup_lock = asyncio.Lock()
        self._shutdown_called = False
        self._shutdown_snapshot: _ShutdownSnapshot | None = None
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._serve_loop, name="mcp-loop", daemon=True)
        self._loop_thread.start()
        self._bridge_lock = threading.Lock()
        self._elicitation_bridges_by_id = {}
        self._claimed_elicitation_ids = set()

    def _max_discovery_pages(self) -> int:
        return _MAX_DISCOVERY_PAGES

    def _teardown_timeout_seconds(self) -> float:
        return _SERVER_TEARDOWN_TIMEOUT_SECONDS

    @property
    def configuration(self) -> McpConfigState:
        return self._configuration

    @property
    def configuration_digest(self) -> str:
        return self._configuration_digest

    def current_state(self) -> McpManagerState:
        return self._passive(self._current_state_owned, lambda snapshot: snapshot.state)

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

    def cached_surface(self, *, workspace: Path, session_id: str) -> McpCachedSurface:
        return self._passive(
            lambda: self._cached_surface_owned(workspace=workspace, session_id=session_id),
            lambda snapshot: snapshot.surface_for(session_id),
        )

    def descriptor_for(self, *, server_name: str, tool_name: str, session_id: str) -> McpToolDescriptor | None:
        return self._passive(
            lambda: self._descriptor_for_owned(server_name=server_name, tool_name=tool_name, session_id=session_id),
            lambda snapshot: snapshot.descriptor_for(session_id=session_id, server_name=server_name, tool_name=tool_name),
        )


def build_mcp_manager(config: McpConfig | None) -> McpManager:
    """Build a manager only when MCP is enabled and at least one server is configured."""
    if config is None:
        return DisabledMcpManager(None)
    state = McpConfigState.from_config(config)
    if state.configured_enabled is not True or not state.servers:
        return DisabledMcpManager(config)
    return ManagedMcpManager(config)
