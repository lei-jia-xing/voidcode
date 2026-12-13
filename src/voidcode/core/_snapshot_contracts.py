"""Shared contracts for core capability snapshots."""

from __future__ import annotations

from typing import Protocol

from .plugins import CatalogSnapshot, PluginRuntime


class ToolSnapshot(Protocol):
    """Snapshot fields needed to compose a session's visible tool catalog."""

    @property
    def revision_id(self) -> str: ...

    @property
    def catalog(self) -> CatalogSnapshot: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...
