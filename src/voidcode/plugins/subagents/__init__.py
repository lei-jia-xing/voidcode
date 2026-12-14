"""The ``task`` tools and subagent monitor commands over core-owned child sessions."""

from collections.abc import Mapping

from voidcode.capabilities.agent_queries import AGENT_DEFINITIONS
from voidcode.sdk.plugin import Plugin, StateSchema, strict_plugin_config

from .agent_reader import AGENT_READER
from .child_tools import subagents_tool_source
from .conflict_reader import CONFLICT_READER
from .constants import SCHEMA_VERSION
from .lifecycle import (
    inspect_subagents_fork_effects,
    prepare_subagents_deactivation,
    prepare_subagents_fork,
    settle_subagents_fork_effects,
)
from .monitor import MonitorCancelCommand, MonitorCommand, SubagentStatusView
from .profiles.resolution import agent_definition
from .state import SUBAGENTS_STATE_SCHEMA
from .tools import (
    TaskBatchTool,
    TaskTool,
    WaitTool,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "subagents")
    return Plugin(
        tools=(TaskTool(), TaskBatchTool(), WaitTool()),
        tool_source=subagents_tool_source,
        commands=(MonitorCommand(), MonitorCancelCommand()),
        queries=(AGENT_DEFINITIONS.bind(agent_definition),),
        views=(SubagentStatusView(),),
        resource_readers=(AGENT_READER, CONFLICT_READER),
        state=StateSchema(version=SCHEMA_VERSION, schema=SUBAGENTS_STATE_SCHEMA),
        prepare_deactivate=prepare_subagents_deactivation,
        prepare_fork=prepare_subagents_fork,
        inspect_fork_effects=inspect_subagents_fork_effects,
        settle_fork_effects=settle_subagents_fork_effects,
    )
