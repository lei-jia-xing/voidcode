"""Scripted dynamic agent workflows over core-owned children."""

from collections.abc import Callable, Mapping
from functools import partial

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.services import PluginServices

from .commands import (
    WorkflowCancelCommand,
    WorkflowCommand,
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


def _workflows_context(
    workflows: Mapping[str, str],
) -> Callable[[ToolContext, PluginServices], ContextContribution | None]:
    def _contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = context, services
        if not workflows:
            return None
        entries = sorted(workflows.items())
        preview = ", ".join(f"{name} ({path})" for name, path in entries[:20])
        if len(entries) > 20:
            preview += f", ... (+{len(entries) - 20} more)"
        return ContextContribution(
            content=f"Configured workflows (invoke with workflow_run): {preview}.",
            role="system",
            cache_scope="static",
        )

    return _contribute


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    workflows = parse_workflows_config(config)
    return Plugin(
        tools=(WorkflowRunTool(workflows),),
        commands=(
            WorkflowCommand(workflows),
            WorkflowRunCommand(workflows),
            WorkflowStatusCommand(),
            WorkflowPauseCommand(),
            WorkflowResumeCommand(workflows),
            WorkflowCancelCommand(),
        ),
        views=(WorkflowStatusView(), WorkflowRunFormView(workflows)),
        context=_workflows_context(workflows),
        state=StateSchema(version=SCHEMA_VERSION, schema=WORKFLOW_STATE_SCHEMA),
        prepare_deactivate=prepare_workflows_deactivation,
        prepare_fork=prepare_workflows_fork,
        background_action=partial(drive_workflow_action, workflows=workflows),
    )
