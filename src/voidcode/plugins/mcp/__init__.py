"""MCP plugin: native remote tools plus explicit resource tools and prompt commands."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin, parse_plugin_config
from voidcode.sdk.services import PluginServices
from voidcode.sdk.state import JsonState

from ._elicitation import make_mcp_foreground_driver
from ._manager_config import DisabledMcpManager, build_mcp_manager
from .inventory import context_contribution, mcp_inventory_command
from .prompt_command import mcp_prompt_command, mcp_prompts_command
from .remote_tools import _project_tool_result, mcp_discover_tool, mcp_tool_source
from .resource_tools import mcp_list_resource_templates_tool, mcp_list_resources_tool, mcp_read_resource_tool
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
    return parse_plugin_config(config, "mcp", McpConfig)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    manager = build_mcp_manager(_mcp_config(config))
    enabled = not isinstance(manager, DisabledMcpManager)

    def contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = services
        return context_contribution(manager, context)

    foreground_composition = (
        make_mcp_foreground_driver(
            claim_bridge=manager.claim_elicitation_bridge,
            release_bridge=manager.release_elicitation_bridge,
            project_result=_project_tool_result,
        )
        if enabled
        else None
    )

    return Plugin(
        tools=(
            (
                mcp_discover_tool(manager=manager),
                mcp_list_resources_tool(manager=manager),
                mcp_read_resource_tool(manager=manager),
                mcp_list_resource_templates_tool(manager=manager),
            )
            if enabled
            else ()
        ),
        tool_source=mcp_tool_source(manager) if enabled else None,
        commands=(mcp_inventory_command(manager), mcp_prompts_command(manager), mcp_prompt_command(manager)),
        context=contribute,
        foreground_composition=foreground_composition,
        state=JsonState(version=1, schema=_MCP_STATE_SCHEMA),
        prepare_deactivate=prepare_mcp_deactivation,
        close=manager.shutdown,
    )
