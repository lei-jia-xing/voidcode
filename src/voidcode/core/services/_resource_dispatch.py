"""Caller-bound PluginServices methods for resource capability discovery and dispatch."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from ._lease import ServiceLease

if TYPE_CHECKING:
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.resources import ResourceEnumPage, ResourceEnumRequest, ResourceSchemeCaps, ResourceSearchPage, ResourceSearchRequest


class _ResourceAbortSignal:
    """A provider abort-signal view that cannot clear its caller's cancellation event."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return "cancelled" if self.cancelled else None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        """Cancellation is monotonic here: a resource reader cannot uncancel its parent lease."""
        del reason
        if value:
            self._event.set()


class ResourceDispatchServices(ServiceLease):
    """Resource discovery and paging bound to one plugin invocation lease."""

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        """Return static capability declarations for the active runtime generation."""
        self._active_lease()
        return self._runtime.resource_capabilities()

    def _resource_context(self, method: str) -> ToolContext:
        from voidcode.sdk.invocation import ToolContext

        lease = self._active_lease()
        self._check_hook(method)
        return ToolContext(
            workspace=lease.identity.workspace,
            session_id=lease.identity.session_id,
            run_id=lease.identity.run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=lease.identity.revision_id,
            actor=lease.identity.actor,
            invocation_depth=lease.identity.invocation_depth,
            abort_signal=_ResourceAbortSignal(self._runtime.cancel_event_for(lease)),
        )

    def enumerate_resource(self, request: ResourceEnumRequest) -> ResourceEnumPage | None:
        """Enumerate one URI under the caller's session and a read-only provider sub-lease."""
        return self._runtime.enumerate_resource(request, context=self._resource_context("enumerate_resource"))

    def search_resource(self, request: ResourceSearchRequest) -> ResourceSearchPage | None:
        """Search one URI under the caller's session and a read-only provider sub-lease."""
        return self._runtime.search_resource(request, context=self._resource_context("search_resource"))
