"""MCP discovery persists a passive surface and projects native remote tools."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.mcp import create_plugin
from voidcode.plugins.mcp.mcp_manager import DisabledMcpManager
from voidcode.plugins.mcp.remote_tools import _read_surface_state, mcp_discover_tool, mcp_remote_tool, mcp_tool_source
from voidcode.plugins.mcp.types import (
    McpCachedServerSurface,
    McpCachedSurface,
    McpConfigState,
    McpPromptDescriptor,
    McpServerConfig,
    McpToolCallResult,
    McpToolDescriptor,
    McpToolSafety,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactPage, ArtifactReference, ProcessServices
from voidcode.sdk.tools import Tool, ToolCall, ToolEffect


class Manager(DisabledMcpManager):
    def __init__(self) -> None:
        super().__init__()
        self._configuration = McpConfigState(configured_enabled=True, servers={"demo": McpServerConfig(command=["unused"])})
        self._configuration_digest = "config-digest"
        self.surface = McpCachedSurface()
        self.result = McpToolCallResult(content=[{"type": "text", "text": "remote result"}])

    def cached_surface(self, *, workspace: Path, session_id: str) -> McpCachedSurface:
        _ = workspace, session_id
        return self.surface

    def list_tools(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpToolDescriptor, ...]:
        _ = workspace, session_id, process_services, abort_signal
        tools = (McpToolDescriptor(server_name=server_name, tool_name="echo", description="Echo", input_schema={"type": "object"}),)
        self.surface = McpCachedSurface({"demo": McpCachedServerSurface(tools=tools)})
        return tools

    def list_prompts(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpPromptDescriptor, ...]:
        _ = workspace, session_id, process_services, abort_signal
        prompts = (McpPromptDescriptor(server_name=server_name, name="review"),)
        self.surface = McpCachedSurface(
            {
                "demo": McpCachedServerSurface(
                    tools=self.surface.servers.get("demo", McpCachedServerSurface()).tools,
                    prompts=prompts,
                )
            }
        )
        return prompts

    def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, object],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult:
        _ = server_name, tool_name, arguments, workspace, session_id, process_services, abort_signal
        return self.result


class Services(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self.version = 0

    def replace_state(
        self,
        state: Mapping[str, object] | None,
        expected_version: int,
        scope: Literal["session", "workspace"] = "session",
        owner: str | None = None,
    ) -> int:
        assert expected_version == self.version
        self.version = super().replace_state(state, expected_version, scope, owner=owner)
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
        close = plugin.close
        assert close is not None
        close()


@pytest.mark.parametrize(
    "config",
    [
        None,
        {"servers": {}},
        {"enabled": False, "servers": {"demo": {"command": ["unused"]}}},
    ],
)
def test_plugin_registers_no_tools_when_disabled_or_unconfigured(config: Mapping[str, object] | None) -> None:
    plugin = create_plugin(config)
    try:
        assert plugin.tools == ()
        assert plugin.tool_source is None
        assert plugin.foreground_composition is None
        assert {command.definition.name for command in plugin.commands} == {"mcp", "mcp.prompts", "mcp.prompt"}
    finally:
        close = plugin.close
        assert close is not None
        close()


def test_discovery_persists_tools_and_prompts_for_passive_restore(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    result = mcp_discover_tool(manager=manager).invoke(
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,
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
    contributions = mcp_tool_source(restored_manager)(_context(tmp_path), services)
    assert [item.tool.definition.name for item in contributions] == ["mcp__demo__echo"]
    assert contributions[0].tool.definition.input_schema == {"type": "object"}


def test_cached_prompt_cannot_silently_drop_invalid_argument_metadata(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    mcp_discover_tool(manager=manager).invoke(ToolCall("mcp_discover", {}), context=_context(tmp_path), services=services)
    assert services.state is not None
    reference = services.state["surface_artifact"]
    assert isinstance(reference, dict)
    document = json.loads(services.artifacts[reference["sha256"]])
    document["servers"]["demo"]["prompts"][0]["arguments"] = [{"name": "path", "title": 7}]
    artifact = services.spill_artifact(json.dumps(document), media_type="application/json")
    services.replace_state({**services.state, "surface_artifact": artifact.as_payload()}, services.version)
    manager.surface = McpCachedSurface()
    with pytest.raises(ValueError, match="prompt argument title"):
        mcp_tool_source(manager)(_context(tmp_path), services)


def test_cached_safety_payload_preserves_tolerant_decode_and_source_error(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    result = mcp_discover_tool(manager=manager).invoke(
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,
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
    contributions = mcp_tool_source(manager)(_context(tmp_path), services)
    assert len(contributions) == 2
    tools = [contribution.tool for contribution in contributions]
    assert all(isinstance(tool, Tool) for tool in tools)
    assert all(tool.definition.effects == frozenset({ToolEffect.WRITE, ToolEffect.NETWORK}) for tool in tools)
    assert all(tool.definition.replay_policy == "never" for tool in tools)
    restored = _read_surface_state(services, manager.configuration_digest).servers["demo"].tools
    assert restored is not None and len(restored) == 2
    read_only_safety = restored[0].safety
    assert read_only_safety.read_only is True
    assert read_only_safety.destructive is None
    assert read_only_safety.idempotent is None
    assert read_only_safety.open_world is None
    assert restored[1].safety.read_only is False

    document["servers"]["demo"]["tools"][0]["safety"]["source"] = "unsupported"
    cache_document()
    manager.surface = McpCachedSurface()
    with pytest.raises(ValueError, match=r"^stored MCP tool descriptor has an invalid safety source$"):
        mcp_tool_source(manager)(_context(tmp_path), services)


def test_mcp_discovery_and_remote_tool_effects_are_decoupled() -> None:
    assert mcp_discover_tool(manager=Manager()).definition.effects == frozenset({ToolEffect.READ, ToolEffect.NETWORK, ToolEffect.EXECUTE})
    assert mcp_discover_tool(manager=Manager()).definition.replay_policy == "never"
    descriptor = McpToolDescriptor(
        server_name="demo",
        tool_name="echo",
        description="Echo",
        input_schema={"type": "object"},
        safety=McpToolSafety(read_only=True, source="server-annotations"),
    )
    remote = mcp_remote_tool(manager=Manager(), descriptor=descriptor, name="mcp__demo__echo")
    assert remote.definition.effects == frozenset({ToolEffect.WRITE, ToolEffect.NETWORK})
    assert remote.definition.replay_policy == "never"


def test_mcp_tools_never_deferred_by_count(tmp_path: Path) -> None:
    # Deferred advertisement is an explicit ToolDefinition opt-in by the tool
    # author; discovery volume alone never changes a remote tool's definition.
    manager = Manager()
    services = Services()
    tools = tuple(
        McpToolDescriptor(server_name="demo", tool_name=f"tool_{index}", description="d", input_schema={"type": "object"}) for index in range(17)
    )
    manager.surface = McpCachedSurface({"demo": McpCachedServerSurface(tools=tools)})
    contributions = mcp_tool_source(manager)(_context(tmp_path), services)
    assert len(contributions) == 17
    assert all(not contribution.tool.definition.deferred for contribution in contributions)


def test_invalidated_manager_surface_does_not_restore_stale_persisted_tools(tmp_path: Path) -> None:
    manager = Manager()
    services = Services()
    mcp_discover_tool(manager=manager).invoke(
        ToolCall("mcp_discover", {}),
        context=_context(tmp_path),
        services=services,
    )
    manager.surface = McpCachedSurface({"demo": McpCachedServerSurface(tools=None, prompts=None)})
    assert mcp_tool_source(manager)(_context(tmp_path), services) == ()
