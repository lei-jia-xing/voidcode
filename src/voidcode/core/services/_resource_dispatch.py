"""Read, list and search resources under the calling invocation's authority."""

from __future__ import annotations

from collections.abc import Callable

from voidcode.sdk.resources import (
    ResourceContractError,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnsupported,
)

from ..cancellation import _EventAbortSignal
from ._lease import ServiceLease
from ._reader_view import ResourceReaderServicesView


class ResourceDispatchServices(ServiceLease):
    """A reader borrows the caller's catalog and cancellation, never its write authority."""

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        self._active_lease()
        return self._runtime.resource_capabilities()

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        self._active_lease()
        self._check_hook("read_resource")
        reader, owner = self._runtime.resource_reader(request.scheme)
        caps = reader.capabilities
        if caps is not None:
            if not caps.line_paging and (request.offset != 1 or request.limit is not None):
                raise ResourceUnsupported(f"resource scheme {request.scheme!r} does not support line paging")
            if not caps.byte_paging and request.byte_offset is not None:
                raise ResourceUnsupported(f"resource scheme {request.scheme!r} does not support byte paging")
        return self._read_page(request, owner, reader.handler, ResourcePage)

    def enumerate_resource(self, request: ResourceEnumRequest) -> ResourceEnumPage | None:
        self._active_lease()
        self._check_hook("enumerate_resource")
        reader, owner = self._runtime.resource_reader(request.scheme)
        if reader.enumerate is None:
            raise ResourceUnsupported(f"resource scheme {request.scheme!r} does not support enumeration")
        return self._read_page(request, owner, reader.enumerate, ResourceEnumPage)

    def search_resource(self, request: ResourceSearchRequest) -> ResourceSearchPage | None:
        self._active_lease()
        self._check_hook("search_resource")
        reader, owner = self._runtime.resource_reader(request.scheme)
        if reader.search is None:
            raise ResourceUnsupported(f"resource scheme {request.scheme!r} does not support search")
        return self._read_page(request, owner, reader.search, ResourceSearchPage)

    def _read_page[
        RequestT: (ResourceReadRequest, ResourceEnumRequest, ResourceSearchRequest),
        PageT: (ResourcePage, ResourceEnumPage, ResourceSearchPage),
    ](
        self,
        request: RequestT,
        owner: str,
        handler: Callable[[RequestT, ResourceReadCaller, ResourceReaderServices], PageT | None],
        page_type: type[PageT],
    ) -> PageT | None:
        parent = self._active_lease()
        identity = parent.identity
        signal = _EventAbortSignal(self._runtime.cancel_event_for(parent))
        caller = ResourceReadCaller(
            session_id=identity.session_id,
            workspace=identity.workspace,
            revision_id=identity.revision_id,
            run_id=identity.run_id,
            abort_signal=signal,
        )
        lease = self._runtime._open_lease(
            owner=owner,
            session_id=identity.session_id,
            run_id=identity.run_id,
            invocation_id=identity.invocation_id,
            readonly=True,
            actor=identity.actor,
            workspace=identity.workspace,
            invocation_depth=identity.invocation_depth,
            origin_visible_tools=identity.origin_visible_tools,
            origin_readonly=identity.origin_readonly,
            abort_signal=signal,
            catalog=parent.catalog,
        )
        try:
            page = handler(request, caller, ResourceReaderServicesView(self._runtime, lease))
        finally:
            self._runtime._revoke_lease(lease)
        if page is None:
            return None
        if not isinstance(page, page_type):
            raise ResourceContractError(f"resource reader {request.scheme!r} must answer with a {page_type.__name__} or None")
        if isinstance(page, (ResourceEnumPage, ResourceSearchPage)):
            items = page.entries if isinstance(page, ResourceEnumPage) else page.matches
            if any(item.uri.partition("://")[0].lower() != request.scheme for item in items):
                raise ResourceContractError(f"resource reader {request.scheme!r} returned a URI outside its scheme")
            if request.limit is not None and len(items) > request.limit:
                raise ResourceContractError(f"resource reader {request.scheme!r} returned {len(items)} items for requested limit {request.limit}")
            if page.next_offset is not None and page.next_offset <= request.offset:
                raise ResourceContractError(
                    f"resource reader {request.scheme!r} returned non-advancing next_offset {page.next_offset} for request offset {request.offset}"
                )
        return page
