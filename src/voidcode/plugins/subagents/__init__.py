"""The ``task`` tools and subagent monitor commands over core-owned child sessions."""

from collections.abc import Mapping

from voidcode.capabilities.agent_queries import AGENT_DEFINITIONS
from voidcode.sdk.plugin import Plugin, strict_plugin_config
from voidcode.sdk.state import JsonState

from .agent_reader import AGENT_READER
from .child_tools import subagents_tool_source
from .conflict_reader import CONFLICT_READER
from .constants import SCHEMA_VERSION
from .lifecycle import (
    prepare_subagents_deactivation,
    prepare_subagents_fork,
)
from .monitor import monitor_cancel_command, monitor_command, subagent_status_view
from .profiles.resolution import agent_definition
from .state import SUBAGENTS_STATE_SCHEMA
from .task_batch_tool import task_batch_tool
from .task_tool import task_tool
from .wait_tool import wait_tool


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "subagents")
    return Plugin(
        tools=(task_tool, task_batch_tool, wait_tool),
        tool_source=subagents_tool_source,
        commands=(monitor_command, monitor_cancel_command),
        queries=(AGENT_DEFINITIONS.bind(agent_definition),),
        views=(subagent_status_view,),
        resource_readers=(AGENT_READER, CONFLICT_READER),
        state=JsonState(version=SCHEMA_VERSION, schema=SUBAGENTS_STATE_SCHEMA),
        prepare_deactivate=prepare_subagents_deactivation,
        prepare_fork=prepare_subagents_fork,
    )
