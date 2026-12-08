"""Plan mode: role-routed read-only planning overlay, draft, live status, and handoff."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, StateSchema

from .plan_plugin import (
    PLAN_STATE_SCHEMA,
    SCHEMA_VERSION,
    PlanApproveCommand,
    PlanCommand,
    PlanDraftTool,
    PlanDraftView,
    PlanOffCommand,
    PlanStatusView,
    plan_context,
    plan_fact_observer,
    prepare_plan_deactivation,
    prepare_plan_fork,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    unknown = sorted(set(config or {}) - {"providers"})
    if unknown:
        raise ValueError(f"plan config does not support field: {unknown[0]}")
    return Plugin(
        tools=(PlanDraftTool(),),
        commands=(PlanCommand(), PlanApproveCommand(), PlanOffCommand()),
        views=(PlanStatusView(), PlanDraftView()),
        context=plan_context,
        observed_facts=("run_finished",),
        observer=plan_fact_observer,
        state=StateSchema(version=SCHEMA_VERSION, schema=PLAN_STATE_SCHEMA),
        prepare_deactivate=prepare_plan_deactivation,
        prepare_fork=prepare_plan_fork,
    )
