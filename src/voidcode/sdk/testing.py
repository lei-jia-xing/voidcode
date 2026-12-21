"""Lightweight in-memory test doubles for plugin unit tests without booting Core or SQLite."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .commands import CommandDescriptor
from .invocation import ToolContext, ToolProgress
from .provider import AbortSignal, ProviderAbortSignal
from .resources import (
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceProcessStatus,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnavailable,
    ResourceUnsupported,
)
from .services import (
    ActiveOverlayEntry,
    ArtifactPage,
    ArtifactReference,
    ArtifactServices,
    ChildSessionSnapshot,
    ConfigSummary,
    HookCatalogEntry,
    ObserverCatalogEntry,
    ProcessOutput,
    SessionInfo,
)
from .services.processes import EvictedJob
from .tools import ToolDefinition
from .views import ViewCatalogEntry

__all__ = [
    "MemoryArtifactStore",
    "MemoryResourceReaderServices",
    "make_resource_caller",
    "make_tool_context",
]


@dataclass(frozen=True, slots=True)
class _EmptyHistoryPage:
    text: str = ""
    next_after_sequence: int = 0
    next_offset: int = 0
    truncated: bool = False


def make_tool_context(
    *,
    workspace: Path | None = None,
    session_id: str = "test-session",
    run_id: str = "test-run",
    invocation_id: str = "test-invocation",
    revision_id: str = "test-revision",
    actor: str = "test",
    logical_turn: str = "1",
    interactive: bool = True,
    abort_signal: ProviderAbortSignal | None = None,
    emit_tool_progress: Callable[[ToolProgress | Mapping[str, object]], None] | None = None,
) -> ToolContext:
    """Build a valid ``ToolContext`` with sensible defaults for unit tests."""
    return ToolContext(
        workspace=workspace if workspace is not None else Path.cwd(),
        session_id=session_id,
        run_id=run_id,
        invocation_id=invocation_id,
        revision_id=revision_id,
        actor=actor,
        logical_turn=logical_turn,
        interactive=interactive,
        abort_signal=abort_signal if abort_signal is not None else AbortSignal(),
        emit_tool_progress=emit_tool_progress,
    )


def make_resource_caller(
    *,
    workspace: Path | None = None,
    session_id: str = "test-session",
    revision_id: str = "test-revision",
    run_id: str = "test-run",
    abort_signal: ProviderAbortSignal | None = None,
) -> ResourceReadCaller:
    """Build a valid ``ResourceReadCaller`` with sensible defaults for unit tests."""
    return ResourceReadCaller(
        session_id=session_id,
        workspace=workspace if workspace is not None else Path.cwd(),
        revision_id=revision_id,
        run_id=run_id,
        abort_signal=abort_signal if abort_signal is not None else AbortSignal(),
    )


class MemoryArtifactStore(ArtifactServices):
    """In-memory ``ArtifactServices`` storing spilled artifacts and dispatching registered readers."""

    def __init__(
        self,
        *,
        readers: Sequence[ResourceReader] = (),
        caller: ResourceReadCaller | None = None,
        owner: str = "test-plugin",
        local_dir: Path | None = None,
    ) -> None:
        self._blobs: dict[str, tuple[bytes, str]] = {}
        self._readers: dict[str, ResourceReader] = {reader.scheme: reader for reader in readers}
        self._caller = caller if caller is not None else make_resource_caller()
        self._owner = owner
        self._local_dir = local_dir

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        entry = self._blobs.get(sha256)
        if entry is None:
            raise FileNotFoundError(f"artifact not found: {sha256}")
        raw, media_type = entry
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        chunk = raw[offset : offset + limit]
        ref = ArtifactReference(sha256=sha256, bytes=len(raw), media_type=media_type)
        return ArtifactPage(artifact=ref, offset=offset, data=chunk, eof=(offset + len(chunk)) >= len(raw))

    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        self._blobs[digest] = (raw, media_type)
        return ArtifactReference(sha256=digest, bytes=len(raw), media_type=media_type)

    def spill_artifact_stream(
        self,
        chunks: Iterable[bytes],
        *,
        media_type: str = "application/octet-stream",
    ) -> ArtifactReference:
        return self.spill_artifact(b"".join(chunks), media_type=media_type)

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        return tuple(reader.capabilities for _, reader in sorted(self._readers.items()))

    def _reader_services(self) -> MemoryResourceReaderServices:
        return MemoryResourceReaderServices(
            owner=self._owner,
            artifacts=self,
            local_dir=self._local_dir,
            capabilities=self.resource_capabilities(),
        )

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        reader = self._readers.get(request.scheme)
        if reader is None:
            raise ResourceUnavailable(f"no resource reader registered for scheme {request.scheme!r}")
        if request.byte_offset is not None and not reader.capabilities.byte_paging:
            raise ResourceUnsupported(f"{request.scheme}:// does not support byte paging")
        if (request.offset != 1 or request.limit is not None) and not reader.capabilities.line_paging:
            raise ResourceUnsupported(f"{request.scheme}:// does not support line paging")
        return reader.handler(request, self._caller, self._reader_services())

    def enumerate_resource(self, request: ResourceEnumRequest) -> ResourceEnumPage | None:
        reader = self._readers.get(request.scheme)
        if reader is None:
            raise ResourceUnavailable(f"no resource reader registered for scheme {request.scheme!r}")
        if reader.enumerate is None:
            raise ResourceUnsupported(f"{request.scheme}:// does not support enumeration")
        return reader.enumerate(request, self._caller, self._reader_services())

    def search_resource(self, request: ResourceSearchRequest) -> ResourceSearchPage | None:
        reader = self._readers.get(request.scheme)
        if reader is None:
            raise ResourceUnavailable(f"no resource reader registered for scheme {request.scheme!r}")
        handler = reader.require_search(request)
        return handler(request, self._caller, self._reader_services())


class MemoryResourceReaderServices(ResourceReaderServices):
    """Minimal read-only ``ResourceReaderServices`` double for direct reader unit tests."""

    def __init__(
        self,
        *,
        owner: str = "test-plugin",
        session_state: Mapping[str, object] | None = None,
        session_state_version: int = 0,
        workspace_state: Mapping[str, object] | None = None,
        workspace_state_version: int = 0,
        artifacts: MemoryArtifactStore | None = None,
        local_dir: Path | None = None,
        tools: Sequence[ToolDefinition] = (),
        tool_owners: Mapping[str, str] | None = None,
        commands: Sequence[CommandDescriptor] = (),
        providers: Sequence[str] = (),
        views: Sequence[ViewCatalogEntry] = (),
        queries: Sequence[str] = (),
        observers: Sequence[ObserverCatalogEntry] = (),
        hooks: Sequence[HookCatalogEntry] = (),
        overlays: Sequence[ActiveOverlayEntry] = (),
        read_only: bool = False,
        session_id: str = "test-session",
        revision_id: str = "test-revision",
        capabilities: Sequence[ResourceSchemeCaps] = (),
        child_snapshots: Sequence[ChildSessionSnapshot] = (),
    ) -> None:
        self._owner = owner
        self._session_state = session_state
        self._session_state_version = session_state_version
        self._workspace_state = workspace_state
        self._workspace_state_version = workspace_state_version
        self._artifacts = artifacts if artifacts is not None else MemoryArtifactStore(owner=owner, local_dir=local_dir)
        self._local_dir = local_dir
        self._tools = tuple(tools)
        self._tool_map = {tool.name: tool for tool in self._tools}
        self._tool_owners = dict(tool_owners) if tool_owners is not None else {tool.name: owner for tool in self._tools}
        self._commands = tuple(commands)
        self._providers = tuple(providers)
        self._views = tuple(views)
        self._queries = tuple(queries)
        self._observers = tuple(observers)
        self._hooks = tuple(hooks)
        self._overlays = tuple(overlays)
        self._read_only = read_only
        self._session_id = session_id
        self._revision_id = revision_id
        self._capabilities = tuple(capabilities)
        self._children = {snapshot.descendant.session_id: snapshot for snapshot in child_snapshots}

    @property
    def owner(self) -> str:
        return self._owner

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        if scope == "workspace":
            return self._workspace_state, self._workspace_state_version
        return self._session_state, self._session_state_version

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        return self._artifacts.read_artifact(sha256, offset=offset, limit=limit)

    def session_local_dir(self) -> Path | None:
        return self._local_dir

    def tool_definition(self, name: str) -> ToolDefinition | None:
        return self._tool_map.get(name)

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        return self._tools

    def tool_owner(self, name: str) -> str | None:
        return self._tool_owners.get(name)

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        return self._commands

    def list_providers(self) -> tuple[str, ...]:
        return self._providers

    def list_views(self) -> tuple[ViewCatalogEntry, ...]:
        return self._views

    def list_queries(self) -> tuple[str, ...]:
        return self._queries

    def list_observers(self) -> tuple[ObserverCatalogEntry, ...]:
        return self._observers

    def list_hooks(self) -> tuple[HookCatalogEntry, ...]:
        return self._hooks

    def list_overlays(self) -> tuple[ActiveOverlayEntry, ...]:
        return self._overlays

    def session_read_only(self) -> bool:
        return self._read_only

    def session_info(self) -> SessionInfo:
        return SessionInfo(
            session_id=self._session_id,
            status="idle",
            run_id=None,
            revision_id=self._revision_id,
            parent_session_id=None,
            root_session_id=self._session_id,
            depth=0,
            turn=0,
            last_event_sequence=0,
        )

    def config_summary(self) -> ConfigSummary:
        return ConfigSummary(
            model=None,
            reasoning_effort=None,
            approval_mode="ask",
            read_only=self._read_only,
            max_root_children=0,
            plugins=(),
        )

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        return self._capabilities

    def read_session_history(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        offset: int = 0,
        limit: int = 100,
    ) -> _EmptyHistoryPage:
        del session_id, after_sequence, offset, limit
        return _EmptyHistoryPage()

    def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
        return self._children.get(child_session_id)

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        return ()

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return ()

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        del stream, offset, limit
        raise KeyError(f"process not found: {process_id}")
