"""Unit tests for the zero-compat /plan workflow: role model routing, draft tool, views, and handoff."""

from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.plan import create_plugin
from voidcode.plugins.plan.plan_plugin import (
    APPROVED_OUTPUT,
    DISABLED_OUTPUT,
    ENABLED_OUTPUT,
    PLAN_MODE_INSTRUCTION,
    READ_ONLY_AFTER_PLAN,
    PlanApproveCommand,
    PlanCommand,
    PlanDraftTool,
    PlanDraftView,
    PlanOffCommand,
    PlanStatusView,
    plan_context,
    plan_fact_observer,
    prepare_plan_deactivation,
)
from voidcode.sdk.commands import CommandInvocation
from voidcode.sdk.hooks import RunFinishedFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ToolCall, ToolEffect, ToolFailure, ToolSuccess
from voidcode.sdk.views import MarkdownViewData, StatusViewData, parse_view_data


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(tmp_path, "s", "r", "i", "v", "user")


def test_plan_enter_role_routing_draft_approve_and_completion_handoff(tmp_path: Path) -> None:
    services = FakeServices(owner="plan", model_roles={"plan": "openai/gpt-5.4", "slow": "openai/gpt-5"})
    context = _context(tmp_path)

    # Inactive statusline view stays hidden (live=False, placement='overlay').
    inactive_status = PlanStatusView().render("s", services)
    assert inactive_status.live is False and inactive_status.placement == "overlay"
    assert plan_context(context, services) is None

    # Enter /plan with a focus string -> routes to [model.roles].plan, sets read-only overlay.
    entered = PlanCommand().invoke(CommandInvocation(context, "plan", {"focus": "Refactor scheduler"}), services)
    assert entered.status == "ok"
    assert entered.data == {"active": True, "changed": True, "model": "openai/gpt-5.4", "focus": "Refactor scheduler"}
    assert services.overlay == "read-only"
    assert services.overlay_state() is not None and services.overlay_state().model == "openai/gpt-5.4"  # type: ignore[union-attr]
    assert services.staged_events[-1] == ("plan_mode_enabled", {"model": "openai/gpt-5.4", "focus": "Refactor scheduler"})
    assert ENABLED_OUTPUT in str(entered.output)

    # Statusline view now shows active PLAN badge + model; draft view shows focus.
    active_status = PlanStatusView().render("s", services)
    assert active_status.live is True and active_status.placement == "statusline"
    assert parse_view_data(active_status.view_type, active_status.data) == StatusViewData(label="PLAN", value="openai/gpt-5.4")

    # Model uses plan_draft (SESSION effect) while in plan mode.
    draft_result = PlanDraftTool().invoke(
        ToolCall(
            tool_name="plan_draft",
            arguments={
                "goal": "Introduce lock-free scheduler queue",
                "steps": ["Split queue interface", "Add stress tests"],
                "files": ["src/scheduler.py"],
                "checks": ["uv run pytest tests/unit/test_scheduler.py"],
                "open_questions": ["Confirm retry backoff"],
            },
        ),
        context=context,
        services=services,
    )
    assert isinstance(draft_result, ToolSuccess)
    assert PlanDraftTool.definition.effects == frozenset({ToolEffect.SESSION})

    # Dynamic context contribution preserves static prefix (cache_scope='dynamic') and carries draft.
    contrib = plan_context(context, services)
    assert contrib is not None and contrib.cache_scope == "dynamic"
    assert PLAN_MODE_INSTRUCTION in contrib.content
    assert "Refactor scheduler" in contrib.content
    assert "Introduce lock-free scheduler queue" in contrib.content

    # Running /plan while active presents the interactive Markdown review with approve/off actions.
    review = PlanCommand().invoke(CommandInvocation(context, "plan", {}), services)
    assert review.status == "ok" and review.presentation is not None
    md = MarkdownViewData.from_payload(review.presentation.data)
    assert [action.action for action in md.actions] == ["plan.approve", "plan.off"]
    assert "Split queue interface" in md.content

    # Draft live view summarizes the drafted steps cleanly.
    live_draft = PlanDraftView().render("s", services)
    assert live_draft.live is True and live_draft.live_action is not None

    # Approve hands off to implementation model by clearing the overlay.
    approved = PlanApproveCommand().invoke(CommandInvocation(context, "plan.approve", {"note": "Proceed now"}), services)
    assert approved.status == "ok" and approved.data is not None
    assert approved.data["approved"] is True and approved.data["changed"] is True
    assert services.overlay is None and services.overlay_state() is None
    assert APPROVED_OUTPUT in str(approved.output)

    handoff_contrib = plan_context(context, services)
    assert handoff_contrib is not None and handoff_contrib.cache_scope == "dynamic"
    assert "[Approved Implementation Plan" in handoff_contrib.content
    assert "Split queue interface" in handoff_contrib.content
    assert "Proceed now" in handoff_contrib.content

    # Once execution completes, RunFinishedFact(completed) consumes the handoff cleanly.
    plan_fact_observer(
        RunFinishedFact(
            session_id="s",
            run_id="r-exec",
            revision_id="rev-1",
            logical_turn="t-1",
            event_sequence=12,
            status="completed",
        ),
        context,
        services,
    )
    assert plan_context(context, services) is None


def test_plan_role_falls_back_to_slow_and_plan_off_discards_handoff(tmp_path: Path) -> None:
    services = FakeServices(owner="plan", model_roles={"slow": "anthropic/claude-opus-4"})
    context = _context(tmp_path)

    # plan_draft refuses when plan mode is inactive.
    denied = PlanDraftTool().invoke(
        ToolCall(tool_name="plan_draft", arguments={"goal": "x", "steps": ["step 1"]}),
        context=context,
        services=services,
    )
    assert isinstance(denied, ToolFailure)

    entered = PlanCommand().invoke(CommandInvocation(context, "plan", {}), services)
    assert entered.data is not None and entered.data["model"] == "anthropic/claude-opus-4"

    services.read_only = True
    off = PlanOffCommand().invoke(CommandInvocation(context, "plan.off"), services)
    assert off.data == {"active": False, "changed": True, "read_only": True}
    assert off.output == f"{DISABLED_OUTPUT}\n{READ_ONLY_AFTER_PLAN}"
    assert plan_context(context, services) is None

    again = PlanOffCommand().invoke(CommandInvocation(context, "plan.off"), services)
    assert again.data == {"active": False, "changed": False, "read_only": True}


def test_plan_factory_declares_schema_deactivation_and_no_plan_status(tmp_path: Path) -> None:
    import pytest

    plugin = create_plugin({"providers": {}})
    assert [cmd.definition.name for cmd in plugin.commands] == ["plan", "plan.approve", "plan.off"]
    assert [tool.definition.name for tool in plugin.tools] == ["plan_draft"]
    assert [view.name for view in plugin.views] == ["status", "draft"]
    assert plugin.prepare_deactivate is not None
    assert prepare_plan_deactivation({}, "session", "s", None) == {}
    with pytest.raises(ValueError, match="plan config does not support field: enabled"):
        create_plugin({"enabled": True})
