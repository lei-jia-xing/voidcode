"""The ``task`` tools and subagent monitor commands over core-owned child sessions."""

from collections.abc import Mapping
from functools import partial
from pathlib import Path

from voidcode.capabilities.agent_queries import AGENT_DEFINITIONS
from voidcode.sdk.plugin import Plugin, StateSchema

from .agent_reader import AGENT_READER
from .constants import SCHEMA_VERSION
from .monitor import MonitorCancelCommand, MonitorCommand, SubagentStatusView
from .state import SUBAGENTS_STATE_SCHEMA
from .subagents_plugin import (
    TaskBatchTool,
    TaskTool,
    WaitTool,
    agent_definition,
    inspect_subagents_fork_effects,
    prepare_subagents_deactivation,
    prepare_subagents_fork,
    settle_subagents_fork_effects,
    subagents_tool_source,
)


def _parse_agent_dirs(config: Mapping[str, object] | None) -> tuple[Path, ...]:
    """Configured extra agent-profile directories (``agent_dirs``), strict keys."""
    if config is None:
        return ()
    unknown = set(config) - {"agent_dirs", "providers", "model_roles"}
    if unknown:
        raise ValueError(f"subagents plugin config has unsupported keys: {sorted(unknown)}")
    raw = config.get("agent_dirs", ())
    if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError("subagents plugin config agent_dirs must be a list of non-empty path strings")
    return tuple(Path(item).expanduser() for item in raw)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    agent_dirs = _parse_agent_dirs(config)
    return Plugin(
        tools=(TaskTool(agent_dirs), TaskBatchTool(agent_dirs), WaitTool()),
        tool_source=subagents_tool_source,
        commands=(MonitorCommand(), MonitorCancelCommand()),
        queries=(AGENT_DEFINITIONS.bind(partial(agent_definition, agent_dirs=agent_dirs)),),
        views=(SubagentStatusView(),),
        resource_readers=(AGENT_READER,),
        state=StateSchema(version=SCHEMA_VERSION, schema=SUBAGENTS_STATE_SCHEMA),
        prepare_deactivate=prepare_subagents_deactivation,
        prepare_fork=prepare_subagents_fork,
        inspect_fork_effects=inspect_subagents_fork_effects,
        settle_fork_effects=settle_subagents_fork_effects,
    )
