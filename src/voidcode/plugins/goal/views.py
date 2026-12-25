"""Goal declarative views: status, details, and create/edit form."""

from __future__ import annotations

from voidcode.sdk.commands import CommandPresentation, present
from voidcode.sdk.services import PluginServices
from voidcode.sdk.views import FieldRow, FieldsViewData, FormField, FormViewData, StatusViewData, ViewContent, view

from .state import GoalState, _store


def _goal_identity(goal: GoalState) -> dict[str, object]:
    return {"expected_goal_id": goal.goal_id, "expected_goal_status": goal.status}


def _goal_form_content(goal: GoalState | None, *, replacing: bool = False) -> ViewContent:
    title, action = "Set Goal", "goal.set"
    initial_values: dict[str, object] = {}
    load_action = None
    if goal is not None:
        if replacing:
            title = "Replace Goal"
        else:
            title, action = "Edit Goal", "goal.edit"
            if goal.objective_file_ref is None:
                initial_values["objective"] = goal.objective
            else:
                load_action = "goal.load_objective"
            if goal.token_budget is not None:
                initial_values["token_budget"] = goal.token_budget
    return ViewContent(
        title=title,
        data=FormViewData(
            fields=(
                FormField("objective", "Objective", "multiline"),
                FormField("token_budget", "Token Budget", "integer", required=False),
            ),
            action=action,
            arguments={} if goal is None else _goal_identity(goal),
            initial_values=initial_values,
            load_action=load_action,
        ),
    )


def _goal_form(goal: GoalState | None, *, replacing: bool = False) -> CommandPresentation:
    content = _goal_form_content(goal, replacing=replacing)
    return present(content.title, content.data)


@view(name="goal")
def goal_status_view(session_id: str, services: PluginServices) -> ViewContent:
    _ = session_id
    goal, _ = _store(services).load()
    if goal is None:
        return ViewContent("Goal Status", StatusViewData("Goal", "No active goal"))
    used_str = str(goal.tokens_used) if goal.tokens_used is not None else "unknown"
    return ViewContent("Goal Status", StatusViewData(f"Goal ({goal.status})", f"{goal.objective[:80]} [{used_str} tokens]"))


@view(name="goal.details")
def goal_details_view(session_id: str, services: PluginServices) -> ViewContent:
    _ = session_id
    goal, _ = _store(services).load()
    if goal is None:
        return ViewContent("Goal Details", FieldsViewData((FieldRow("Status", "none"),)))
    objective = goal.objective[:120]
    if len(goal.objective) > len(objective) or goal.objective_file_ref is not None:
        objective += "\n\nObjective preview; open Edit goal to load the full objective."
    rows = (
        FieldRow("Status", goal.status),
        FieldRow("Objective", objective),
        FieldRow("Budget", str(goal.token_budget) if goal.token_budget is not None else "unbounded"),
        FieldRow("Tokens Used", str(goal.tokens_used) if goal.tokens_used is not None else "unknown"),
        FieldRow("Time (s)", f"{goal.time_used_seconds:.1f}" if goal.time_used_seconds is not None else "unknown"),
    )
    return ViewContent("Goal Details", FieldsViewData(rows))


@view(name="goal.form")
def goal_form_view(session_id: str, services: PluginServices) -> ViewContent:
    _ = session_id
    goal, _ = _store(services).load()
    return _goal_form_content(goal)
