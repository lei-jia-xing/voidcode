"""Narrow read-only view handed to resource-reader handlers."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from voidcode.sdk.resources import ResourceProcessStatus
from voidcode.sdk.services import ArtifactPage, ChildSessionSnapshot, EvictedJob, ProcessOutput, ProcessStream

from ..history_renderer import HistoryPage

if TYPE_CHECKING:
    from voidcode.sdk.commands import CommandDescriptor
    from voidcode.sdk.resources import ResourceSchemeCaps
    from voidcode.sdk.services import ActiveOverlayEntry, HookCatalogEntry, ObserverCatalogEntry, SessionInfo
    from voidcode.sdk.services._read_protocols import ConfigSummary
    from voidcode.sdk.tools import ToolDefinition
    from voidcode.sdk.views import ViewCatalogEntry

    from ..plugins import LeaseContext, PluginRuntime
    from . import RuntimeServices


class ResourceReaderServicesView:
    """The ``ResourceReaderServices`` protocol over one reader sub-lease.

    A thin wrapper, not a second implementation: narrow read methods delegate
    to the same ``RuntimeServices`` gates (lease liveness, lineage, visibility),
    and the sub-lease itself is read-only with no internal work. Staging,
    spawn, process-control, and network methods do not exist here.
    """

    def __init__(self, runtime: PluginRuntime, lease: LeaseContext) -> None:
        from . import RuntimeServices

        self._services: RuntimeServices = RuntimeServices(runtime, lease)

    @property
    def owner(self) -> str:
        return self._services.owner

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        return self._services.get_state(scope)

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        return self._services.read_artifact(sha256, offset=offset, limit=limit)

    def session_local_dir(self) -> Path | None:
        if self._services._runtime._local_root is None:
            return None
        return self._services.session_local_dir(create=False)

    def tool_definition(self, name: str) -> ToolDefinition | None:
        return self._services.tool_definition(name)

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        return self._services.list_tools()

    def tool_owner(self, name: str) -> str | None:
        return self._services.tool_owner(name)

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        return self._services.list_commands()

    def list_providers(self) -> tuple[str, ...]:
        return self._services.list_providers()

    def list_views(self) -> tuple[ViewCatalogEntry, ...]:
        return self._services.list_views()

    def list_queries(self) -> tuple[str, ...]:
        return self._services.list_queries()

    def list_observers(self) -> tuple[ObserverCatalogEntry, ...]:
        return self._services.list_observers()

    def list_hooks(self) -> tuple[HookCatalogEntry, ...]:
        return self._services.list_hooks()

    def list_overlays(self) -> tuple[ActiveOverlayEntry, ...]:
        return self._services.list_overlays()

    def session_read_only(self) -> bool:
        return self._services.session_read_only()

    def session_info(self) -> SessionInfo:
        return self._services.session_info()

    def config_summary(self) -> ConfigSummary:
        return self._services.config_summary()

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        return self._services.resource_capabilities()

    def read_session_history(self, session_id: str, *, after_sequence: int = 0, offset: int = 0, limit: int = 100) -> HistoryPage:
        return self._services.read_session_history(session_id, after_sequence=after_sequence, offset=offset, limit=limit)

    def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
        return self._services._read_child_snapshot(child_session_id)

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        return self._services._list_resource_processes()

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return self._services.list_evicted_processes()

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: ProcessStream = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        return self._services._read_resource_process_output(process_id, stream=stream, offset=offset, limit=limit)
