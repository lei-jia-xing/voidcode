"""Plan mode: role-routed read-only planning overlay, draft, live status, and handoff."""

from collections.abc import Mapping

from voidcode.sdk.hooks import FactObserver
from voidcode.sdk.plugin import Plugin, StateSchema, strict_plugin_config

from .plan_plugin import (
    PLAN_STATE_SCHEMA,
    SCHEMA_VERSION,
    PlanDraftView,
    PlanStatusView,
    active_plan_query,
    plan_approve,
    plan_command,
    plan_context,
    plan_fact_observer,
    plan_list,
    plan_off,
    plan_use,
    prepare_plan_deactivation,
    prepare_plan_fork,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "plan")
    return Plugin(
        commands=(plan_command, plan_list, plan_use, plan_approve, plan_off),
        views=(PlanStatusView(), PlanDraftView()),
        queries=(active_plan_query(),),
        context=plan_context,
        observer=FactObserver(plan_fact_observer, kinds=("run_finished",)),
        state=StateSchema(version=SCHEMA_VERSION, schema=PLAN_STATE_SCHEMA),
        prepare_deactivate=prepare_plan_deactivation,
        prepare_fork=prepare_plan_fork,
    )
