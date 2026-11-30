"""MCP plugin: native remote tools plus explicit resource tools and prompt commands."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.services import PluginServices

from .inventory import McpInventoryCommand, context_contribution
from .mcp_manager import build_mcp_manager
from .prompt_command import McpPromptCommand, McpPromptsCommand
from .remote_tools import McpDiscoverTool, mcp_tool_source
from .resource_tools import McpListResourcesTool, McpListResourceTemplatesTool, McpReadResourceTool
from .types import McpConfig


def _mcp_config(config: Mapping[str, object] | None) -> McpConfig:
    raw = {key: value for key, value in (config or {}).items() if key != "providers"}
    return McpConfig.model_validate(json_wire_object(raw))


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    manager = build_mcp_manager(_mcp_config(config))

    def contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = services
        return context_contribution(manager, context)

    return Plugin(
        tools=(
            McpDiscoverTool(manager=manager),
            McpListResourcesTool(manager=manager),
            McpReadResourceTool(manager=manager),
            McpListResourceTemplatesTool(manager=manager),
        ),
        tool_source=mcp_tool_source(manager),
        commands=(McpInventoryCommand(manager), McpPromptsCommand(manager), McpPromptCommand(manager)),
        context=contribute,
        state=StateSchema(version=1),
        close=manager.shutdown,
    )
