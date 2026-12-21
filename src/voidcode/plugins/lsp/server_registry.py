"""Server runtime records, session-scoped sharing, and lease bookkeeping."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from voidcode.capabilities.workspace_queries import PositionEncoding

from .contracts import ResolvedLspServerConfig


@dataclass(frozen=True, slots=True)
class OpenedLspDocument:
    version: int
    content_hash: str


@dataclass(slots=True)
class RunningLspServer:
    config: ResolvedLspServerConfig
    process_id: str
    workspace_root: Path
    stdout_cursor: int = 0
    initialized: bool = False
    next_request_id: int = 1
    position_encoding: PositionEncoding = "utf-16"
    document_sync_enabled: bool = False
    documents: dict[str, OpenedLspDocument] = field(default_factory=dict)
    diagnostics: dict[str, tuple[dict[str, object], ...]] = field(default_factory=dict)
    diagnostics_versions: dict[str, int | None] = field(default_factory=dict)
    seen_publish_diagnostics: bool = False


@dataclass(frozen=True, slots=True)
class LspRegistryKey:
    session_id: str
    server_name: str
    workspace_root: Path


@dataclass(slots=True, eq=False)
class SharedLspServer:
    """One acquired process. Its identity distinguishes replacements at the same key."""

    key: LspRegistryKey
    server: RunningLspServer
    ref_count: int = 1


class SessionScopedLspRegistry:
    """Share one server between managers for the same session, server name and root."""

    def __init__(self) -> None:
        self._entries: dict[LspRegistryKey, SharedLspServer] = {}
        self._lock = threading.Lock()

    def acquire(
        self,
        *,
        key: LspRegistryKey,
        config: ResolvedLspServerConfig,
        start: Callable[[str], RunningLspServer],
    ) -> tuple[SharedLspServer, Literal["started", "reused"]]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = SharedLspServer(key, start(f"lsp-{uuid.uuid4().hex[:12]}"))
                self._entries[key] = entry
                return entry, "started"
            if entry.server.config != config:
                raise ValueError(
                    "session-scoped LSP reuse rejected because the existing "
                    f"{key.server_name} server for {key.workspace_root} was started with "
                    "a different resolved configuration"
                )
            entry.ref_count += 1
            return entry, "reused"

    def release(self, entry: SharedLspServer, *, invalidate: bool = False) -> None:
        """A dead process cannot be reused, even while another manager holds it."""
        with self._lock:
            if self._entries.get(entry.key) is not entry:
                return
            entry.ref_count -= 1
            if invalidate or entry.ref_count == 0:
                del self._entries[entry.key]
