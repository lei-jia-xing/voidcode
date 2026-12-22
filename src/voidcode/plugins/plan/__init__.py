"""Plan mode: role-routed read-only planning overlay, draft, live status, and handoff."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, StateSchema, strict_plugin_config

from .plan_plugin import (
    PLAN_STATE_SCHEMA,
    SCHEMA_VERSION,
    PlanApproveCommand,
    PlanCommand,
    PlanDraftView,
    PlanListCommand,
    PlanOffCommand,
    PlanStatusView,
    PlanUseCommand,
    active_plan_query,
    plan_context,
    plan_fact_observer,
    prepare_plan_deactivation,
    prepare_plan_fork,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "plan")
    return Plugin(
        commands=(PlanCommand(), PlanListCommand(), PlanUseCommand(), PlanApproveCommand(), PlanOffCommand()),
        views=(PlanStatusView(), PlanDraftView()),
        queries=(active_plan_query(),),
        context=plan_context,
        observed_facts=("run_finished",),
        observer=plan_fact_observer,
        state=StateSchema(version=SCHEMA_VERSION, schema=PLAN_STATE_SCHEMA),
        prepare_deactivate=prepare_plan_deactivation,
        prepare_fork=prepare_plan_fork,
    )
