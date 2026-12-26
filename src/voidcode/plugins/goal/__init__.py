"""Thread goals: lifecycle tools, ``goal`` commands, views, and accounting."""

from collections.abc import Mapping

from voidcode.sdk.hooks import FactObserver
from voidcode.sdk.plugin import Plugin, strict_plugin_config
from voidcode.sdk.state import JsonState

from .commands import (
    goal_clear,
    goal_command,
    goal_edit,
    goal_load_objective,
    goal_pause,
    goal_resume,
    goal_set,
)
from .context import goal_context
from .lifecycle import (
    prepare_goal_deactivation,
    prepare_goal_fork,
)
from .observer import goal_observer
from .state import (
    GOAL_STATE_SCHEMA,
    SCHEMA_VERSION,
)
from .tool import (
    create_goal,
    get_goal,
    update_goal,
)
from .views import (
    goal_details_view,
    goal_form_view,
    goal_status_view,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "goal")
    tools = (
        get_goal,
        create_goal,
        update_goal,
    )
    commands = (
        goal_command,
        goal_set,
        goal_edit,
        goal_pause,
        goal_resume,
        goal_clear,
        goal_load_objective,
    )
    views = (
        goal_status_view,
        goal_details_view,
        goal_form_view,
    )

    return Plugin(
        tools=tools,
        commands=commands,
        views=views,
        context=goal_context,
        observer=FactObserver(goal_observer, kinds=("usage", "run_requested", "invocation_finished", "run_finished")),
        state=JsonState(version=SCHEMA_VERSION, schema=GOAL_STATE_SCHEMA),
        prepare_deactivate=prepare_goal_deactivation,
        prepare_fork=prepare_goal_fork,
    )
