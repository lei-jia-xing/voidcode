"""MCP resource-template discovery stays distinct from concrete resource reads."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import ListResourceTemplatesResult, ResourceTemplate

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.mcp import _mcp_config
from voidcode.plugins.mcp.mcp_manager import DisabledMcpManager, ManagedMcpManager
from voidcode.plugins.mcp.resource_tools import mcp_list_resource_templates_tool
from voidcode.plugins.mcp.types import McpCallError, McpResourceReadResult, McpResourceTemplateDescriptor
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactReference, ProcessServices
from voidcode.sdk.tools import CompositeOutput, ToolCall, composite_ordered_text

_KEY = ("template-session", "demo")


def _template(uri_template: str = "test://item/{item_id}", **kwargs: object) -> ResourceTemplate:
    return ResourceTemplate.model_validate({"uriTemplate": uri_template, "name": kwargs.pop("name", "item"), **kwargs})


def _manager(monkeypatch: pytest.MonkeyPatch, session: object) -> ManagedMcpManager:
    manager = ManagedMcpManager(_mcp_config({"servers": {"demo": {"command": ["unused"]}}}))
    running = SimpleNamespace(
        key=_KEY,
        server_name="demo",
        io_lock=asyncio.Lock(),
        session=session,
        process_id=None,
        transport=None,
        notification_token="template-token",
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


def test_list_resource_templates_reads_all_pages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cursors: list[str | None] = []

    class Session:
        async def list_resource_templates(self, *, params=None):
            cursor = None if params is None else params.cursor
            cursors.append(cursor)
            if cursor is None:
                return ListResourceTemplatesResult(
                    resource_templates=[_template(title="Item", mime_type="text/plain", annotations={"audience": ["user"]})],
                    next_cursor="opaque-page-2",
                )
            return ListResourceTemplatesResult(resource_templates=[_template("test://other/{name}", name="other")])

    manager = _manager(monkeypatch, Session())
    try:
        templates = manager.list_resource_templates(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
        assert cursors == [None, "opaque-page-2"]
        assert [template.uri_template for template in templates] == ["test://item/{item_id}", "test://other/{name}"]
        assert templates[0].as_payload()["mimeType"] == "text/plain"
        assert templates[0].as_payload()["annotations"] == {"audience": ["user"]}
    finally:
        manager.shutdown()


def test_template_discovery_rejects_duplicates_and_repeated_cursors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class DuplicateSession:
        async def list_resource_templates(self, *, params=None):
            return ListResourceTemplatesResult(resource_templates=[_template(), _template()])

    manager = _manager(monkeypatch, DuplicateSession())
    try:
        with pytest.raises(McpCallError, match="duplicate URI template"):
            manager.list_resource_templates(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
    finally:
        manager.shutdown()

    class LoopSession:
        async def list_resource_templates(self, *, params=None):
            return ListResourceTemplatesResult(
                resource_templates=[_template(f"test://{id(params)}/{{name}}")],
                next_cursor="again",
            )

    manager = _manager(monkeypatch, LoopSession())
    try:
        with pytest.raises(McpCallError, match="repeated cursor"):
            manager.list_resource_templates(server_name="demo", workspace=tmp_path, session_id=_KEY[0])
    finally:
        manager.shutdown()


class Services(FakeServices):
    """In-memory plugin services retaining spilled artifacts for assertions."""


class TemplateManager(DisabledMcpManager):
    def __init__(self, templates: tuple[McpResourceTemplateDescriptor, ...] = ()) -> None:
        super().__init__()
        self.templates = templates

    def list_resource_templates(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceTemplateDescriptor, ...]:
        _ = server_name, workspace, session_id, process_services, abort_signal
        return self.templates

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
        raise AssertionError("template listing must not read a concrete resource")


def test_template_tool_list_is_bounded_and_complete_artifact_is_retained(tmp_path: Path) -> None:
    templates = tuple(
        McpResourceTemplateDescriptor(
            server_name="demo",
            uri_template=f"test://{index}/{{name}}",
            name=f"template-{index}",
            description="private detail" * 100,
        )
        for index in range(150)
    )
    services = Services()
    result = mcp_list_resource_templates_tool(manager=TemplateManager(templates)).invoke(
        ToolCall("mcp_list_resource_templates", {"server": "demo"}),
        context=ToolContext(workspace=tmp_path, session_id="s", run_id="r", invocation_id="i", revision_id="v", actor="model"),
        services=services,
    )
    assert result.status == "ok"
    assert isinstance(result.output, CompositeOutput)
    text = composite_ordered_text(result.output)
    assert "showing 100/150" in text
    assert "private detail" not in text
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    assert len(json.loads(services.artifacts[reference.sha256])["resource_templates"]) == 150
    assert result.output.bounds.truncated is True
