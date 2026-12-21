"""Language-server acquisition, initialization, failure handling, and retirement."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.capabilities.workspace_queries import PositionEncoding, is_position_encoding
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ProcessServices

from .contracts import ResolvedLspServerConfig
from .manager_state import LspServerState
from .protocol import LspProtocolError, send_notification, send_request
from .server_registry import (
    LspRegistryKey,
    RunningLspServer,
    SessionScopedLspRegistry,
    SharedLspServer,
)

if TYPE_CHECKING:
    from cattrs import Converter

logger = logging.getLogger(__name__)


class ServerLifecycle:
    """Own one reference per active server on the manager thread."""

    def __init__(self, registry: SessionScopedLspRegistry, server_names: Iterable[str]) -> None:
        self._registry = registry
        self.server_states: dict[str, LspServerState] = {name: LspServerState(name=name) for name in server_names}
        self.running_servers: dict[LspRegistryKey, SharedLspServer] = {}

    @cached_property
    def _converter(self) -> Converter:
        from lsprotocol import converters

        return converters.get_converter()

    def register_server(self, server_name: str) -> None:
        self.server_states.setdefault(server_name, LspServerState(name=server_name))

    def ensure_running_owned(
        self,
        services: ProcessServices,
        *,
        server_name: str,
        server_config: ResolvedLspServerConfig,
        workspace_root: Path,
        session_id: str,
        abort_signal: ProviderAbortSignal | None,
    ) -> SharedLspServer:
        key = LspRegistryKey(session_id, server_name, workspace_root)
        current = self.running_servers.get(key)
        if current is not None:
            if self.service_answers(services, current.server):
                return current
            del self.running_servers[key]
            self._registry.release(current, invalidate=True)

        def start(process_id: str) -> RunningLspServer:
            return self.start_running_server(
                services,
                process_id=process_id,
                server_name=server_name,
                server_config=server_config,
                workspace_root=workspace_root,
                abort_signal=abort_signal,
            )

        self.server_states[server_name] = LspServerState(name=server_name, status="starting")
        while True:
            try:
                entry, outcome = self._registry.acquire(key=key, config=server_config, start=start)
            except ValueError as exc:
                self.mark_failed(server_name=server_name, error=str(exc))
                raise
            if outcome == "started" or self.service_answers(services, entry.server):
                self.running_servers[key] = entry
                self.server_states[server_name] = LspServerState(name=server_name, status="running")
                return entry
            self._registry.release(entry, invalidate=True)

    @staticmethod
    def service_answers(services: ProcessServices, running_server: RunningLspServer) -> bool:
        try:
            page = services.read_process_output(running_server.process_id, stream="stdout", offset=running_server.stdout_cursor, limit=1)
        except ValueError:
            return False
        return page.running

    def cancel_own_server_owned(self, services: ProcessServices, entry: SharedLspServer, *, error: str) -> bool:
        """Stop the failing process without retiring a newer server at the same key."""
        server = entry.server
        try:
            stopped = services.cancel_process(server.process_id)
        except ValueError:
            stopped = False
        server.documents.clear()
        server.initialized = False
        server.stdout_cursor = 0
        if self.running_servers.get(entry.key) is entry:
            del self.running_servers[entry.key]
            self._registry.release(entry, invalidate=True)
            name = entry.key.server_name
            self.mark_failed(server_name=name, error=error if stopped else f"{error}; LSP server {name} could not be confirmed stopped")
        return stopped

    def shutdown_owned(self) -> None:
        # The host retires the processes. Other managers may still hold references.
        for entry in self.running_servers.values():
            self._registry.release(entry)
        self.running_servers.clear()

    def start_running_server(
        self,
        services: ProcessServices,
        *,
        process_id: str,
        server_name: str,
        server_config: ResolvedLspServerConfig,
        workspace_root: Path,
        abort_signal: ProviderAbortSignal | None,
    ) -> RunningLspServer:
        try:
            services.spawn_query_service_process(
                list(server_config.command),
                cwd=workspace_root,
                process_id=process_id,
            )
        except (ValueError, PermissionError, OSError) as exc:
            message = self.startup_failure_message(
                server_name=server_name,
                server_config=server_config,
                details=str(exc),
            )
            logger.error(
                "%s (workspace=%s, command=%s)",
                message,
                workspace_root,
                list(server_config.command),
            )
            raise ValueError(message) from exc

        running_server = RunningLspServer(
            config=server_config,
            process_id=process_id,
            workspace_root=workspace_root,
        )
        try:
            self.initialize_server(services, running_server, server_name=server_name, abort_signal=abort_signal)
        except Exception:
            try:
                stopped = services.cancel_process(process_id)
            except ValueError:
                stopped = False
            if not stopped:
                current = self.server_states.get(server_name)
                detail = current.last_error if current is not None and current.last_error else f"LSP initialize failed for {server_name}"
                self.mark_failed(
                    server_name=server_name,
                    error=f"{detail}; LSP server {server_name} could not be confirmed stopped",
                )
            raise
        return running_server

    def initialize_server(
        self,
        services: ProcessServices,
        running_server: RunningLspServer,
        *,
        server_name: str,
        abort_signal: ProviderAbortSignal | None,
    ) -> None:
        from lsprotocol import types as lsp_types

        init_params = lsp_types.InitializeParams(
            process_id=os.getpid(),
            client_info=lsp_types.ClientInfo(name="voidcode", version="0.1.0"),
            locale="zh-CN",
            root_uri=running_server.workspace_root.as_uri(),
            workspace_folders=[
                lsp_types.WorkspaceFolder(
                    uri=running_server.workspace_root.as_uri(),
                    name=running_server.workspace_root.name or str(running_server.workspace_root),
                )
            ],
            capabilities=lsp_types.ClientCapabilities(
                general=lsp_types.GeneralClientCapabilities(position_encodings=["utf-16", "utf-8", "utf-32"]),
            ),
            initialization_options=(dict(running_server.config.init_options) if running_server.config.init_options else None),
        )
        try:
            response = send_request(
                services,
                running_server,
                method="initialize",
                params=self._converter.unstructure(
                    init_params,
                    unstructure_as=lsp_types.InitializeParams,
                ),
                server_name=server_name,
                abort_signal=abort_signal,
            )
        except (ValueError, TimeoutError) as exc:
            message = f"LSP initialize failed for {server_name}: {exc}"
            self.mark_failed(server_name=server_name, error=message)
            raise

        init_error = response.get("error")
        if init_error is not None:
            message = f"LSP initialize failed for {server_name}: {init_error}"
            self.mark_failed(server_name=server_name, error=message)
            raise ValueError(message)
        init_result = response.get("result")
        server_capabilities = init_result.get("capabilities") if isinstance(init_result, dict) else None
        if not isinstance(server_capabilities, dict):
            raise LspProtocolError(f"LSP initialize response from {server_name} requires a capabilities object")
        raw_position_encoding = server_capabilities.get("positionEncoding")
        if raw_position_encoding is None:
            position_encoding: PositionEncoding = "utf-16"
        elif is_position_encoding(raw_position_encoding):
            position_encoding = raw_position_encoding
        else:
            raise ValueError(f"LSP server {server_name} selected unsupported position encoding: {raw_position_encoding}")
        running_server.position_encoding = position_encoding

        text_sync = server_capabilities.get("textDocumentSync")
        if isinstance(text_sync, dict):
            change = text_sync.get("change")
            running_server.document_sync_enabled = (
                text_sync.get("openClose") is True and isinstance(change, int) and not isinstance(change, bool) and change in (1, 2)
            )
        else:
            running_server.document_sync_enabled = isinstance(text_sync, int) and not isinstance(text_sync, bool) and text_sync in (1, 2)
        send_notification(services, running_server, method="initialized", params={})

        if running_server.config.settings:
            send_notification(
                services,
                running_server,
                method="workspace/didChangeConfiguration",
                params={"settings": dict(running_server.config.settings)},
            )
        running_server.initialized = True
        self.server_states[server_name] = LspServerState(
            name=server_name,
            status="running",
        )

    def mark_failed(self, *, server_name: str, error: str) -> None:
        self.server_states[server_name] = LspServerState(
            name=server_name,
            status="failed",
            last_error=error,
        )

    @staticmethod
    def startup_failure_message(
        *,
        server_name: str,
        server_config: ResolvedLspServerConfig,
        details: str,
    ) -> str:
        binary_name = server_config.command[0] if server_config.command else server_name
        config_path = f"plugins.lsp.config.servers.{server_name}.command"
        return (
            f"failed to start LSP server {server_name}: {details}. "
            f"Ensure '{binary_name}' is installed and available on PATH, "
            f"or override '{config_path}' in the product configuration with a custom command."
        )
