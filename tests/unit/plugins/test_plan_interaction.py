"""Unit tests for the /plan workflow: role model routing, multi-plan local://plans/, views, and handoff."""

from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.plan import create_plugin
from voidcode.plugins.plan.plan_plugin import (
    APPROVED_OUTPUT,
    DISABLED_OUTPUT,
    ENABLED_OUTPUT,
    PLAN_MODE_INSTRUCTION,
    READ_ONLY_AFTER_PLAN,
    PlanState,
    plan_approve,
    plan_command,
    plan_context,
    plan_draft_view,
    plan_fact_observer,
    plan_list,
    plan_off,
    plan_status_view,
    plan_use,
    prepare_plan_deactivation,
)
from voidcode.sdk.commands import CommandInvocation
from voidcode.sdk.hooks import RunFinishedFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.views import MarkdownViewData, StatusViewData, describe_view, parse_view_data


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(tmp_path, "s", "r", "i", "v", "user")


def test_plan_enter_role_routing_multi_plan_approve_and_completion_handoff(tmp_path: Path) -> None:
    services = FakeServices(owner="plan", local_root=tmp_path / "local", model_roles={"plan": "openai/gpt-5.4", "slow": "openai/gpt-5"})
    context = _context(tmp_path)

    # Inactive statusline view stays hidden (live=False, placement='overlay').
    inactive_status = describe_view("plan", plan_status_view.name, plan_status_view.render("s", services))
    assert inactive_status.live is False and inactive_status.placement == "overlay"
    assert plan_context(context, services) is None

    # Enter /plan with a focus string -> allocates local://plans/01-refactor-scheduler.md.
    expected_uri_1 = "local://plans/01-refactor-scheduler.md"
    entered = plan_command.invoke(CommandInvocation(context, "plan", {"focus": "Refactor scheduler"}), services)
    assert entered.status == "ok"
    assert entered.data == {
        "active": True,
        "changed": True,
        "model": "openai/gpt-5.4",
        "focus": "Refactor scheduler",
        "plan_uri": expected_uri_1,
    }
    assert services.overlay == "read-only"
    overlay_state = services.overlay_state()
    assert overlay_state is not None and overlay_state.model == "openai/gpt-5.4"
    assert services.staged_events[-1] == (
        "plan_mode_enabled",
        {"plan_uri": expected_uri_1, "model": "openai/gpt-5.4", "focus": "Refactor scheduler"},
    )
    assert ENABLED_OUTPUT in str(entered.output)

    # Statusline view now shows active PLAN badge + model; draft view shows focus and URI.
    active_status = describe_view("plan", plan_status_view.name, plan_status_view.render("s", services))
    assert active_status.live is True and active_status.placement == "statusline"
    assert parse_view_data(active_status.view_type, active_status.data) == StatusViewData(label="PLAN", value="openai/gpt-5.4")

    # Author local://plans/01-refactor-scheduler.md in the session scratch directory.
    plans_dir = services.session_local_dir(create=True) / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    plan_file_1 = plans_dir / "01-refactor-scheduler.md"
    plan_file_1.write_text("# Scheduler Plan\n\n1. Split queue interface\n2. Add stress tests\n", encoding="utf-8")

    # Dynamic context contribution preserves static prefix (cache_scope='dynamic') and carries plan content.
    contrib = plan_context(context, services)
    assert contrib is not None and contrib.cache_scope == "dynamic"
    assert PLAN_MODE_INSTRUCTION in contrib.content
    assert expected_uri_1 in contrib.content
    assert "Refactor scheduler" in contrib.content
    assert "Split queue interface" in contrib.content

    # Running /plan while active presents the interactive Markdown review with approve/off actions.
    review = plan_command.invoke(CommandInvocation(context, "plan", {}), services)
    assert review.status == "ok" and review.presentation is not None
    md = MarkdownViewData.from_payload(review.presentation.data)
    assert [action.action for action in md.actions] == ["plan.approve", "plan.off"]
    assert "Split queue interface" in md.content

    # Draft live view summarizes the drafted plan cleanly.
    live_draft = describe_view("plan", plan_draft_view.name, plan_draft_view.render("s", services))
    assert live_draft.live is True and live_draft.live_action is not None

    # Approve hands off to implementation model by clearing the overlay.
    approved = plan_approve.invoke(CommandInvocation(context, "plan.approve", {"note": "Proceed now"}), services)
    assert approved.status == "ok" and approved.data is not None
    assert approved.data == {
        "active": False,
        "approved": True,
        "changed": True,
        "read_only": False,
        "plan_uri": expected_uri_1,
        "has_plan_file": True,
    }
    assert services.overlay is None and services.overlay_state() is None
    assert APPROVED_OUTPUT in str(approved.output)

    handoff_contrib = plan_context(context, services)
    assert handoff_contrib is not None and handoff_contrib.cache_scope == "dynamic"
    assert f"[Approved Implementation Plan ({expected_uri_1})" in handoff_contrib.content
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

    # Starting a second /plan in the same session allocates 02-*.md without overwriting 01-*.md!
    expected_uri_2 = "local://plans/02-add-retry-policy.md"
    second = plan_command.invoke(CommandInvocation(context, "plan", {"focus": "Add retry policy"}), services)
    assert second.status == "ok" and second.data is not None
    assert second.data["plan_uri"] == expected_uri_2
    assert plan_file_1.is_file()
    (plans_dir / "02-add-retry-policy.md").write_text("# Retry Plan\n\nAdd exponential backoff.\n", encoding="utf-8")

    # /plan list presents a previewing choices picker for switching plans; /plan use switches cleanly.
    listed = plan_list.invoke(CommandInvocation(context, "plan.list"), services)
    assert listed.status == "ok" and listed.data is not None
    assert listed.data["active_uri"] == expected_uri_2
    assert len(listed.data["plans"]) == 2
    assert listed.presentation is not None
    assert listed.presentation.view_type == "choices"
    assert listed.presentation.data["action"] == "plan.use"
    assert plan_use.prepare_input is not None
    assert plan_use.prepare_input(CommandInvocation(context, "plan.use"), services) == listed.presentation
    options = listed.presentation.data["options"]
    assert [opt["id"] for opt in options] == [expected_uri_1, expected_uri_2]
    assert "Scheduler Plan" in str(options[0]["preview"])
    assert options[1]["recommended"] is True

    switched = plan_use.invoke(CommandInvocation(context, "plan.use", {"target": "1"}), services)
    assert switched.status == "ok" and switched.data is not None
    assert switched.data["plan_uri"] == expected_uri_1

    missing = plan_use.invoke(CommandInvocation(context, "plan.use", {"target": "99"}), services)
    assert missing.status == "error"


@pytest.mark.parametrize("draft", [None, "", " \n"])
def test_plan_without_reviewable_draft_keeps_read_only(tmp_path: Path, draft: str | None) -> None:
    services = FakeServices(owner="plan", local_root=tmp_path / "local")
    context = _context(tmp_path)
    plan_command.invoke(CommandInvocation(context, "plan", {"focus": "check docs"}), services)
    if draft is not None:
        plans = services.session_local_dir(create=True) / "plans"
        plans.mkdir()
        (plans / "01-check-docs.md").write_text(draft)
    review = plan_command.invoke(CommandInvocation(context, "plan"), services)
    assert review.presentation is not None
    panel = MarkdownViewData.from_payload(review.presentation.data)
    assert not panel.actions and "/plan off" in panel.content
    before = (services.read_state("session"), services.overlay_state(), tuple(services.staged_events))
    denied = plan_approve.invoke(CommandInvocation(context, "plan.approve"), services)
    assert denied.status == "error" and "01-check-docs.md" in str(denied.error)
    assert (services.read_state("session"), services.overlay_state(), tuple(services.staged_events)) == before
    assert services.overlay == "read-only"
    assert plan_off.invoke(CommandInvocation(context, "plan.off"), services).status == "ok"
    assert services.overlay is None and plan_context(context, services) is None


def test_plan_unicode_focus_preserves_non_ascii_slug(tmp_path: Path) -> None:
    services = FakeServices(owner="plan", local_root=tmp_path / "local")
    context = _context(tmp_path)

    entered = plan_command.invoke(CommandInvocation(context, "plan", {"focus": "重构 auth/OAuth 流程！"}), services)
    assert entered.status == "ok" and entered.data is not None
    assert entered.data["plan_uri"] == "local://plans/01-重构-auth-oauth-流程.md"


def test_plan_role_falls_back_to_slow_and_plan_off_discards_handoff(tmp_path: Path) -> None:
    services = FakeServices(owner="plan", local_root=tmp_path / "local", model_roles={"slow": "anthropic/claude-opus-4"})
    context = _context(tmp_path)

    # plan.approve fails cleanly when plan mode is inactive and no draft was started.
    denied = plan_approve.invoke(CommandInvocation(context, "plan.approve", {}), services)
    assert denied.status == "error"

    entered = plan_command.invoke(CommandInvocation(context, "plan", {}), services)
    assert entered.data is not None and entered.data["model"] == "anthropic/claude-opus-4"
    assert entered.data["plan_uri"] == "local://plans/01-plan.md"

    services.read_only = True
    off = plan_off.invoke(CommandInvocation(context, "plan.off"), services)
    assert off.data == {"active": False, "changed": True, "read_only": True}
    assert off.output == f"{DISABLED_OUTPUT}\n{READ_ONLY_AFTER_PLAN}"
    assert plan_context(context, services) is None

    again = plan_off.invoke(CommandInvocation(context, "plan.off"), services)
    assert again.data == {"active": False, "changed": False, "read_only": True}


def test_plan_factory_declares_schema_deactivation_and_uri_validation() -> None:
    import pytest

    plugin = create_plugin({"providers": {}})
    assert [cmd.definition.name for cmd in plugin.commands] == ["plan", "plan.list", "plan.use", "plan.approve", "plan.off"]
    assert plugin.tools == ()
    assert [view.name for view in plugin.views] == ["status", "draft"]
    assert plugin.prepare_deactivate is not None
    assert prepare_plan_deactivation({}, "session", "s", None) == {}
    with pytest.raises(ValueError, match="plan_uri"):
        PlanState.from_payload({"schema_version": 1, "phase": "drafting", "plan_uri": "plan.md"})
    with pytest.raises(ValueError, match="plugin plan config has unsupported keys"):
        create_plugin({"enabled": True})
