"""MCP resource discovery/read contracts and bounded tool projection."""

from __future__ import annotations

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import BlobResourceContents, ListResourcesResult, ReadResourceResult, Resource, TextResourceContents

import voidcode.plugins.mcp._resources as resource_module
import voidcode.plugins.mcp._session as session_module
from tests.fixtures.fake_services import FakeServices
from tests.fixtures.png import rgb_png
from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import DisabledMcpManager, ManagedMcpManager
from voidcode.plugins.mcp.resource_tools import mcp_list_resource_templates_tool, mcp_list_resources_tool, mcp_read_resource_tool
from voidcode.plugins.mcp.types import (
    McpBlobResourceContents,
    McpCallError,
    McpManager,
    McpResourceDescriptor,
    McpResourceReadResult,
    McpTextResourceContents,
    McpToolCallResult,
    McpToolDescriptor,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactReference, ProcessServices
from voidcode.sdk.tools import (
    CompositeOutput,
    ConfirmedStop,
    MediaPart,
    OpaqueToolBody,
    TextPart,
    ToolCall,
    ToolEffect,
    ToolResult,
    UnconfirmedStop,
    composite_ordered_text,
)

_KEY = ("resource-session", "demo")


class _AbortSignal:
    """Minimal `ProviderAbortSignal` with a mutable cancelled flag."""

    def __init__(self, cancelled: bool = False) -> None:
        self._cancelled = cancelled
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self._cancelled = value
        self._reason = reason


def _resource(uri: str = "test://one", **kwargs: Any) -> Resource:
    return Resource.model_validate({"uri": uri, "name": kwargs.pop("name", "one"), **kwargs})


def _paged_manager(monkeypatch: pytest.MonkeyPatch, session: object) -> ManagedMcpManager:
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    running = SimpleNamespace(
        key=_KEY,
        server_name="demo",
        io_lock=asyncio.Lock(),
        session=session,
        process_id=None,
        transport=None,
        notification_token="resource-token",
        surface_epochs={"tools": 0, "prompts": 0},
    )

    async def install() -> None:
        manager._running_servers[_KEY] = running  # ty: ignore[invalid-assignment]
        manager._set_server_state_owned(key=_KEY, status="running")

    async def ensure(**_kwargs: object) -> object:
        return running

    async def terminate(_running: object) -> tuple[()]:
        return ()

    manager._submit(install())
    monkeypatch.setattr(manager, "_ensure_running_owned", ensure)
    monkeypatch.setattr(manager, "_terminate_running_server_owned", terminate)
    return manager


def test_list_resources_reads_all_pages_and_preserves_descriptors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cursors: list[str | None] = []

    class Session:
        async def list_resources(self, *, params=None):
            cursor = None if params is None else params.cursor
            cursors.append(cursor)
            if cursor is None:
                return ListResourcesResult(
                    resources=[
                        _resource("test://one", title="One", description="first", mime_type="text/plain", size=3, annotations={"audience": ["user"]})
                    ],
                    next_cursor="opaque/page-2",
                )
            return ListResourcesResult(resources=[_resource("test://two", name="two", meta={"private": True})])

    manager = _paged_manager(monkeypatch, Session())
    try:
        resources = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert cursors == [None, "opaque/page-2"]
        assert [resource.uri for resource in resources] == ["test://one", "test://two"]
        assert resources[0].as_payload()["mimeType"] == "text/plain"
        assert resources[0].as_payload()["annotations"] == {"audience": ["user"]}
        assert resources[1].as_payload()["_meta"] == {"private": True}
    finally:
        manager.shutdown()


def test_resource_list_is_not_cached_between_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = 0

    class Session:
        async def list_resources(self, *, params=None):
            nonlocal calls
            _ = params
            calls += 1
            return ListResourcesResult(resources=[_resource(f"test://{calls}")])

    manager = _paged_manager(monkeypatch, Session())
    try:
        first = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        second = manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert [resource.uri for resource in first] == ["test://1"]
        assert [resource.uri for resource in second] == ["test://2"]
        assert calls == 2
    finally:
        manager.shutdown()


def test_repeated_resource_cursor_is_an_in_flight_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        def __init__(self) -> None:
            self.page = 0

        async def list_resources(self, *, params=None):
            _ = params
            self.page += 1
            return ListResourcesResult(resources=[_resource(f"test://{self.page}")], next_cursor="again")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="repeated cursor") as caught:
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
    finally:
        manager.shutdown()


def test_resource_page_cap_is_an_in_flight_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(session_module, "_MAX_DISCOVERY_PAGES", 2)

    class Session:
        def __init__(self) -> None:
            self.page = 0

        async def list_resources(self, *, params=None):
            _ = params
            self.page += 1
            return ListResourcesResult(resources=[_resource(f"test://{self.page}")], next_cursor=f"page-{self.page}")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="exceeded 2 pages") as caught:
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
    finally:
        manager.shutdown()


def test_resource_list_failure_after_page_one_is_not_misclassified_as_pre_send(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def list_resources(self, *, params=None):
            if params is None:
                manager._running_servers.pop(_KEY)
                return ListResourcesResult(resources=[_resource("test://one")], next_cursor="page-2")
            raise AssertionError("stale page-two request must not be sent")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="connection was replaced") as caught:
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
    finally:
        manager.shutdown()


@pytest.mark.parametrize("cap_name", ["_MAX_DISCOVERY_ITEMS", "_MAX_DISCOVERY_METADATA_BYTES"])
def test_resource_count_and_metadata_caps_fail_visibly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cap_name: str) -> None:
    monkeypatch.setattr(session_module, cap_name, 1)

    class Session:
        async def list_resources(self, *, params=None):
            _ = params
            return ListResourcesResult(resources=[_resource("test://one", description="long description"), _resource("test://two")])

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="resources/list") as caught:
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
    finally:
        manager.shutdown()


def test_duplicate_resource_uri_fails_instead_of_aliasing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def list_resources(self, *, params=None):
            _ = params
            return ListResourcesResult(resources=[_resource("test://same", name="first"), _resource("test://same", name="second")])

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="duplicate resource URI"):
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
    finally:
        manager.shutdown()


@pytest.mark.parametrize(
    "resource",
    [
        Resource.model_construct(uri="test://bad\nuri", name="bad"),
        Resource.model_construct(uri="test://bad", name="bad", mime_type="not a mime"),
        Resource.model_construct(uri="test://bad", name="bad", size=-1),
        Resource.model_construct(uri="test://bad", name="x" * 1025),
    ],
)
def test_malformed_resource_descriptor_is_typed_in_flight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resource: Resource) -> None:
    class Session:
        async def list_resources(self, *, params=None):
            _ = params
            return ListResourcesResult(resources=[resource])

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="invalid resources/list result") as caught:
            manager.list_resources(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.request_may_have_started is True
    finally:
        manager.shutdown()


def test_read_resource_preserves_exact_uri_and_mixed_content_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    exact_uri = "CUSTOM://Path/%2f?Q=A%20B#Fragment"
    calls: list[str] = []

    class Session:
        async def read_resource(self, uri):
            calls.append(uri)
            return ReadResourceResult(
                contents=[
                    TextResourceContents(uri="returned://text", text="hello", mime_type="text/plain"),
                    BlobResourceContents(uri="returned://blob", blob=base64.b64encode(b"\x00\xff").decode(), mime_type="application/octet-stream"),
                ]
            )

    manager = _paged_manager(monkeypatch, Session())
    try:
        result = manager.read_resource(server_name="demo", uri=exact_uri, workspace=tmp_path, session_id=_KEY[0])
        assert calls == [exact_uri]
        assert [type(item) for item in result.contents] == [McpTextResourceContents, McpBlobResourceContents]
        assert result.contents[0].uri == "returned://text"
        blob_contents = result.contents[1]
        assert isinstance(blob_contents, McpBlobResourceContents)
        assert blob_contents.blob == b"\x00\xff"
    finally:
        manager.shutdown()


def test_read_resource_allows_empty_contents(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def read_resource(self, uri):
            _ = uri
            return ReadResourceResult(contents=[])

    manager = _paged_manager(monkeypatch, Session())
    try:
        assert manager.read_resource(server_name="demo", uri="test://empty", workspace=tmp_path, session_id=_KEY[0]).contents == ()
    finally:
        manager.shutdown()


@pytest.mark.parametrize(
    "result",
    [
        ReadResourceResult(contents=[BlobResourceContents(uri="test://bad", blob="not base64!")]),
        SimpleNamespace(result_type="input_required", contents=[]),
        SimpleNamespace(result_type="complete", contents=[object()]),
    ],
)
def test_invalid_read_result_is_typed_in_flight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: object) -> None:
    class Session:
        async def read_resource(self, uri):
            _ = uri
            return result

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="invalid resources/read result") as caught:
            manager.read_resource(server_name="demo", uri="test://bad", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert caught.value.request_may_have_started is True
    finally:
        manager.shutdown()


def test_resource_aggregate_content_cap_is_enforced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(resource_module, "MAX_RESOURCE_CONTENT_BYTES", 4)

    class Session:
        async def read_resource(self, uri):
            _ = uri
            return ReadResourceResult(
                contents=[
                    TextResourceContents(uri="test://one", text="abc"),
                    TextResourceContents(uri="test://two", text="def"),
                ]
            )

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="aggregate bytes"):
            manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id=_KEY[0])
    finally:
        manager.shutdown()


def test_invalid_resource_uri_is_rejected_before_dispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def read_resource(self, uri):
            raise AssertionError(f"invalid URI reached session: {uri!r}")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="control characters") as caught:
            manager.read_resource(server_name="demo", uri="test://bad\nuri", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "pre_send"
        assert caught.value.request_may_have_started is False
    finally:
        manager.shutdown()


def test_pre_aborted_resource_read_never_starts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    class Session:
        async def read_resource(self, uri):
            calls.append(uri)
            return ReadResourceResult(contents=[])

    manager = _paged_manager(monkeypatch, Session())
    abort = _AbortSignal(cancelled=True)
    try:
        with pytest.raises(McpCallError) as caught:
            manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id=_KEY[0], abort_signal=abort)
        assert caught.value.boundary == "pre_send"
        assert caught.value.cancelled is True
        assert calls == []
    finally:
        manager.shutdown()


def test_in_flight_resource_read_abort_is_prompt_and_unconfirmed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    started = Event()

    class Session:
        async def read_resource(self, uri):
            _ = uri
            started.set()
            await asyncio.Event().wait()

    manager = _paged_manager(monkeypatch, Session())
    abort = _AbortSignal()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                manager.read_resource,
                server_name="demo",
                uri="test://slow",
                workspace=tmp_path,
                session_id=_KEY[0],
                abort_signal=abort,
            )
            assert started.wait(timeout=5)
            abort.set_cancelled(True)
            with pytest.raises(McpCallError) as caught:
                future.result(timeout=2)
        assert caught.value.boundary == "cancelled"
        assert caught.value.request_may_have_started is True
        assert caught.value.cancelled is True
    finally:
        manager.shutdown()


def test_recoverable_resource_error_keeps_connection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = 0

    class Session:
        async def read_resource(self, uri):
            nonlocal calls
            _ = uri
            calls += 1
            raise MCPError(-32602, "invalid params")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="invalid params") as caught:
            manager.read_resource(server_name="demo", uri="test://bad", workspace=tmp_path, session_id=_KEY[0])
        assert caught.value.boundary == "in_flight"
        assert manager.current_state().servers["demo"].status == "running"
        assert calls == 1
    finally:
        manager.shutdown()


def test_unrecoverable_resource_error_retires_connection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Session:
        async def read_resource(self, uri):
            _ = uri
            raise RuntimeError("connection lost")

    manager = _paged_manager(monkeypatch, Session())
    try:
        with pytest.raises(McpCallError, match="connection lost"):
            manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id=_KEY[0])
        assert manager.current_state().servers["demo"].status == "failed"
    finally:
        manager.shutdown()


def test_disabled_manager_rejects_resource_operations(tmp_path: Path) -> None:
    manager = DisabledMcpManager()
    with pytest.raises(McpCallError, match="disabled") as listed:
        manager.list_resources(server_name="demo", workspace=tmp_path, session_id="s")
    with pytest.raises(McpCallError, match="disabled") as read:
        manager.read_resource(server_name="demo", uri="test://one", workspace=tmp_path, session_id="s")
    assert listed.value.request_may_have_started is read.value.request_may_have_started is False


class Services(FakeServices):
    """In-memory plugin services retaining spilled artifacts for assertions."""


class ResourceManager(DisabledMcpManager):
    def __init__(self, *, resources: tuple[McpResourceDescriptor, ...] = (), result: McpResourceReadResult | None = None) -> None:
        super().__init__()
        self.resources = resources
        self.result = result or McpResourceReadResult(())
        self.read_uri: str | None = None

    def list_resources(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        return self.resources

    def read_resource(
        self,
        *,
        server_name: str,
        uri: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpResourceReadResult:
        _ = server_name, workspace, session_id, process_services, abort_signal
        self.read_uri = uri
        return self.result

    def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult:
        _ = server_name, tool_name, arguments, workspace, session_id, process_services, abort_signal
        raise AssertionError("resource operation dispatched a tool call")

    def descriptor_for(self, *, server_name: str, tool_name: str, session_id: str) -> McpToolDescriptor | None:
        _ = server_name, tool_name, session_id
        return None


def _invoke(tmp_path: Path, manager: McpManager, arguments: dict[str, object]) -> tuple[ToolResult, Services]:
    services = Services()
    tool_factory = mcp_read_resource_tool if "uri" in arguments else mcp_list_resources_tool
    registered = tool_factory(manager=manager)
    result = registered.invoke(
        ToolCall(registered.definition.name, arguments),
        context=ToolContext(workspace=tmp_path, session_id="s", run_id="r", invocation_id="i", revision_id="v", actor="model"),
        services=services,
    )
    return result, services


def test_tool_resource_list_is_bounded_but_complete_artifact_is_retained(tmp_path: Path) -> None:
    resources = tuple(
        McpResourceDescriptor(server_name="demo", uri=f"test://{index}", name=f"resource-{index}", description="private detail" * 100)
        for index in range(150)
    )
    result, services = _invoke(tmp_path, ResourceManager(resources=resources), {"server": "demo"})
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    text = composite_ordered_text(result.output)
    assert "showing 100/150" in text
    assert len(text.encode()) < 40 * 1024
    assert "private detail" not in text
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    document = json.loads(services.artifacts[reference.sha256])
    assert len(document["resources"]) == 150
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["resource_count"] == 150
    assert result.output.bounds.truncated is True
    assert body.as_payload()["truncated"] is True


def test_tool_empty_resource_list_is_explicit_success(tmp_path: Path) -> None:
    result, services = _invoke(tmp_path, ResourceManager(), {"server": "demo"})
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    assert "[no resources]" in composite_ordered_text(result.output)
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    assert json.loads(services.artifacts[reference.sha256])["resources"] == []
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["resource_count"] == 0
    assert result.output.bounds.truncated is False


def test_tool_resource_read_projects_mixed_contents_in_order(tmp_path: Path) -> None:
    payload = b"\x00\xff"
    manager = ResourceManager(
        result=McpResourceReadResult(
            (
                McpTextResourceContents(uri="returned://text", text="hello", mime_type="text/plain"),
                McpBlobResourceContents(uri="returned://blob", blob=payload, mime_type="application/octet-stream"),
            )
        )
    )
    result, services = _invoke(tmp_path, manager, {"server": "demo", "uri": "CUSTOM://Exact"})
    assert result.status == "ok"
    assert manager.read_uri == "CUSTOM://Exact"
    assert isinstance(result.output, CompositeOutput)
    assert [type(part) for part in result.output.parts] == [TextPart, TextPart, MediaPart]
    assert "hello" in composite_ordered_text(result.output)
    media = result.output.parts[2]
    assert isinstance(media, MediaPart)
    assert services.artifacts[media.reference.sha256] == payload
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    document = json.loads(services.artifacts[reference.sha256])
    assert document["uri"] == "CUSTOM://Exact"
    assert document["contents"][1]["blob"] == base64.b64encode(payload).decode()
    assert result.output.bounds.truncated is False


def test_tool_large_resource_text_uses_full_text_reference(tmp_path: Path) -> None:
    text = "é" * 40_000
    manager = ResourceManager(result=McpResourceReadResult((McpTextResourceContents(uri="test://large", text=text),)))
    result, services = _invoke(tmp_path, manager, {"server": "demo", "uri": "test://large"})
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    part = result.output.parts[1]
    assert isinstance(part, TextPart)
    assert part.reference is not None
    assert len(part.text.encode()) < 17 * 1024
    assert services.artifacts[part.reference.sha256] == text.encode()
    assert part.reference.media_type == "text/plain; charset=utf-8"
    assert result.output.bounds.truncated is True
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["truncated"] is True


def test_tool_many_resource_contents_use_bounded_inline_preview(tmp_path: Path) -> None:
    contents = tuple(McpTextResourceContents(uri=f"test://{index}", text="x") for index in range(100))
    manager = ResourceManager(result=McpResourceReadResult(contents))
    result, services = _invoke(tmp_path, manager, {"server": "demo", "uri": "test://many"})
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    text = composite_ordered_text(result.output)
    assert "showing 64/100" in text
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    assert len(json.loads(services.artifacts[reference.sha256])["contents"]) == 100
    assert result.output.bounds.truncated is True
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["truncated"] is True


def test_tool_empty_resource_read_is_success_with_full_json(tmp_path: Path) -> None:
    result, services = _invoke(tmp_path, ResourceManager(), {"server": "demo", "uri": "test://empty"})
    assert result.status == "ok"
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    assert json.loads(services.artifacts[reference.sha256])["contents"] == []
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["content_count"] == 0


def test_tool_resource_raster_is_fully_validated(tmp_path: Path) -> None:
    data = rgb_png(2, 2)
    manager = ResourceManager(result=McpResourceReadResult((McpBlobResourceContents(uri="test://image", blob=data, mime_type="image/png"),)))
    result, services = _invoke(tmp_path, manager, {"server": "demo", "uri": "test://image"})
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    media = result.output.parts[1]
    assert isinstance(media, MediaPart)
    assert services.artifacts[media.reference.sha256] == data


def test_tool_invalid_resource_raster_keeps_raw_result_and_fails_partially(tmp_path: Path) -> None:
    data = rgb_png(2, 2)[:-10]
    manager = ResourceManager(result=McpResourceReadResult((McpBlobResourceContents(uri="test://image", blob=data, mime_type="image/png"),)))
    result, services = _invoke(tmp_path, manager, {"server": "demo", "uri": "test://image"})
    assert result.status == "error"
    assert isinstance(result.execution, UnconfirmedStop)
    assert result.output.bounds.partial is True
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    document = json.loads(services.artifacts[reference.sha256])
    assert base64.b64decode(document["contents"][0]["blob"]) == data


def test_tool_resource_manager_failure_uses_operation_identity(tmp_path: Path) -> None:
    class FailingManager(ResourceManager):
        def read_resource(
            self,
            *,
            server_name: str,
            uri: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None = None,
            abort_signal: ProviderAbortSignal | None = None,
        ) -> McpResourceReadResult:
            _ = server_name, uri, workspace, session_id, process_services, abort_signal
            raise McpCallError("read failed", boundary="in_flight", request_may_have_started=True)

    result, _ = _invoke(tmp_path, FailingManager(), {"server": "demo", "uri": "test://one"})
    assert result.status == "error"
    assert isinstance(result.execution, UnconfirmedStop)
    assert result.tool_name == "mcp_read_resource"
    body = result.body
    assert isinstance(body, OpaqueToolBody)
    assert body.as_payload()["uri"] == "test://one"


def test_tool_resource_pre_send_failure_is_confirmed(tmp_path: Path) -> None:
    class FailingManager(ResourceManager):
        def list_resources(
            self,
            *,
            server_name: str,
            workspace: Path,
            session_id: str,
            process_services: ProcessServices | None = None,
            abort_signal: ProviderAbortSignal | None = None,
        ) -> tuple[McpResourceDescriptor, ...]:
            _ = server_name, workspace, session_id, process_services, abort_signal
            raise McpCallError("not sent", boundary="pre_send", request_may_have_started=False)

    result, _ = _invoke(tmp_path, FailingManager(), {"server": "demo"})
    assert result.status == "error"
    assert isinstance(result.execution, ConfirmedStop)
    assert result.tool_name == "mcp_list_resources"


def test_mcp_resource_tools_omit_write_while_preserving_execute_and_network() -> None:
    for tool_factory in (mcp_list_resources_tool, mcp_list_resource_templates_tool, mcp_read_resource_tool):
        registered = tool_factory(manager=ResourceManager())
        assert registered.definition.effects == frozenset({ToolEffect.READ, ToolEffect.NETWORK, ToolEffect.EXECUTE})
        assert registered.definition.replay_policy == "never"
