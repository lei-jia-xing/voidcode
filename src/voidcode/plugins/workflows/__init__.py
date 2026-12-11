"""Scripted dynamic agent workflows over core-owned children."""

from collections.abc import Mapping
from functools import partial

from voidcode.sdk.plugin import Plugin, StateSchema

from .commands import (
    WorkflowCancelCommand,
    WorkflowPauseCommand,
    WorkflowResumeCommand,
    WorkflowRunCommand,
    WorkflowStatusCommand,
)
from .config import parse_workflows_config
from .constants import (
    SCHEMA_VERSION,
    WORKFLOW_STATE_SCHEMA,
)
from .driver import drive_workflow_action
from .lifecycle import (
    prepare_workflows_deactivation,
    prepare_workflows_fork,
)
from .tool import WorkflowRunTool
from .views import (
    WorkflowRunFormView,
    WorkflowStatusView,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    workflows = parse_workflows_config(config)
    return Plugin(
        tools=(WorkflowRunTool(workflows),),
        commands=(
            WorkflowRunCommand(workflows),
            WorkflowStatusCommand(),
            WorkflowPauseCommand(),
            WorkflowResumeCommand(workflows),
            WorkflowCancelCommand(),
        ),
        views=(WorkflowStatusView(), WorkflowRunFormView(workflows)),
        state=StateSchema(version=SCHEMA_VERSION, schema=WORKFLOW_STATE_SCHEMA),
        prepare_deactivate=prepare_workflows_deactivation,
        prepare_fork=prepare_workflows_fork,
        background_action=partial(drive_workflow_action, workflows=workflows),
    )
