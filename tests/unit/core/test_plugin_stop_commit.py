"""Lease-exit freezing across normal return, throw, suspension, and cancellation."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.core.cancellation import Cancellation
from voidcode.core.child_contracts import ChildCompletionReceipt
from voidcode.core.plugins import (
    EMPTY_STAGED,
    CommandInvocationOutcome,
    FrozenStaged,
    PluginRuntime,
    PluginSource,
    ToolInvocationOutcome,
    ToolSuspension,
)
from voidcode.core.storage.store import ObserverReceiptRecord, SqliteStore
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.observed_effects import ObservedEffects
from voidcode.sdk.services import PluginBudget, ProcessResult
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    Change,
    ConfirmedStop,
    ToolCall,
    ToolFailure,
    ToolSuccess,
    UnconfirmedStop,
)

PLUGIN_ID = "stop-fixture"

_PLUGIN_SOURCE = '''"""Fixture tools and commands exercising every lease-exit staging combination."""

from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.tools import tool
from voidcode.sdk.commands import command
from voidcode.sdk import AskRequestDraft, FormField
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.services import ChildPublicationDraft, PluginBudget
from voidcode.sdk.tools import (
    TextOutput,
    ToolEffect,
    ToolFailure,
    ToolSuccess,
    UnconfirmedStop,
)

_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}
_EFFECTS = frozenset({ToolEffect.READ, ToolEffect.EXECUTE, ToolEffect.SESSION})


def _stage_all(services, *, with_publication: bool = False):
    _state, version = services.get_state("session")
    services.replace_state({"mapping": ["child-1"]}, version)
    services.stage_event("mapped", {"task_id": "child-1"})
    services.enqueue_continuation({"step": "next"})
    services.cancel_continuations()
    services.acknowledge_child_completion("child-done", "run-done")
    services.set_budget(since_sequence=0, max_total_tokens=42)
    services.run_process(["stub-observe"])
    if with_publication:
        services.publish_child_result(ChildPublicationDraft(output="yielded"))


@tool(name='normal_success', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def normal_success(args, *, context, services):
    _stage_all(services, with_publication=True)
    return ToolSuccess('normal_success', TextOutput("ok"))


@tool(name='normal_failure', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def normal_failure(args, *, context, services):
    _stage_all(services, with_publication=True)
    return ToolFailure('normal_failure', "returned failure")


@tool(name='throwing_tool', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def throwing_tool(args, *, context, services):
    _stage_all(services, with_publication=True)
    raise RuntimeError("boom")


@tool(name='swallowed_suspend', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def swallowed_suspend_tool(args, *, context, services):
    _stage_all(services)
    try:
        services.suspend_for_ask(AskRequestDraft(title="Ask", questions=(FormField(name="q", label="Q"),)))
    except BaseException:
        return ToolSuccess('swallowed_suspend', TextOutput("swallowed"))


@tool(name='suspending_tool', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def suspending_tool(args, *, context, services):
    _stage_all(services)
    services.suspend_for_ask(AskRequestDraft(title="Ask", questions=(FormField(name="q", label="Q"),)))


@tool(name='observed_stop', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def observed_stop(args, *, context, services):
    _stage_all(services, with_publication=True)
    return ToolFailure('observed_stop', "observed stop", execution=UnconfirmedStop(cancellation_signalled=True))


@tool(name='plain_cancel', description='', args=JsonArguments(_SCHEMA), effects=_EFFECTS)
def plain_cancel(args, *, context, services):
    _stage_all(services, with_publication=True)
    return ToolFailure('plain_cancel', "plain cancellation")


@command(name='cmd.normal', description='', args=JsonArguments({}), effects=_EFFECTS)
def normal_command(args, *, invocation, services):
    _stage_all(services)
    return CommandResult(status="ok", output="cmd ok")


@command(name='cmd.throw', description='', args=JsonArguments({}), effects=_EFFECTS)
def throwing_command(args, *, invocation, services):
    _stage_all(services)
    raise RuntimeError("cmd boom")


@command(name='cmd.preserve_cancel', description='', args=JsonArguments({}), effects=_EFFECTS, preserve_cancelled_result=True)
def preserving_cancel_command(args, *, invocation, services):
    _stage_all(services)
    return CommandResult(status="error", error="partial cancelled body", data={"partial": True})


@command(name='cmd.default_cancel', description='', args=JsonArguments({}), effects=_EFFECTS)
def default_cancel_command(args, *, invocation, services):
    _stage_all(services)
    return CommandResult(status="error", error="ignored on default cancel")


def create_plugin(config):
    return Plugin(
        tools=(
            normal_success,
            normal_failure,
            throwing_tool,
            swallowed_suspend_tool,
            suspending_tool,
            observed_stop,
            plain_cancel,
        ),
        commands=(
            normal_command,
            throwing_command,
            preserving_cancel_command,
            default_cancel_command,
        ),
    )
'''

_OBSERVED_CHANGE = Change("observed.txt", "update")
_STUB_PROCESS_RESULT = ProcessResult(
    exit_code=0,
    stdout="",
    stderr="",
    duration_ms=1,
    effects=ObservedEffects(changes=(_OBSERVED_CHANGE,)),
)


def _runtime(tmp_path: Path) -> tuple[SqliteStore, PluginRuntime, Path]:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "__init__.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = SqliteStore(tmp_path / "state" / "voidcode.db")
    store.put_revision({"plugins": []}, revision_id="rev-stop")
    store.record_workspace_revision(str(workspace), "rev-stop")
    store.create_session("parent-1", str(workspace), "rev-stop")
    store.create_child_session(
        "session-1",
        str(workspace),
        "rev-stop",
        parent_session_id="parent-1",
        root_session_id="parent-1",
        depth=1,
        birth={"root_id": "root-1", "root_action_budget": None},
    )
    store.create_child_session(
        "child-done",
        str(workspace),
        "rev-stop",
        parent_session_id="session-1",
        root_session_id="parent-1",
        depth=2,
        birth={"root_id": "root-1", "root_action_budget": None},
    )
    runtime = PluginRuntime(
        (PluginSource(root=source, plugin_id=PLUGIN_ID, config={}),),
        workspace=workspace,
        revision_id="rev-stop",
        store=store,
        acknowledge_child_completion_callback=lambda *_args: ChildCompletionReceipt(
            source_session_id="session-1",
            event_sequence=7,
            notice_id=None,
        ),
    )
    runtime.processes.run = lambda *args, **kwargs: _STUB_PROCESS_RESULT  # type: ignore[method-assign]
    return store, runtime, workspace


def _context(workspace: Path, abort: Cancellation) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="session-1",
        run_id="run-1",
        invocation_id="inv-1",
        revision_id="rev-stop",
        actor="model",
        root_action_id="root-1",
        abort_signal=abort,
    )


def _assert_full_staged(staged: FrozenStaged) -> None:
    [state] = staged.state
    assert state.owner == PLUGIN_ID
    assert state.scope == "session"
    assert state.scope_key == "session-1"
    assert state.payload == {"mapping": ("child-1",)}
    [event] = staged.events
    assert event.event_type == f"plugin.{PLUGIN_ID}.mapped"
    assert event.payload == {"task_id": "child-1"}
    assert len(staged.continuations) == 1
    assert len(staged.cancellations) == 1
    assert staged.observer_receipts == (ObserverReceiptRecord("session-1", 7, "@core/child-outcome"),)
    assert staged.budget == PluginBudget(owner=PLUGIN_ID, since_sequence=0, max_total_tokens=42)
    assert staged.observations == (_OBSERVED_CHANGE,)


def test_normal_tool_success_and_failure_commit_differences(tmp_path: Path) -> None:
    store, runtime, workspace = _runtime(tmp_path)
    try:
        success_outcome = runtime.invoke(ToolCall("normal_success", {}), context=_context(workspace, Cancellation()))
        failure_outcome = runtime.invoke(ToolCall("normal_failure", {}), context=_context(workspace, Cancellation()))
    finally:
        runtime.close()
        store.close()

    assert isinstance(success_outcome, ToolInvocationOutcome)
    assert isinstance(success_outcome.result, ToolSuccess)
    _assert_full_staged(success_outcome.staged)
    assert success_outcome.child_publication is not None
    assert success_outcome.child_publication.output == "yielded"

    assert isinstance(failure_outcome, ToolInvocationOutcome)
    assert isinstance(failure_outcome.result, ToolFailure)
    _assert_full_staged(failure_outcome.staged)
    assert failure_outcome.child_publication is None


def test_throwing_and_swallowed_suspend_tools_keep_only_observations(tmp_path: Path) -> None:
    store, runtime, workspace = _runtime(tmp_path)
    try:
        throw_outcome = runtime.invoke(ToolCall("throwing_tool", {}), context=_context(workspace, Cancellation()))
        swallowed_outcome = runtime.invoke(ToolCall("swallowed_suspend", {}), context=_context(workspace, Cancellation()))
    finally:
        runtime.close()
        store.close()

    for outcome in (throw_outcome, swallowed_outcome):
        assert isinstance(outcome, ToolInvocationOutcome)
        assert isinstance(outcome.result, ToolFailure)
        assert outcome.result.execution == ConfirmedStop(cancellation_signalled=False)
        assert outcome.staged == FrozenStaged(observations=(_OBSERVED_CHANGE,))
        assert outcome.child_publication is None


def test_suspending_tool_freezes_when_active_and_discards_when_cancelled(tmp_path: Path) -> None:
    store, runtime, workspace = _runtime(tmp_path)
    try:
        with pytest.raises(ToolSuspension) as exc_info:
            runtime.invoke(ToolCall("suspending_tool", {}), context=_context(workspace, Cancellation()))
        _assert_full_staged(exc_info.value.staged)

        abort = Cancellation()
        abort.set_cancelled(True, reason="test stop")
        cancelled_outcome = runtime.invoke(ToolCall("suspending_tool", {}), context=_context(workspace, abort))
    finally:
        runtime.close()
        store.close()

    assert isinstance(cancelled_outcome, ToolInvocationOutcome)
    assert isinstance(cancelled_outcome.result, ToolFailure)
    assert cancelled_outcome.result.execution == CONFIRMED_CANCELLED_STOP
    assert cancelled_outcome.staged == EMPTY_STAGED
    assert cancelled_outcome.child_publication is None


def test_cancelled_observed_stop_preserves_staged_work_without_publication(tmp_path: Path) -> None:
    abort = Cancellation()
    abort.set_cancelled(True, reason="test stop")
    store, runtime, workspace = _runtime(tmp_path)
    try:
        outcome = runtime.invoke(
            ToolCall(tool_name="observed_stop", arguments={}),
            context=_context(workspace, abort),
        )
    finally:
        runtime.close()
        store.close()

    assert isinstance(outcome, ToolInvocationOutcome)
    assert isinstance(outcome.result, ToolFailure)
    assert outcome.result.execution == UnconfirmedStop(cancellation_signalled=True)
    _assert_full_staged(outcome.staged)
    assert outcome.child_publication is None


def test_cancelled_result_without_stop_observation_discards_staged_work(tmp_path: Path) -> None:
    abort = Cancellation()
    abort.set_cancelled(True, reason="test stop")
    store, runtime, workspace = _runtime(tmp_path)
    try:
        outcome = runtime.invoke(
            ToolCall(tool_name="plain_cancel", arguments={}),
            context=_context(workspace, abort),
        )
    finally:
        runtime.close()
        store.close()

    assert isinstance(outcome, ToolInvocationOutcome)
    assert isinstance(outcome.result, ToolFailure)
    assert outcome.result.execution is None
    assert outcome.staged == EMPTY_STAGED
    assert outcome.child_publication is None


def test_validation_rejection_has_the_same_outcome_shape(tmp_path: Path) -> None:
    store, runtime, workspace = _runtime(tmp_path)
    try:
        outcome = runtime.invoke(
            ToolCall(tool_name="observed_stop", arguments={"unexpected": True}),
            context=_context(workspace, Cancellation()),
        )
    finally:
        runtime.close()
        store.close()

    assert isinstance(outcome, ToolInvocationOutcome)
    assert isinstance(outcome.result, ToolFailure)
    assert "Input validation error" in outcome.result.error
    assert outcome.staged == EMPTY_STAGED


def test_command_exit_modes_preserve_distinct_staged_subsets(tmp_path: Path) -> None:
    store, runtime, workspace = _runtime(tmp_path)
    try:
        normal = runtime.invoke_command("session-1", "cmd.normal", {}, context=_context(workspace, Cancellation()))
        thrown = runtime.invoke_command("session-1", "cmd.throw", {}, context=_context(workspace, Cancellation()))

        abort = Cancellation()
        abort.set_cancelled(True, reason="user cancel")
        preserved = runtime.invoke_command("session-1", "cmd.preserve_cancel", {}, context=_context(workspace, abort))
        default_cancel = runtime.invoke_command("session-1", "cmd.default_cancel", {}, context=_context(workspace, abort))
    finally:
        runtime.close()
        store.close()

    assert isinstance(normal, CommandInvocationOutcome)
    assert normal.result == CommandResult(status="ok", output="cmd ok")
    assert normal.cancelled is False
    _assert_full_staged(normal.staged)

    assert isinstance(thrown, CommandInvocationOutcome)
    assert thrown.result.status == "error"
    assert "cmd boom" in (thrown.result.error or "")
    assert thrown.cancelled is False
    assert thrown.staged == FrozenStaged(observations=(_OBSERVED_CHANGE,))

    assert isinstance(preserved, CommandInvocationOutcome)
    assert preserved.result == CommandResult(status="error", error="partial cancelled body", data={"partial": True})
    assert preserved.cancelled is True
    assert preserved.staged.state == ()
    assert preserved.staged.continuations == ()
    assert preserved.staged.cancellations == ()
    assert preserved.staged.budget is None
    assert len(preserved.staged.events) == 1
    assert preserved.staged.events[0].event_type == f"plugin.{PLUGIN_ID}.mapped"
    assert preserved.staged.observations == (_OBSERVED_CHANGE,)

    assert isinstance(default_cancel, CommandInvocationOutcome)
    assert default_cancel.result.status == "error"
    assert default_cancel.result.data == {"cancelled": True}
    assert default_cancel.cancelled is True
    assert default_cancel.staged == FrozenStaged(observations=(_OBSERVED_CHANGE,))
