"""Shared goal-state construction for model tools and user commands."""

from __future__ import annotations

from voidcode.sdk.services import ArtifactServices

from .objective import spill_objective_if_needed
from .state import ActiveWindow, GoalState


def build_goal_state(
    services: ArtifactServices,
    *,
    objective: str,
    token_budget: int | None,
    start_sequence: int,
    now_ms: int,
    goal_id: str,
    active_run_id: str | None,
    retired_run_id: str | None,
) -> GoalState:
    prompt_objective, file_ref, file_sha256 = spill_objective_if_needed(services, objective)
    return GoalState(
        goal_id=goal_id,
        status="active",
        objective=prompt_objective,
        objective_file_ref=file_ref,
        objective_file_sha256=file_sha256,
        created_at=now_ms,
        updated_at=now_ms,
        active_run_id=active_run_id,
        retired_run_id=retired_run_id,
        token_budget=token_budget,
        window_allowance=token_budget,
        active_windows=(ActiveWindow(start_sequence=start_sequence),),
        last_blocked_logical_turn=None,
    )
