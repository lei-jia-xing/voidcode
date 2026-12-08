"""MCP manager selection and configuration-only behavior."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import ProviderAbortSignal

from .types import (
    McpCachedSurface,
    McpCallError,
    McpConfig,
    McpConfigState,
    McpManagerState,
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

    from .mcp_manager import ManagedMcpManager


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


def build_mcp_manager(config: McpConfig | None) -> DisabledMcpManager | ManagedMcpManager:
    """Load the transport runtime only for an enabled, configured server."""
    if config is None or not config.enabled or not config.servers:
        return DisabledMcpManager(config)

    from .mcp_manager import ManagedMcpManager

    return ManagedMcpManager(config)
