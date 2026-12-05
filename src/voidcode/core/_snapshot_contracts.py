"""Shared contracts for core capability snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from ..sdk.tools import ToolDefinition
from .plugins import PluginRuntime


class ToolVisibilitySnapshot(Protocol):
    """Snapshot fields needed to compose a session's visible tool catalog."""

    @property
    def tools(self) -> tuple[ToolDefinition, ...]: ...

    @property
    def native_tools(self) -> Mapping[str, ToolDefinition]: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...
