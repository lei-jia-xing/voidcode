"""LSP manager selection and request routing on the owner thread."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from voidcode.capabilities.workspace_queries import PositionEncoding
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import PluginServices, ProcessServices

from . import documents, protocol
from .contracts import ResolvedLspServerConfig
from .lsp_types import DiagnosticsBySource, LspDocumentState, RuntimeLspConfig
from .manager_state import LspConfigState, LspManagerState, LspServerState
from .owner import LspOwner
from .registry import derive_workspace_lsp_defaults
from .server_lifecycle import ServerLifecycle
from .server_registry import SessionScopedLspRegistry


@dataclass(frozen=True, slots=True)
class LspRequest:
    server_name: str | None
    method: str
    params: dict[str, object]
    workspace: Path
    session_id: str
    services: PluginServices
    abort_signal: ProviderAbortSignal | None = None


@dataclass(frozen=True, slots=True)
class LspRequestResult:
    response: dict[str, object]
    document_state: LspDocumentState | None = None
    position_encoding: PositionEncoding = "utf-16"


class LspManager(Protocol):
    @property
    def configuration(self) -> LspConfigState: ...

    def configuration_for(self, workspace: Path) -> LspConfigState: ...

    def current_state(self) -> LspManagerState: ...

    def request(self, request: LspRequest) -> LspRequestResult: ...

    def document_state(self, *, session_id: str, file_path: Path, workspace: Path) -> LspDocumentState | None: ...

    def reconcile_changes(
        self,
        *,
        session_id: str,
        workspace: Path,
        paths: Sequence[Path],
        deleted_paths: Sequence[Path],
        services: ProcessServices,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> dict[Path, DiagnosticsBySource]: ...

    def collect_pushed_diagnostics(
        self,
        *,
        session_id: str,
        workspace: Path,
        file_paths: Sequence[Path],
        services: ProcessServices,
    ) -> dict[Path, DiagnosticsBySource]: ...

    def shutdown(self) -> None: ...


class DisabledLspManager:
    def __init__(self, config: RuntimeLspConfig | None = None) -> None:
        self._configuration = LspConfigState.from_runtime_config(config)

    @property
    def configuration(self) -> LspConfigState:
        return self._configuration

    def configuration_for(self, workspace: Path) -> LspConfigState:
        _ = workspace
        return self._configuration

    def resolve(self, server_name: str) -> ResolvedLspServerConfig | None:
        return self._configuration.resolve(server_name)

    def current_state(self) -> LspManagerState:
        servers: dict[str, LspServerState] = {name: LspServerState(name=name) for name in self._configuration.servers}
        return LspManagerState(configuration=self._configuration, servers=servers)

    def request(self, request: LspRequest) -> LspRequestResult:
        _ = request
        raise ValueError("LSP runtime support is disabled")

    def document_state(self, *, session_id: str, file_path: Path, workspace: Path) -> LspDocumentState | None:
        _ = session_id, file_path, workspace
        return None

    def reconcile_changes(
        self,
        *,
        session_id: str,
        workspace: Path,
        paths: Sequence[Path],
        deleted_paths: Sequence[Path],
        services: ProcessServices,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> dict[Path, DiagnosticsBySource]:
        _ = session_id, workspace, paths, deleted_paths, services, abort_signal
        return {}

    def collect_pushed_diagnostics(
        self,
        *,
        session_id: str,
        workspace: Path,
        file_paths: Sequence[Path],
        services: ProcessServices,
    ) -> dict[Path, DiagnosticsBySource]:
        _ = session_id, workspace, file_paths, services
        return {}

    def shutdown(self) -> None:
        return None


_SESSION_SCOPED_LSP_REGISTRY = SessionScopedLspRegistry()


class ManagedLspManager:
    """Plugin-owned LSP servers; a handle whose work all runs on the LSP owner thread."""

    def __init__(self, config: RuntimeLspConfig) -> None:
        self._configuration = LspConfigState.from_runtime_config(config)
        self._lifecycle = ServerLifecycle(_SESSION_SCOPED_LSP_REGISTRY, self._configuration.servers)
        self._owner = LspOwner()
        self._shutdown_lock = threading.Lock()
        self._shutdown = False
        # An explicit plugin config owns the server set; without one the manager
        # derives workspace-safe defaults per workspace, like the runtime did.
        self._derive_servers = not config.servers
        self._derived_configurations: dict[Path, LspConfigState] = {}

    def configuration_for(self, workspace: Path) -> LspConfigState:
        """The server set one workspace resolves to (explicit config, else derived defaults)."""
        return self._owner.call(self._configuration_for_owned, workspace)

    def _configuration_for_owned(self, workspace: Path) -> LspConfigState:
        if not self._derive_servers:
            return self._configuration
        resolved_workspace = workspace.resolve()
        derived = self._derived_configurations.get(resolved_workspace)
        if derived is None:
            derived = LspConfigState.from_runtime_config(RuntimeLspConfig(enabled=True, servers=derive_workspace_lsp_defaults(resolved_workspace)))
            self._derived_configurations[resolved_workspace] = derived
            for server_name in derived.servers:
                self._lifecycle.register_server(server_name)
        return derived

    @property
    def configuration(self) -> LspConfigState:
        return self._configuration

    def current_state(self) -> LspManagerState:
        return self._owner.call(self._current_state_owned)

    def _current_state_owned(self) -> LspManagerState:
        return LspManagerState(
            mode="managed",
            configuration=self._configuration,
            servers=dict(self._lifecycle.server_states),
        )

    def request(self, request: LspRequest) -> LspRequestResult:
        return self._owner.call(self._request_owned, request)

    def _request_owned(self, request: LspRequest) -> LspRequestResult:
        configuration = self._configuration_for_owned(request.workspace)
        request_path = documents.request_file_path(request.params)
        server_name = request.server_name or configuration.default_server_name(request_path)
        if server_name is None:
            raise ValueError("no LSP server is configured")

        server_config = configuration.resolve(server_name)
        if server_config is None:
            raise ValueError(f"unknown LSP server: {server_name}")

        workspace_root = documents.workspace_root_for_request(
            workspace=request.workspace,
            server_config=server_config,
            request_path=request_path,
        )
        entry = self._lifecycle.ensure_running_owned(
            request.services,
            server_name=server_name,
            server_config=server_config,
            workspace_root=workspace_root,
            session_id=request.session_id,
            abort_signal=request.abort_signal,
        )
        running_server = entry.server
        document_path = documents.text_document_path(request.params)
        try:
            document_state = documents.synchronize_document(request.services, running_server, document_path) if document_path is not None else None
            response = protocol.send_request(
                request.services,
                running_server,
                method=request.method,
                params=request.params,
                server_name=server_name,
                abort_signal=request.abort_signal,
            )
        except (protocol.LspRuntimeError, TimeoutError) as failure:
            stopped = self._lifecycle.cancel_own_server_owned(request.services, entry, error=str(failure))
            if isinstance(failure, TimeoutError):
                stop_status = "the server was stopped" if stopped else "the server could not be confirmed stopped"
                raise ValueError(f"{failure}; {stop_status}") from failure
            raise
        return LspRequestResult(
            response=response,
            document_state=document_state,
            position_encoding=running_server.position_encoding,
        )

    def document_state(self, *, session_id: str, file_path: Path, workspace: Path) -> LspDocumentState | None:
        return self._owner.call(
            documents.document_state, self._lifecycle.running_servers, session_id=session_id, file_path=file_path, workspace=workspace
        )

    def reconcile_changes(
        self,
        *,
        session_id: str,
        workspace: Path,
        paths: Sequence[Path],
        deleted_paths: Sequence[Path],
        services: ProcessServices,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> dict[Path, DiagnosticsBySource]:
        return self._owner.call(
            self._reconcile_changes_owned,
            session_id=session_id,
            workspace=workspace,
            paths=tuple(paths),
            deleted_paths=tuple(deleted_paths),
            services=services,
            abort_signal=abort_signal,
        )

    def _reconcile_changes_owned(
        self,
        *,
        session_id: str,
        workspace: Path,
        paths: tuple[Path, ...],
        deleted_paths: tuple[Path, ...],
        services: ProcessServices,
        abort_signal: ProviderAbortSignal | None,
    ) -> dict[Path, DiagnosticsBySource]:
        _ = workspace
        collected: dict[Path, DiagnosticsBySource] = {}
        active = [entry for key, entry in self._lifecycle.running_servers.items() if key.session_id == session_id]
        if not active:
            return collected
        for del_path in deleted_paths:
            resolved_del = del_path.resolve()
            for entry in active:
                documents.reconcile_open_document(services, entry.server, resolved_del)
        retired: set[str] = set()
        for path in paths:
            resolved = path.resolve()
            uri = resolved.as_uri()
            for entry in active:
                srv = entry.server
                if srv.process_id in retired or not srv.config.matches_path(resolved) or not resolved.is_relative_to(srv.workspace_root):
                    continue
                if uri in srv.documents:
                    documents.reconcile_open_document(services, srv, resolved)
                else:
                    documents.synchronize_document(services, srv, resolved)
                protocol.drain_notifications(services, srv)
                try:
                    pull_resp = protocol.send_request(
                        services,
                        srv,
                        method="textDocument/diagnostic",
                        params={"textDocument": {"uri": uri}},
                        server_name=entry.key.server_name,
                        abort_signal=abort_signal,
                    )
                except (protocol.LspRuntimeError, TimeoutError) as failure:
                    if abort_signal is not None and abort_signal.cancelled:
                        return collected
                    # A hung or broken server would otherwise cost a full deadline per remaining path.
                    self._lifecycle.cancel_own_server_owned(services, entry, error=str(failure))
                    retired.add(srv.process_id)
                    continue
                except ValueError:
                    continue
                if pull_resp.get("error") is None:
                    pull_result = pull_resp.get("result")
                    if isinstance(pull_result, Mapping) and isinstance(pull_result.get("items"), list):
                        items = [dict(d) for d in pull_result["items"] if isinstance(d, Mapping)]
                        collected.setdefault(resolved, {}).setdefault(srv.process_id, []).extend(items)
                    continue
                if srv.seen_publish_diagnostics and uri in srv.diagnostics:
                    collected.setdefault(resolved, {}).setdefault(srv.process_id, []).extend(dict(d) for d in srv.diagnostics[uri])
        return collected

    def collect_pushed_diagnostics(
        self,
        *,
        session_id: str,
        workspace: Path,
        file_paths: Sequence[Path],
        services: ProcessServices,
    ) -> dict[Path, DiagnosticsBySource]:
        return self._owner.call(
            self._collect_pushed_diagnostics_owned,
            session_id=session_id,
            workspace=workspace,
            file_paths=tuple(file_paths),
            services=services,
        )

    def _collect_pushed_diagnostics_owned(
        self,
        *,
        session_id: str,
        workspace: Path,
        file_paths: tuple[Path, ...],
        services: ProcessServices,
    ) -> dict[Path, DiagnosticsBySource]:
        _ = workspace
        collected: dict[Path, DiagnosticsBySource] = {}
        active = [entry.server for key, entry in self._lifecycle.running_servers.items() if key.session_id == session_id]
        if not active or not file_paths:
            return collected
        for srv in active:
            protocol.drain_notifications(services, srv)
            for path in file_paths:
                resolved = path.resolve()
                uri = resolved.as_uri()
                if not srv.config.matches_path(resolved) or not resolved.is_relative_to(srv.workspace_root):
                    continue
                pushed = srv.diagnostics.get(uri)
                if pushed is not None:
                    collected.setdefault(resolved, {}).setdefault(srv.process_id, []).extend(dict(d) for d in pushed)
        return collected

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown:
                return
            self._shutdown = True
        try:
            self._owner.call(self._lifecycle.shutdown_owned)
        finally:
            self._owner.close()


def build_lsp_manager(config: RuntimeLspConfig | None) -> LspManager:
    configuration = LspConfigState.from_runtime_config(config)
    if configuration.configured_enabled is not True:
        return DisabledLspManager(config)
    # No configured servers is not a disable: the managed manager derives
    # workspace-safe defaults per workspace on first request and stays a no-op
    # (no process spawned) for a workspace that resolves to none.
    return ManagedLspManager(config or RuntimeLspConfig())
