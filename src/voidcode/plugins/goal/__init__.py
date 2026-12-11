"""Thread goals: lifecycle tools, ``goal`` commands, views, and accounting."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, StateSchema, strict_plugin_config

from .goal_plugin import (
    GOAL_STATE_SCHEMA,
    SCHEMA_VERSION,
    CreateGoalTool,
    GetGoalTool,
    GoalClearCommand,
    GoalCommand,
    GoalDetailsView,
    GoalEditCommand,
    GoalFormView,
    GoalLoadObjectiveCommand,
    GoalPauseCommand,
    GoalResumeCommand,
    GoalSetCommand,
    GoalStatusView,
    UpdateGoalTool,
    goal_context,
    goal_observer,
    prepare_goal_deactivation,
    prepare_goal_fork,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "goal")
    tools = (
        GetGoalTool(),
        CreateGoalTool(),
        UpdateGoalTool(),
    )
    commands = (
        GoalCommand(),
        GoalSetCommand(),
        GoalEditCommand(),
        GoalPauseCommand(),
        GoalResumeCommand(),
        GoalClearCommand(),
        GoalLoadObjectiveCommand(),
    )
    views = (
        GoalStatusView(),
        GoalDetailsView(),
        GoalFormView(),
    )

    return Plugin(
        tools=tools,
        commands=commands,
        views=views,
        context=goal_context,
        observer=goal_observer,
        observed_facts=("usage", "run_requested", "invocation_finished", "run_finished"),
        state=StateSchema(version=SCHEMA_VERSION, schema=GOAL_STATE_SCHEMA),
        prepare_deactivate=prepare_goal_deactivation,
        prepare_fork=prepare_goal_fork,
    )
