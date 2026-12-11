"""MCP plugin: native remote tools plus explicit resource tools and prompt commands."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin, StateSchema, strict_plugin_config
from voidcode.sdk.services import PluginServices

from ._elicitation import make_mcp_foreground_driver
from ._manager_config import DisabledMcpManager, build_mcp_manager
from .inventory import McpInventoryCommand, context_contribution
from .prompt_command import McpPromptCommand, McpPromptsCommand
from .remote_tools import McpDiscoverTool, _project_tool_result, mcp_tool_source
from .resource_tools import McpListResourcesTool, McpListResourceTemplatesTool, McpReadResourceTool
from .types import McpConfig

_MCP_STATE_SCHEMA: Final[dict[str, Any]] = {
    "oneOf": [
        {"type": "object", "additionalProperties": False},
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["schema_version", "configuration_digest", "surface_artifact"],
            "properties": {
                "schema_version": {"const": 1},
                "configuration_digest": {"type": "string", "minLength": 1},
                "surface_artifact": {
                    "type": "object",
                    "required": ["sha256", "bytes", "media_type"],
                    "properties": {
                        "sha256": {"type": "string", "minLength": 1},
                        "bytes": {"type": "integer", "minimum": 0},
                        "media_type": {"type": "string", "minLength": 1},
                    },
                    "additionalProperties": True,
                },
            },
        },
    ]
}


def prepare_mcp_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Drop cached remote server surfaces when disabling the ``mcp`` plugin."""
    _ = (state, scope, scope_key, tip_sequence)
    return {}


def _mcp_config(config: Mapping[str, object] | None) -> McpConfig:
    raw = strict_plugin_config(config, "mcp", allowed=tuple(McpConfig.model_fields))
    return McpConfig.model_validate(json_wire_object(raw))


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    manager = build_mcp_manager(_mcp_config(config))

    def contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = services
        return context_contribution(manager, context)

    foreground_composition = (
        make_mcp_foreground_driver(
            claim_bridge=manager.claim_elicitation_bridge,
            release_bridge=manager.release_elicitation_bridge,
            project_result=_project_tool_result,
        )
        if not isinstance(manager, DisabledMcpManager)
        else None
    )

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
        foreground_composition=foreground_composition,
        state=StateSchema(version=1, schema=_MCP_STATE_SCHEMA),
        prepare_deactivate=prepare_mcp_deactivation,
        close=manager.shutdown,
    )
