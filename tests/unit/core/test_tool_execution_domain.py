"""Unit tests for tool execution domain (ToolExecutionManager, ToolExecutionHost, cancels_claimed)."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock

import pytest

from tests.fixtures.core_factory import tool_catalog
from tests.fixtures.narrowing import as_mapping
from voidcode.core._snapshot_contracts import ToolSnapshot
from voidcode.core.cancellation import Cancellation
from voidcode.core.engine.tool_execution import (
    AskParkDecision,
    AskParkState,
    CancelledToolDecision,
    ToolExecutionHost,
    ToolExecutionManager,
    cancels_claimed,
    decide_ask_park,
    decide_cancelled_tool_result,
)
from voidcode.core.events import EventType
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, FrozenStaged, ToolInvocationOutcome, ToolSuspension
from voidcode.core.storage.store import (
    EventDraft,
    ObserverReceiptRecord,
    SessionRecord,
    SessionStatus,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
)
from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk._ask_validation import SuspendAsk
from voidcode.sdk.codec import decode_tool_result, encode_provider_result
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.resources import TOOL_DOCUMENTATION_BODY_TYPE
from voidcode.sdk.services import ChildPublicationDraft, PluginBudget
from voidcode.sdk.tools import (
    Change,
    ConfirmedStop,
    OpaqueToolBody,
    OutputBounds,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolFailure,
    ToolSuccess,
    UnconfirmedStop,
)
from voidcode.sdk.views import FormField


def _make_session(session_id: str = "sess-tool-1") -> SessionRecord:
    return SessionRecord(
        session_id=session_id,
        workspace="/tmp/ws",
        status=SessionStatus.RUNNING,
        active_revision_id="rev-1",
        run_id="run-1",
        turn=1,
        last_event_sequence=1,
    )


def _make_execution(session_id: str = "sess-tool-1", tool_calls: tuple[ToolCall, ...] = ()) -> _Execution:
    sess = _make_session(session_id)
    cursor = _Cursor(logical_turn="turn-1", batch_sequence=1 if tool_calls else None)
    events: list[StoredEvent] = []
    if tool_calls:
        turn_res = ProviderTurnResult(tool_calls=tool_calls)
        events.append(
            StoredEvent(
                session_id,
                1,
                "run-1",
                EventType.MODEL_TURN,
                "provider",
                "model",
                "rev-1",
                {"result": encode_provider_result(turn_res)},
            )
        )
    return _Execution(sess, cursor, events, "run-1")


def test_cancels_claimed() -> None:
    # None claimed id or owner
    cancel = StagedCancellation(owner="own-1", continuation_id="cont-1")
    assert not cancels_claimed(cancel, None, "own-1")
    assert not cancels_claimed(cancel, "cont-1", None)

    # Different owner
    assert not cancels_claimed(cancel, "cont-1", "foreign-owner")

    # Matching owner and exact continuation_id
    assert cancels_claimed(cancel, "cont-1", "own-1")

    # Matching owner and wildcard continuation_id (None)
    wildcard = StagedCancellation(owner="own-1", continuation_id=None)
    assert cancels_claimed(wildcard, "cont-1", "own-1")

    # Mismatched continuation_id
    mismatch = StagedCancellation(owner="own-1", continuation_id="cont-other")
    assert not cancels_claimed(mismatch, "cont-1", "own-1")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (AskParkState(None, None, "interactive"), AskParkDecision.PARK),
        (AskParkState(None, None, None), AskParkDecision.PARK),
        (AskParkState(None, None, "unattended"), AskParkDecision.UNATTENDED),
        (AskParkState(4, None, "interactive"), AskParkDecision.ALREADY_PARKED),
        (AskParkState(None, "ask-1", "interactive"), AskParkDecision.ALREADY_PARKED),
        (AskParkState(4, "ask-1", "unattended"), AskParkDecision.ALREADY_PARKED),
    ],
)
def test_decide_ask_park(state: AskParkState, expected: AskParkDecision) -> None:
    assert decide_ask_park(state) is expected


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (ToolFailure("read", "stopped", execution=UnconfirmedStop(cancellation_signalled=True)), CancelledToolDecision.REPORT_FAILURE_BEFORE_STOP),
        (ToolFailure("read", "stopped", execution=ConfirmedStop(cancellation_signalled=True)), CancelledToolDecision.REPORT_FAILURE_BEFORE_STOP),
        (ToolFailure("read", "plain error"), CancelledToolDecision.STOP_WITHOUT_REPORT),
        (ToolSuccess("read", TextOutput("ok")), CancelledToolDecision.STOP_WITHOUT_REPORT),
    ],
)
def test_decide_cancelled_tool_result(result: ToolFailure | ToolSuccess, expected: CancelledToolDecision) -> None:
    assert decide_cancelled_tool_result(result) is expected


@pytest.mark.parametrize(
    ("bounds", "clipped", "requester_only"),
    [
        (OutputBounds(), False, False),
        (OutputBounds(truncated=True), False, False),
        (OutputBounds(partial=True), False, False),
        (OutputBounds(), True, False),
        (OutputBounds(), False, True),
    ],
)
def test_documentation_must_reach_the_model_in_full(bounds: OutputBounds, clipped: bool, requester_only: bool) -> None:
    call = ToolCall("read", {"path": "tool://lookup"}, "call")
    execution = _make_execution(tool_calls=(call,))
    target = EffectiveTool(ToolDefinition("lookup", "Lookup", deferred=True), None, "sample", "target-1")
    execution.catalog = tool_catalog(target)
    if requester_only:
        execution.cursor.deferred_sequence = 2
        request = {"request_id": "req", "result_delivery": "requester", "depth": 1}
        execution.events.append(StoredEvent("sess-tool-1", 2, "run-1", EventType.TOOL_DEFERRED, "core", "plugin", "rev-1", request))
    body = OpaqueToolBody({"type": TOOL_DOCUMENTATION_BODY_TYPE, "tool_name": "lookup"})
    result = ToolSuccess("read", TextOutput("tool documentation", bounds=bounds), body=body)
    host = MagicMock(spec=ToolExecutionHost)
    host.workspace = Path("/tmp/ws")
    host.prepare_report.return_value = (result, 10, clipped)
    ToolExecutionManager(host).report(execution, call, result)
    report = host.commit_pipeline.commit.call_args.args[3]
    if bounds.partial or bounds.truncated or clipped or requester_only:
        assert "documented_tool_digest" not in report.payload
    else:
        assert report.payload["documented_tool_digest"] == target.digest


def test_tool_execution_manager_invoke_cancelled_aborts() -> None:
    host = MagicMock(spec=ToolExecutionHost)
    default_abort = Cancellation()
    host.default_abort = default_abort
    host.active_abort.return_value = None
    default_abort.set_cancelled(True, reason="user abort", stop_cause="user_stop")

    manager = ToolExecutionManager(host)
    execution = _make_execution()
    call = ToolCall(tool_name="test_tool", arguments={})
    defn = ToolDefinition(name="test_tool", description="", input_schema={})

    snapshot = MagicMock(spec=ToolSnapshot)
    snapshot.catalog = tool_catalog()

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    manager.invoke(
        execution,
        call,
        EffectiveTool(definition=defn, tool=MagicMock(), owner="plugin-1", target_id="test_tool"),
    )
    host.turn_driver.stop.assert_called_once_with(execution, "user abort", stop_cause="user_stop")


def test_tool_execution_manager_invoke_native_tool() -> None:
    host = MagicMock(spec=ToolExecutionHost)
    host.workspace = Path("/tmp/ws")
    host.default_abort = Cancellation()
    host.active_abort.return_value = None
    host.prepare_report.return_value = (ToolSuccess("reload", TextOutput("ok")), 10, False)

    snapshot = MagicMock(spec=ToolSnapshot)
    native_def = ToolDefinition(name="reload", description="", input_schema={})
    snapshot.catalog = tool_catalog(EffectiveTool(native_def, None, "core", "reload"))

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    manager = ToolExecutionManager(host)
    call = ToolCall(tool_name="reload", arguments={"reason": "reload requested"})
    execution = _make_execution(tool_calls=(call,))

    # Host commit needs to record the intent sequence binding
    def fake_commit(exec_arg, status, kind, *events, checkpoint_bindings=(), **kwargs):
        if checkpoint_bindings:
            exec_arg.cursor.intent_sequence = 2
            exec_arg.events.append(StoredEvent("sess-tool-1", 2, "run-1", EventType.TOOL_INTENT, "core", "model", "rev-1", events[0].payload))
        return ()

    host.commit_pipeline.commit.side_effect = fake_commit

    result = manager.invoke(
        execution,
        call,
        snapshot.catalog.bindings["reload"],
        target_revision_id="rev-target",
    )
    assert result is None
    assert execution.events[1].payload["target_revision_id"] == "rev-target"
    drafts = [draft for invocation in host.commit_pipeline.commit.call_args_list for draft in invocation.args[3:]]
    request = next(draft for draft in drafts if draft.event_type == EventType.ACTIVATION_REQUESTED)
    assert request.payload["target_revision_id"] == "rev-target"


def test_tool_execution_manager_invoke_regular_tool_success() -> None:
    host = MagicMock(spec=ToolExecutionHost)
    host.workspace = Path("/tmp/ws")
    host.default_abort = Cancellation()
    host.active_abort.return_value = None
    host.session_read_only.return_value = False
    host.governance.catalog.return_value = tool_catalog()
    host.prepare_report.return_value = (ToolSuccess("my_tool", TextOutput("ok")), 10, False)

    snapshot = MagicMock(spec=ToolSnapshot)
    snapshot.revision_id = "rev-1"

    tool_res = ToolSuccess("my_tool", TextOutput("ok"))
    outcome = ToolInvocationOutcome(result=tool_res)
    tool_instance = MagicMock()
    snapshot.plugin_runtime.invoke_resolved.return_value = outcome

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    host.governance.post_tool_hooks.side_effect = lambda exec_arg, snap_arg, c, res: res

    manager = ToolExecutionManager(host)
    call = ToolCall(tool_name="my_tool", arguments={})
    execution = _make_execution(tool_calls=(call,))
    defn = ToolDefinition(name="my_tool", description="", input_schema={})
    snapshot.catalog = tool_catalog(EffectiveTool(defn, tool_instance, "plugin-1", "my_tool"))

    # Host commit records intent
    def fake_commit(exec_arg, status, kind, *events, checkpoint_bindings=(), **kwargs):
        if checkpoint_bindings:
            exec_arg.cursor.intent_sequence = 2
            exec_arg.events.append(
                StoredEvent("sess-tool-1", 2, "run-1", EventType.TOOL_INTENT, "core", "model", "rev-1", {"invocation_id": "inv-1"})
            )
        return ()

    host.commit_pipeline.commit.side_effect = fake_commit

    res = manager.invoke(
        execution,
        call,
        snapshot.catalog.bindings["my_tool"],
    )
    assert res is None
    host.governance.post_tool_hooks.assert_called_once()


def test_tool_execution_manager_park_suspended_tool_unattended() -> None:
    host = MagicMock(spec=ToolExecutionHost)
    host.default_abort = Cancellation()
    host.workspace = Path("/tmp/ws")
    host.prepare_report.return_value = (ToolFailure("ask_tool", "unattended"), 10, False)

    snapshot = MagicMock(spec=ToolSnapshot)
    snapshot.catalog = tool_catalog()

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    manager = ToolExecutionManager(host)
    call = ToolCall(tool_name="ask_tool", arguments={})
    execution = _make_execution(tool_calls=(call,))
    execution.interaction = "unattended"

    suspension = ToolSuspension(
        park=SuspendAsk(AskRequestDraft(title="Pick", questions=(FormField(name="answer", label="Answer"),))),
        staged=FrozenStaged(),
    )

    effective = EffectiveTool(
        definition=ToolDefinition(name="ask_tool", description="", input_schema={}),
        tool=MagicMock(),
        owner="plugin-1",
        target_id="ask_tool",
    )
    snapshot.catalog = tool_catalog(effective)
    res = manager.park_suspended_tool(
        execution,
        call,
        effective,
        suspension,
        Cancellation(),
        origin_visible_tools=(),
        origin_readonly=False,
    )
    assert res is None
    # Report should have been called with failure
    assert host.commit_pipeline.commit.call_count == 1
    committed_event_draft = host.commit_pipeline.commit.call_args[0][3]
    assert committed_event_draft.event_type == EventType.TOOL_COMPLETED
    assert committed_event_draft.payload["result"]["status"] == "error"


def test_tool_execution_manager_interrupt_batch() -> None:
    host = MagicMock(spec=ToolExecutionHost)
    host.workspace = Path("/tmp/ws")
    host.prepare_report.return_value = (ToolFailure("tool_a", "interrupted"), 10, False)

    snapshot = MagicMock(spec=ToolSnapshot)
    snapshot.catalog = tool_catalog()

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    manager = ToolExecutionManager(host)
    call = ToolCall(tool_name="tool_a", arguments={})
    execution = _make_execution(tool_calls=(call,))

    manager.interrupt_batch(execution)
    assert execution.cursor.batch_sequence is None
    assert host.commit_pipeline.commit.call_count == 1
    committed_event_draft = host.commit_pipeline.commit.call_args[0][3]
    assert committed_event_draft.event_type == EventType.TOOL_INTERRUPTED


def _cancelled_invocation(
    result: ToolSuccess | ToolFailure,
    *,
    staged_state: tuple[StagedStateUpdate, ...] = (),
    staged_events: tuple[EventDraft, ...] = (),
    staged_continuations: tuple[StagedContinuationDraft, ...] = (),
    staged_cancellations: tuple[StagedCancellation, ...] = (),
    staged_observer_receipts: tuple[ObserverReceiptRecord, ...] = (),
    staged_budget: PluginBudget | None | Literal["clear"] = None,
    staged_wakeups: tuple[StagedWakeup, ...] = (),
    staged_wakeup_cancels: tuple[StagedWakeupCancel, ...] = (),
    staged_observations: tuple[Change, ...] = (),
    child_publication: ChildPublicationDraft | None = None,
) -> tuple[MagicMock, list[tuple[str, tuple[EventDraft, ...], dict[str, object]]], _Execution, ToolCall, EffectiveTool, object]:
    """Invoke one tool against a cancelled run and record every host commit and stop."""
    host = MagicMock(spec=ToolExecutionHost)
    host.workspace = Path("/tmp/ws")
    host.default_abort = Cancellation()
    abort = Cancellation()
    host.active_abort.return_value = abort
    host.session_read_only.return_value = False
    host.governance.catalog.return_value = tool_catalog()
    host.prepare_report.side_effect = lambda reported: (reported, 10, False)
    sentinel = object()
    host.turn_driver.stop.return_value = sentinel

    definition = ToolDefinition(name="my_tool", description="", input_schema={})
    snapshot = MagicMock(spec=ToolSnapshot)
    snapshot.revision_id = "rev-1"
    outcome = ToolInvocationOutcome(
        result=result,
        staged=FrozenStaged(
            state=staged_state,
            events=staged_events,
            continuations=staged_continuations,
            cancellations=staged_cancellations,
            observer_receipts=staged_observer_receipts,
            budget=staged_budget,
            wakeups=staged_wakeups,
            wakeup_cancels=staged_wakeup_cancels,
            observations=staged_observations,
        ),
        child_publication=child_publication,
    )

    def invoke_outcome(*args: object, **kwargs: object) -> ToolInvocationOutcome:
        # Cancellation lands while the tool is running, after its intent is durable.
        abort.set_cancelled(True, reason="owner stopped the run", stop_cause="owner_cancel")
        return outcome

    tool_instance = MagicMock()
    snapshot.plugin_runtime.invoke_resolved.side_effect = invoke_outcome

    @contextmanager
    def dispatch_cm(desc: str):
        yield snapshot

    host.dispatch.side_effect = dispatch_cm

    timeline: list[tuple[str, tuple[EventDraft, ...], dict[str, object]]] = []

    def fake_commit(exec_arg, status, kind, *events, checkpoint_bindings=(), **kwargs):
        if checkpoint_bindings:
            exec_arg.cursor.intent_sequence = 2
            exec_arg.events.append(
                StoredEvent("sess-tool-1", 2, "run-1", EventType.TOOL_INTENT, "core", "model", "rev-1", {"invocation_id": "inv-1"})
            )
        timeline.append(("commit", events, kwargs))
        return ()

    host.commit_pipeline.commit.side_effect = fake_commit
    host.turn_driver.stop.side_effect = lambda *args, **kwargs: timeline.append(("stop", (), {})) or sentinel

    call = ToolCall(tool_name="my_tool", arguments={})
    execution = _make_execution(tool_calls=(call,))
    effective = EffectiveTool(definition=definition, tool=tool_instance, owner="plugin-1", target_id="my_tool")
    snapshot.catalog = tool_catalog(effective)
    assert ToolExecutionManager(host).invoke(execution, call, effective) is sentinel
    return host, timeline, execution, call, effective, sentinel


@pytest.mark.parametrize(
    "observation",
    [ConfirmedStop(cancellation_signalled=True), UnconfirmedStop(cancellation_signalled=True)],
    ids=["confirmed", "unconfirmed"],
)
def test_cancelled_tool_stop_observation_is_committed_before_stop(observation) -> None:
    staged_state = (StagedStateUpdate("plugin-1", "session", "sess-tool-1", {"stopped": True}, 0, 1),)
    staged_events = (EventDraft("plugin.stop_staged", "plugin", "plugin", {"observed": True}),)
    staged_conts = (StagedContinuationDraft("cont-1", "plugin-1", "@core/test", {"queued": True}),)
    staged_cancels = (StagedCancellation(owner="plugin-1"),)
    staged_receipts = (ObserverReceiptRecord("sess-tool-1", 9, "observer"),)
    staged_budget = PluginBudget(owner="plugin-1", max_total_tokens=10)
    staged_observations = (Change("observed.txt", "update"),)
    result = ToolFailure("my_tool", "external effects unknown", execution=observation)

    host, timeline, execution, _call, _definition, _sentinel = _cancelled_invocation(
        result,
        staged_state=staged_state,
        staged_events=staged_events,
        staged_continuations=staged_conts,
        staged_cancellations=staged_cancels,
        staged_observer_receipts=staged_receipts,
        staged_budget=staged_budget,
        staged_observations=staged_observations,
    )

    # The result commits before the run stop, and the remaining batch is not touched here.
    assert [entry[0] for entry in timeline] == ["commit", "commit", "stop"]
    report_events = timeline[1][1]
    assert [event.event_type for event in report_events] == [EventType.TOOL_INTERRUPTED, "plugin.stop_staged"]
    decoded = decode_tool_result(as_mapping(report_events[0].payload["result"], what="result"))
    assert isinstance(decoded, ToolFailure)
    assert decoded.execution == observation
    report_kwargs = timeline[1][2]
    assert report_kwargs["staged_state"] == staged_state
    assert report_kwargs["staged_continuations"] == staged_conts
    assert report_kwargs["staged_cancellations"] == staged_cancels
    assert report_kwargs["staged_budgets"] == (StagedBudgetUpdate(owner="plugin-1", action="set", budget=staged_budget),)
    assert report_kwargs["observer_receipts"] == staged_receipts
    prepared = host.prepare_report.call_args.args[0]
    assert isinstance(prepared, ToolFailure)
    assert prepared.changes == staged_observations
    host.governance.post_tool_hooks.assert_not_called()
    host.turn_driver.stop.assert_called_once_with(execution, "tool invocation was cancelled", stop_cause="owner_cancel")


@pytest.mark.parametrize(
    "result",
    [ToolSuccess("my_tool", TextOutput("ok")), ToolFailure("my_tool", "ordinary cancellation")],
    ids=["success", "failure"],
)
def test_cancelled_tool_without_stop_observation_stops_without_report(result: ToolSuccess | ToolFailure) -> None:
    host, timeline, execution, _call, _definition, _sentinel = _cancelled_invocation(result)

    # Only the intent commit and the stop: an ordinary cancelled result is still not committed.
    assert [entry[0] for entry in timeline] == ["commit", "stop"]
    host.prepare_report.assert_not_called()
    host.governance.post_tool_hooks.assert_not_called()
    host.turn_driver.stop.assert_called_once_with(execution, "tool invocation was cancelled", stop_cause="owner_cancel")
