"""Narrow passive view handed to plugin tool sources."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from voidcode.sdk.services import ArtifactPage, SessionInfo

if TYPE_CHECKING:
    from ..plugins import LeaseContext, PluginRuntime
    from . import RuntimeServices


class ToolSourceServicesView:
    """Read-only state/artifact access under one catalog-contribution lease."""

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

    def session_info(self) -> SessionInfo:
        return self._services.session_info()
