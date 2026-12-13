"""Workflows plugin: config, snapshots, state, and driver classification without a core."""

import asyncio
import hashlib
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from tests.fixtures.narrowing import at_path
from voidcode.plugins.workflows.config import parse_workflows_config
from voidcode.plugins.workflows.constants import RunStatus
from voidcode.plugins.workflows.driver import (
    _encode_result,
    _split_group,
)
from voidcode.plugins.workflows.lifecycle import prepare_workflows_deactivation
from voidcode.plugins.workflows.nodes import (
    _CancelledNode,
    _ParkedNode,
    _PausedRun,
)
from voidcode.plugins.workflows.source import (
    load_workflow_script,
    snapshot_workflow_source,
)
from voidcode.plugins.workflows.state import (
    WorkflowNode,
    WorkflowRun,
    WorkflowState,
)
from voidcode.sdk.commands import CommandPresentation, CommandResult


def _data(result: CommandResult) -> Mapping[str, object]:
    assert result.data is not None, result
    return result.data


def _presentation(result: CommandResult) -> CommandPresentation:
    assert result.presentation is not None, result
    return result.presentation


def test_config_accepts_workflows_and_reserved_providers_only() -> None:
    assert dict(parse_workflows_config(None)) == {}
    assert dict(parse_workflows_config({"workflows": {"review": "flows/review.py"}, "providers": {}})) == {"review": "flows/review.py"}
    with pytest.raises(ValueError, match="plugin workflows config has unsupported keys"):
        parse_workflows_config({"workflows": {}, "inline": "run()"})
    with pytest.raises(ValueError, match="plugin workflows config has unsupported keys"):
        parse_workflows_config({"workflows": {}, "join_slice_seconds": 5})
    for bad in ("../escape.py", "/abs.py", "flows/review.txt"):
        with pytest.raises(ValueError, match="workspace-relative .py"):
            parse_workflows_config({"workflows": {"bad": bad}})
    with pytest.raises(ValueError, match="non-empty string"):
        parse_workflows_config({"workflows": {"bad": ""}})


def test_snapshot_reads_without_executing_and_load_validates_entry(tmp_path: Path) -> None:
    marker = tmp_path / "executed.txt"
    script = tmp_path / "evil.py"
    script.write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\nasync def run(ctx, task):\n    return 'ok'\n",
        encoding="utf-8",
    )
    relative, source, digest = snapshot_workflow_source({"evil": "evil.py"}, tmp_path, "evil")
    assert relative == "evil.py" and digest == hashlib.sha256(source).hexdigest()
    assert not marker.exists()
    loaded = load_workflow_script("evil", relative, source)
    assert asyncio.run(loaded.entry(object(), "task")) == "ok"
    with pytest.raises(ValueError, match="unknown workflow"):
        snapshot_workflow_source({"evil": "evil.py"}, tmp_path, "missing")
    with pytest.raises(ValueError, match="must define 'async def run"):
        load_workflow_script("evil", relative, b"async def not_run(ctx, task):\n    return 1\n")
    with pytest.raises(ValueError, match="exactly \\(ctx, task\\)"):
        load_workflow_script("evil", relative, b"async def run(ctx):\n    return 1\n")


def test_run_round_trip_rejects_unknown_and_missing_fields() -> None:
    run = WorkflowRun(
        run_id="r1",
        session_id="s1",
        workflow="review",
        source_path="flows/review.py",
        source_sha256="a" * 64,
        task="review this",
        input_sha256="c" * 64,
        nodes=(WorkflowNode(key="a", status="completed", output="done"),),
        result="summary",
        result_bytes=7,
    )
    with pytest.raises(ValueError, match="not supported"):
        WorkflowRun.from_payload({**run.to_payload(), "inline": True})
    tampered = run.to_payload()
    del tampered["task"]
    with pytest.raises(ValueError, match="missing field"):
        WorkflowRun.from_payload(tampered)
    bad_version = run.to_payload()
    bad_version["schema_version"] = True
    with pytest.raises(ValueError, match="schema_version"):
        WorkflowRun.from_payload(bad_version)
    bad_version["schema_version"] = 1.0
    with pytest.raises(ValueError, match="schema_version"):
        WorkflowRun.from_payload(bad_version)


def test_deactivation_parks_live_runs_and_keeps_terminal_ones() -> None:
    def _run(run_id: str, status: RunStatus) -> WorkflowRun:
        return WorkflowRun(
            run_id=run_id,
            session_id="s",
            workflow="w",
            source_path="w.py",
            source_sha256="a" * 64,
            task="t",
            input_sha256="c" * 64,
            status=status,
        )

    payload = {"schema_version": 1, "runs": {rid: _run(rid, status).to_payload() for rid, status in (("a", "running"), ("b", "completed"))}}
    parked = WorkflowState.from_payload(prepare_workflows_deactivation(payload, "session", "s", 1))
    assert parked.runs["a"].status == "parked"
    assert parked.runs["b"].status == "completed"


def test_prepare_workflows_fork_rebinds_session_clears_pruned_and_interrupts_live_nodes() -> None:
    from voidcode.plugins.workflows.lifecycle import prepare_workflows_fork
    from voidcode.plugins.workflows.state import (
        WorkflowNode,
        WorkflowRun,
        WorkflowState,
    )
    from voidcode.sdk.plugin import ForkChildContext, ForkPrunedChildContext, SessionForkContext

    live_run = WorkflowRun(
        run_id="run-live",
        session_id="src-sess",
        workflow="w",
        source_path="w.py",
        source_sha256="a" * 64,
        task="t",
        input_sha256="b" * 64,
        status="running",
        action_id="bg-action-1",
        nodes=(
            WorkflowNode(key="done", status="completed", agent="review", child_session_id="c-done", output="ok"),
            WorkflowNode(key="live", status="running", agent="review", child_session_id="c-live"),
            WorkflowNode(key="pruned", status="waiting", agent="review", child_session_id="c-pruned"),
        ),
    )
    payload = WorkflowState(runs={"run-live": live_run}).to_payload()
    ctx = SessionForkContext(
        source_session_id="src-sess",
        target_session_id="fork-sess",
        through_sequence=10,
        forked_children={
            "c-done": ForkChildContext(logical_child_id="c-done", physical_child_id="fork-c-done", source_child_id="c-done", through_sequence=4),
            "c-live": ForkChildContext(logical_child_id="c-live", physical_child_id="fork-c-live", source_child_id="c-live", through_sequence=2),
        },
        pruned_children={
            "c-pruned": ForkPrunedChildContext(logical_child_id="c-pruned", source_child_id="c-pruned"),
        },
    )
    forked = WorkflowState.from_payload(prepare_workflows_fork(payload, ctx))
    run = forked.runs["run-live"]
    assert run.session_id == "fork-sess"
    assert run.status == "parked"
    assert run.action_id is None
    done_node = run.node("done")
    assert done_node is not None and done_node.status == "completed" and done_node.child_session_id == "c-done"
    live_node = run.node("live")
    assert live_node is not None and live_node.status == "interrupted" and live_node.child_session_id == "c-live"
    pruned_node = run.node("pruned")
    assert pruned_node is not None and pruned_node.status == "interrupted" and pruned_node.child_session_id is None
    assert "pruned" in (pruned_node.error or "")


def test_group_split_keeps_rests_apart_from_failures() -> None:
    group = BaseExceptionGroup("nodes", [_ParkedNode("a", "waiting", None), _PausedRun(), ValueError("boom")])
    rests, failures = _split_group(group)
    assert len(rests) == 2 and len(failures) == 1
    nested = BaseExceptionGroup("outer", [group, _CancelledNode("b")])
    rests, failures = _split_group(nested)
    assert len(rests) == 3 and len(failures) == 1


def test_encode_result_distinguishes_null_empty_and_rejects_other_objects() -> None:
    assert _encode_result(None) == "null"
    assert _encode_result("") == ""
    assert _encode_result("null") == "null"
    with pytest.raises(ValueError):
        _encode_result(object())


def test_workflow_input_is_a_configured_selector_and_task_editor(tmp_path):
    from voidcode.plugins.workflows.commands import WorkflowCommand, WorkflowRunCommand
    from voidcode.sdk.commands import CommandInvocation, SlashEntry
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.views import FormViewData, MarkdownViewData, validate_form_submission

    context = ToolContext(tmp_path, "s", "r", "i", "v", "user")
    command = WorkflowRunCommand({"review": "flows/review.py", "test": "flows/test.py"})
    services = FakeServices()
    assert command.definition.entry is None
    browser = WorkflowCommand({"review": "flows/review.py", "test": "flows/test.py"})
    assert browser.definition.entry == SlashEntry()
    panel = browser.invoke(CommandInvocation(context, "workflow"), services)
    assert panel.status == "ok"
    assert MarkdownViewData.from_payload(panel.presentation.data).actions[0].action == "workflow.run"
    form = FormViewData.from_payload(command.prepare_input(CommandInvocation(context, "workflow.run"), services).data)
    options = form.fields[0].options
    assert options is not None
    assert [option.id for option in options] == ["review", "test"]
    assert validate_form_submission(form, {"workflow": "test", "task": "Check changes"}) == {"workflow": "test", "task": "Check changes"}
    assert WorkflowRunCommand().prepare_input(CommandInvocation(context, "workflow.run"), services).view_type == "notice"


def test_workflow_run_inputs_filter_terminal_and_inapplicable_runs(tmp_path):
    from voidcode.plugins.workflows.commands import (
        WorkflowCancelCommand,
        WorkflowPauseCommand,
        WorkflowResumeCommand,
        WorkflowStatusCommand,
    )
    from voidcode.sdk.commands import CommandInvocation
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.views import FormViewData

    for command_type in (WorkflowStatusCommand, WorkflowPauseCommand, WorkflowResumeCommand, WorkflowCancelCommand):
        assert command_type.definition.entry is None

    runs = {
        status: WorkflowRun(
            run_id=status,
            session_id="s",
            workflow="review",
            source_path="review.py",
            source_sha256="a" * 64,
            task="t",
            input_sha256="c" * 64,
            status=status,
        )
        for status in ("running", "paused", "completed")
    }

    services = FakeServices(session_id="s")
    services.seed_state(WorkflowState(runs=runs).to_payload(), version=1)

    context = ToolContext(tmp_path, "s", "r", "i", "v", "user")
    for command, expected in [(WorkflowStatusCommand(), set(runs)), (WorkflowPauseCommand(), {"running"}), (WorkflowResumeCommand(), {"paused"})]:
        form = FormViewData.from_payload(command.prepare_input(CommandInvocation(context, command.definition.name), services).data)
        options = form.fields[0].options
        assert options is not None
        assert {option.id for option in options} == expected


@pytest.mark.parametrize("status", ["running", "paused", "completed"])
def test_workflow_details_page_nodes_and_utf8_results_without_mutation(tmp_path, status):
    from voidcode.plugins.workflows.commands import WorkflowStatusCommand
    from voidcode.sdk.commands import CommandInvocation
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.views import MarkdownViewData

    text = "任务🙂" * 2000
    run = WorkflowRun(
        run_id="run",
        session_id="s",
        workflow="review",
        source_path="review.py",
        source_sha256="a" * 64,
        task="t",
        input_sha256="c" * 64,
        status=status,
        nodes=tuple(WorkflowNode(key=f"node-{index}", output=text) for index in range(12)),
        result="summary",
    )
    state = WorkflowState(runs={"run": run}).to_payload()

    services = FakeServices(session_id="s")
    services.seed_state(state, version=1)

    command = WorkflowStatusCommand()
    context = ToolContext(tmp_path, "s", "r", "i", "v", "user")
    result = command.invoke(CommandInvocation(context, "workflow.status", {"run_id": "run"}), services)
    view = MarkdownViewData.from_payload(_presentation(result).data)
    actions = {action.action for action in view.actions}
    assert ("workflow.pause" in actions) == (status == "running")
    assert ("workflow.resume" in actions) == (status == "paused")
    assert ("workflow.cancel" in actions) == (status != "completed")
    next_nodes = next(action for action in view.actions if action.label == "Next nodes")
    later = command.invoke(CommandInvocation(context, next_nodes.action, next_nodes.arguments), services)
    assert "Nodes 10–12 of 12" in MarkdownViewData.from_payload(_presentation(later).data).content
    node_action = next(action for action in view.actions if action.label == "Read: node-0")
    arguments = dict(node_action.arguments)
    recovered = ""
    while True:
        detail = command.invoke(CommandInvocation(context, "workflow.status", arguments), services)
        page = MarkdownViewData.from_payload(_presentation(detail).data)
        page_text = at_path(_data(detail), "result", "text")
        assert isinstance(page_text, str)
        recovered += page_text
        assert page_text in page.content
        next_page = next((action for action in page.actions if action.label == "Next result page"), None)
        if next_page is None:
            break
        arguments = dict(next_page.arguments)
    assert recovered == text
    assert state == WorkflowState(runs={"run": run}).to_payload()


def test_cancel_command_cancels_the_descendant_subtree_and_notifies(tmp_path: Path) -> None:
    from tests.fixtures.fake_services import FakeServices
    from voidcode.plugins.workflows.commands import WorkflowCancelCommand
    from voidcode.plugins.workflows.state import _store
    from voidcode.sdk.commands import CommandInvocation
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.services import ChildOutcome

    services = FakeServices(session_id="s")
    run = WorkflowRun(
        run_id="run",
        session_id="s",
        workflow="review",
        source_path="review.py",
        source_sha256="a" * 64,
        task="t",
        input_sha256="c" * 64,
        status="running",
        notify_on_completion=True,
        nodes=(WorkflowNode(key="a", status="running", child_session_id="child-a"),),
    )
    state, version = _store(services).load()
    _store(services).save(state.with_run(run), version)
    services.roster["child-a"] = ChildOutcome(child_session_id="child-a", status="running", run_id="run-a")
    context = ToolContext(tmp_path, "s", "r", "i", "v", "user")
    result = WorkflowCancelCommand().invoke(CommandInvocation(context, "workflow.cancel", {"run_id": "run"}), services)
    assert result.status == "ok", result.error
    assert services.descendant_cancel_calls == [("child-a", "run-a", "workflow cancellation")]
    cancelled = _store(services).load()[0].runs["run"]
    assert cancelled.status == "cancelled" and cancelled.nodes[0].status == "cancelled"
    assert [payload["kind"] for payload, _key, _role in services.staged_continuations] == ["workflow_terminal"]


def test_declared_state_schema_matches_payload_and_refuses_a_version_bump() -> None:
    import jsonschema

    from voidcode.plugins.workflows import create_plugin
    from voidcode.plugins.workflows.constants import SCHEMA_VERSION

    plugin = create_plugin({})
    assert plugin.state.version == SCHEMA_VERSION
    schema = plugin.state.schema
    assert schema is not None
    state_schema = jsonschema.Draft202012Validator(schema)
    state_schema.validate(WorkflowState(runs={}).to_payload())
    with pytest.raises(jsonschema.ValidationError):
        state_schema.validate({"schema_version": SCHEMA_VERSION + 1, "runs": {}})
    invalid_boolean_version = {"schema_version": True, "runs": {}}
    with pytest.raises(jsonschema.ValidationError):
        state_schema.validate(invalid_boolean_version)
    with pytest.raises(ValueError, match="schema_version"):
        WorkflowState.from_payload(invalid_boolean_version)
    invalid_float_version = {"schema_version": 1.0, "runs": {}}
    with pytest.raises(ValueError, match="schema_version"):
        WorkflowState.from_payload(invalid_float_version)


def test_workflow_action_payload_and_task_json_guard() -> None:
    from voidcode.plugins.workflows.commands import _WorkflowRunArgs
    from voidcode.plugins.workflows.driver import _WorkflowActionPayload
    from voidcode.plugins.workflows.tool import _WorkflowRunToolArgs

    decoded = _WorkflowActionPayload.from_payload({"kind": "workflow", "run_id": "run-1", "workflow": "review"})
    assert decoded == _WorkflowActionPayload(run_id="run-1", workflow="review")
    with pytest.raises(ValueError, match="foreign action payload"):
        _WorkflowActionPayload.from_payload({"kind": "other", "run_id": "run-1", "workflow": "review"})

    cmd_args = _WorkflowRunArgs.model_validate({"workflow": "review"})
    assert cmd_args.task == ""
    tool_args = _WorkflowRunToolArgs.model_validate({"workflow": "review", "task": {"nested": [1, 2]}})
    assert tool_args.task == {"nested": (1, 2)}
    with pytest.raises(ValueError, match="must be a JSON value"):
        _WorkflowRunArgs.model_validate({"workflow": "review", "task": float("nan")})
    with pytest.raises(ValueError, match="must be a JSON value"):
        _WorkflowRunToolArgs.model_validate({"workflow": "review", "task": object()})


def test_workflows_static_context_lists_configured_workflows(tmp_path: Path) -> None:
    from voidcode.plugins.workflows import create_plugin
    from voidcode.sdk.invocation import ToolContext

    ctx = ToolContext(workspace=tmp_path, session_id="s-1", run_id="r-1", invocation_id="i-1", revision_id="rev-1", actor="model")
    empty_plugin = create_plugin({})
    assert empty_plugin.context is not None
    assert empty_plugin.context(ctx, FakeServices()) is None

    configured = create_plugin({"workflows": {"review": "workflows/review.py", "deploy": "workflows/deploy.py"}})
    assert configured.context is not None
    contribution = configured.context(ctx, FakeServices())
    assert contribution is not None and contribution.cache_scope == "static"
    assert "deploy (workflows/deploy.py)" in contribution.content
    assert "review (workflows/review.py)" in contribution.content
