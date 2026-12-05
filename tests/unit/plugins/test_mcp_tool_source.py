"""MCP discovery persists a passive surface and projects native remote tools."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest

from voidcode.plugins.mcp import create_plugin
from voidcode.plugins.mcp.remote_tools import McpDiscoverTool, McpRemoteTool, mcp_tool_source
from voidcode.plugins.mcp.types import (
    McpCachedServerSurface,
    McpCachedSurface,
    McpConfigState,
    McpPromptDescriptor,
    McpServerConfig,
    McpToolCallResult,
    McpToolDescriptor,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactPage, ArtifactReference
from voidcode.sdk.tools import ToolCall


class Manager:
    def __init__(self) -> None:
        self.configuration = McpConfigState(configured_enabled=True, servers={"demo": McpServerConfig(command=["unused"])})
        self.configuration_digest = "config-digest"
        self.surface = McpCachedSurface()
        self.result = McpToolCallResult(content=[{"type": "text", "text": "remote result"}])

    def cached_surface(self, *, workspace: Path, session_id: str) -> McpCachedSurface:
        _ = workspace, session_id
        return self.surface

    def list_tools(self, *, server_name: str, **kwargs):
        _ = kwargs
        self.surface = McpCachedSurface(
            {
                "demo": McpCachedServerSurface(
                    tools=(McpToolDescriptor(server_name=server_name, tool_name="echo", description="Echo", input_schema={"type": "object"}),)
                )
            }
        )
        return self.surface.servers["demo"].tools

    def list_prompts(self, *, server_name: str, **kwargs):
        _ = kwargs
        self.surface = McpCachedSurface(
            {
                "demo": McpCachedServerSurface(
                    tools=self.surface.servers.get("demo", McpCachedServerSurface()).tools,
                    prompts=(McpPromptDescriptor(server_name=server_name, name="review"),),
                )
            }
        )
        return self.surface.servers["demo"].prompts

    def call_tool(self, **kwargs):
        _ = kwargs
        return self.result


class Services:
    def __init__(self) -> None:
        self.artifacts: dict[str, bytes] = {}
        self.state: dict[str, object] | None = None
        self.version = 0

    def spill_artifact(self, content: str | bytes, *, media_type: str) -> ArtifactReference:
        data = content.encode() if isinstance(content, str) else content
        digest = sha256(data).hexdigest()
        self.artifacts[digest] = data
        return ArtifactReference(sha256=digest, bytes=len(data), media_type=media_type)

    def get_state(self, scope="session"):
        _ = scope
        return self.state, self.version

    def replace_state(self, state, expected_version, scope="session"):
        _ = scope
        assert expected_version == self.version
        self.state = dict(state)
        self.version += 1
        return self.version

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        data = self.artifacts[sha256]
        chunk = data[offset : offset + limit]
        reference = ArtifactReference(sha256=sha256, bytes=len(data), media_type="application/json")
        return ArtifactPage(artifact=reference, offset=offset, data=chunk, eof=offset + len(chunk) >= len(data))


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(workspace=tmp_path, session_id="session", run_id="run", invocation_id="inv", revision_id="rev", actor="model")


def test_plugin_registers_discovery_resources_and_prompt_commands_without_call_proxy() -> None:
    plugin = create_plugin({"servers": {"demo": {"command": ["unused"]}}})
    try:
        assert {tool.definition.name for tool in plugin.tools} == {
            "mcp_discover",
            "mcp_list_resources",
            "mcp_read_resource",
            "mcp_list_resource_templates",
        }
        assert {command.definition.name for command in plugin.commands} == {"mcp", "mcp.prompts", "mcp.prompt"}
        assert plugin.tool_source is not None
    finally:
        plugin.close()


def test_discovery_persists_tools_and_prompts_for_passive_restore(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    result = McpDiscoverTool(manager=manager).invoke(  # type: ignore[arg-type]
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,  # type: ignore[arg-type]
    )
    assert result.status == "ok"
    assert services.state is not None
    reference = services.state["surface_artifact"]
    assert isinstance(reference, dict)
    document = json.loads(services.artifacts[reference["sha256"]])
    assert document["servers"]["demo"]["tools"][0]["name"] == "echo"
    assert document["servers"]["demo"]["prompts"][0]["name"] == "review"

    restored_manager = Manager()
    restored_manager.surface = McpCachedSurface()
    contributions = mcp_tool_source(restored_manager)(_context(tmp_path), services)  # type: ignore[arg-type]
    assert [item.tool.definition.name for item in contributions] == ["mcp__demo__echo"]
    assert contributions[0].tool.definition.input_schema == {"type": "object"}


def test_cached_safety_payload_preserves_tolerant_decode_and_source_error(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    result = McpDiscoverTool(manager=manager).invoke(  # type: ignore[arg-type]
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,  # type: ignore[arg-type]
    )
    assert result.status == "ok"
    assert services.state is not None
    reference = services.state["surface_artifact"]
    assert isinstance(reference, dict)
    document = json.loads(services.artifacts[reference["sha256"]])
    descriptor = document["servers"]["demo"]["tools"][0]
    descriptor["safety"] = {
        "read_only": True,
        "destructive": "true",
        "idempotent": 1,
        "open_world": [],
        "source": "server-annotations",
    }
    document["servers"]["demo"]["tools"].append({**descriptor, "name": "truthy_read_only", "safety": {**descriptor["safety"], "read_only": 1}})

    def cache_document() -> None:
        assert services.state is not None
        previous_reference = services.state["surface_artifact"]
        assert isinstance(previous_reference, dict)
        artifact = services.spill_artifact(json.dumps(document), media_type="application/json")
        services.replace_state(
            {
                **services.state,
                "surface_artifact": {**previous_reference, "sha256": artifact.sha256, "bytes": artifact.bytes},
            },
            services.version,
        )

    cache_document()
    manager.surface = McpCachedSurface()
    contributions = mcp_tool_source(manager)(_context(tmp_path), services)  # type: ignore[arg-type]
    assert len(contributions) == 2
    tools = [contribution.tool for contribution in contributions]
    assert all(isinstance(tool, McpRemoteTool) for tool in tools)
    read_only_safety = tools[0]._descriptor.safety
    assert read_only_safety.read_only is True
    assert read_only_safety.destructive is None
    assert read_only_safety.idempotent is None
    assert read_only_safety.open_world is None
    assert tools[1]._descriptor.safety.read_only is False

    document["servers"]["demo"]["tools"][0]["safety"]["source"] = "unsupported"
    cache_document()
    manager.surface = McpCachedSurface()
    with pytest.raises(ValueError, match=r"^stored MCP tool descriptor has an invalid safety source$"):
        mcp_tool_source(manager)(_context(tmp_path), services)  # type: ignore[arg-type]


def test_invalidated_manager_surface_does_not_restore_stale_persisted_tools(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    McpDiscoverTool(manager=manager).invoke(  # type: ignore[arg-type]
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,  # type: ignore[arg-type]
    )
    manager.surface = McpCachedSurface({"demo": McpCachedServerSurface(tools=None, prompts=None)})
    assert mcp_tool_source(manager)(_context(tmp_path), services) == ()  # type: ignore[arg-type]
