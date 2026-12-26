"""Tests for ToolCallLoopGuard, dynamic output cap, pause_turn continuation, mixed READ-prefix concurrency, and refusal replay."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Literal
from unittest.mock import MagicMock

import pytest

from tests.fixtures.core_factory import ToolSnapshotStub, loopback_server, tool_catalog
from tests.fixtures.narrowing import as_mapping, at_path
from tests.fixtures.seam_plugin import PLUGIN_ID, PROBE_TOOL, WRITE_TOOL, write_seam_plugin
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native._anthropic_wire import AnthropicWireCodec
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.capabilities.providers.native.openai_payload import build_payload as build_openai_payload
from voidcode.capabilities.providers.native.openai_responses import build_responses_payload
from voidcode.config import dumps_toml
from voidcode.core.activation import ExecutionConfig
from voidcode.core.cancellation import Cancellation
from voidcode.core.context_projection import ContextProjector, ProjectionSnapshot, scrub_replayed_assistant_turn
from voidcode.core.coverage import (
    MIN_FITTED_OUTPUT_TOKENS,
    OUTPUT_FIT_HEADWAY_TOKENS,
    fit_output_tokens_to_context_window,
)
from voidcode.core.delegation import DelegationManager
from voidcode.core.engine._turn_contracts import TurnExecutionSnapshot
from voidcode.core.engine.governance import GateOutcome, ToolGovernance
from voidcode.core.engine.session_reports import SessionReports
from voidcode.core.engine.tool_execution import ToolExecutionManager
from voidcode.core.engine.turn_execution import CoreResult, TurnDriver
from voidcode.core.events import EventType
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import (
    CheckpointBinding,
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    RootBudgetGrant,
    SessionOverlayRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StoredEvent,
    WindowProjectionRecord,
)
from voidcode.plugins.loop_guard import LoopGuardTracker
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.hooks import ContextContribution, InvocationFinishedFact, TurnAbort, TurnGuardDecision
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import (
    ModelContextLimits,
    ProviderMessage,
    ProviderTokenUsage,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from voidcode.sdk.services import ArtifactPage, ArtifactReference
from voidcode.sdk.tools import TextOutput, ToolCall, ToolDefinition, ToolEffect, ToolFailure, ToolSuccess


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


def _parsed_call(call: dict[str, object]) -> ToolCall:
    function = as_mapping(call["function"], what="function")
    name = function["name"]
    arguments = function["arguments"]
    call_id = call["id"]
    assert isinstance(name, str), "tool call name must be text"
    assert isinstance(arguments, str), "tool call arguments must be JSON text"
    assert isinstance(call_id, str), "tool call id must be text"
    return ToolCall(name, as_mapping(json.loads(arguments), what="arguments"), call_id)


class _NullWindowStore(SqliteStore):
    """No-DB store stub: projection tests only consult ``window_projection``."""

    def __init__(self) -> None:
        pass  # Deliberately no connection: SqliteStore.__init__ is never called.

    def window_projection(self, session_id: str) -> WindowProjectionRecord | None:
        return None


class _ProjectionHost:
    """ContextProjectionHost stub for the allow_pending path, which never dispatches."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store

    @property
    def store(self) -> SqliteStore:
        return self._store

    def dispatch(self, description: str) -> AbstractContextManager[ProjectionSnapshot]:
        raise AssertionError(f"allow_pending projection must not dispatch ({description!r})")

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage:
        return ArtifactPage(artifact=ArtifactReference(sha256=digest, bytes=0), offset=offset, data=b"", eof=True)


class _TurnRuntime(PluginRuntime):
    """PluginRuntime stub whose ``propose_turn`` serves a queued iterator of turns."""

    def __init__(self, turns: Iterator[ProviderTurnResult]) -> None:
        self.turns = turns
        self.before_turn_decisions: Iterator[tuple[tuple[str, TurnGuardDecision], ...]] | None = None

    @property
    def has_before_turn_hooks(self) -> bool:
        return self.before_turn_decisions is not None

    def run_before_turn(self, **kwargs: object) -> tuple[tuple[str, TurnGuardDecision], ...]:
        del kwargs
        assert self.before_turn_decisions is not None
        return next(self.before_turn_decisions, ())

    @property
    def providers(self) -> tuple[str, ...]:
        return ("endpoint",)

    def provider_supports_streaming(self, provider: str) -> bool:
        return False

    def provider_model_limits(self, provider: str, model_name: str) -> ModelContextLimits | None:
        return ModelContextLimits(context_window=10_000, max_output_tokens=4_000)

    def propose_turn(self, request: ProviderTurnRequest, *, provider: str) -> ProviderTurnResult:
        del request, provider
        return next(self.turns)

    def pre_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return ()


class _SnapshotDispatch:
    """Dispatch context yielding the synthetic snapshot unchanged."""

    def __init__(self, snapshot_: ToolSnapshotStub) -> None:
        self._snapshot = snapshot_

    def __enter__(self) -> ToolSnapshotStub:
        return self._snapshot

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> bool:
        return False


class _TurnHost:
    """TurnExecutionHost stub for driver paths that never touch a real store or activation."""

    def __init__(self, snapshot_: ToolSnapshotStub) -> None:
        self._snapshot_value = snapshot_
        self._default_abort = Cancellation()
        self.project_text = "go"
        self.steering_seen: list[list[str]] | None = None
        self.delegation = MagicMock(spec_set=DelegationManager)
        self.delegation.remind_parent.return_value = False
        self.merge_user_followups = lambda execution: 0
        self.reports = MagicMock(spec_set=SessionReports)
        self.reports.budget_block.return_value = None
        self.governance = MagicMock(spec_set=ToolGovernance)
        self.governance.lifecycle_events.return_value = ()
        self.governance.catalog.return_value = snapshot_.catalog
        self.governance.model_tools.return_value = ()
        self.context_projection = MagicMock(spec_set=ContextProjector)
        self.context_projection.messages.side_effect = self._messages
        self.tool_execution = MagicMock(spec_set=ToolExecutionManager)
        self.tool_execution.invoke_readonly_batch.side_effect = AssertionError("unexpected readonly batch")
        self.tool_execution.report.side_effect = AssertionError("unexpected tool report")
        self.tool_execution.interrupt_batch.side_effect = AssertionError("unexpected batch interruption")

    @property
    def revision_id(self) -> str:
        return self._snapshot_value.revision_id

    @property
    def default_abort(self) -> Cancellation:
        return self._default_abort

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    def active_abort(self, session_id: str) -> Cancellation | None:
        _ = session_id
        return None

    @property
    def snapshot(self) -> ToolSnapshotStub:
        return self._snapshot_value

    @property
    def store(self) -> SqliteStore:
        raise AssertionError("synthetic host has no store; a pending activation must not consult it")

    def dispatch(self, description: str) -> AbstractContextManager[ToolSnapshotStub]:
        _ = description
        return _SnapshotDispatch(self._snapshot_value)

    def validate_model_target(self, model: str, *, snapshot: TurnExecutionSnapshot | None = None) -> tuple[str, str]:
        _ = snapshot
        provider_name, _, model_name = model.partition("/")
        return provider_name, model_name

    def session_overlay_records(self, session_id: str) -> tuple[SessionOverlayRecord, ...]:
        _ = session_id
        return ()

    def session_read_only(self, session_id: str) -> bool:
        _ = session_id
        return False

    @property
    def reload_manager(self) -> None:
        return None

    def cancel_pending_continuations(self, session_id: str, reason: str) -> None:
        _ = session_id, reason
        raise AssertionError("stop must not be called on the synthetic host paths")

    def _messages(
        self,
        execution: _Execution,
        *,
        model: str,
        tool_schema_characters: int,
        allow_pending: bool = False,
        terminal_output_schema: dict[str, object] | None = None,
    ) -> tuple[ProviderMessage, ...]:
        _ = model, tool_schema_characters, allow_pending
        assert terminal_output_schema is None  # These driver cases use ordinary, unstructured turns.
        if self.steering_seen is not None and execution.ephemeral_steering:
            self.steering_seen.append(list(execution.ephemeral_steering))
            execution.ephemeral_steering.clear()
        return (ProviderMessage("user", self.project_text),)

    def settle_unsettled_dispatches(self, execution: _Execution) -> None:
        _ = execution

    def report_provider_progress(
        self,
        session_id: str,
        *,
        run_id: str,
        dispatch_id: str,
        dispatch_sequence: int,
        channel: str,
        text_delta: str | None,
    ) -> None:
        _ = session_id, run_id, dispatch_id, dispatch_sequence, channel, text_delta
        raise AssertionError("streaming is unsupported, so provider progress must not be reported")

    @property
    def commit_pipeline(self):
        return self

    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        completed_continuation_id: str | None = None,
        completed_continuation_status: ContinuationStatus = ContinuationStatus.COMPLETED,
        reserve_root: bool = False,
        root_budget_grant: RootBudgetGrant | None = None,
        start_turn: bool = False,
        checkpoint_bindings: Sequence[CheckpointBinding] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]:
        _ = kind, staged_state, staged_continuations, staged_cancellations
        _ = staged_budgets, observer_receipts, completed_continuation_id, completed_continuation_status, reserve_root
        _ = root_budget_grant, start_turn, pinned_run_id, enforce_pin, ask_answer_guard
        committed: list[StoredEvent] = []
        for draft in events:
            seq = len(execution.events) + 1
            ev = StoredEvent(
                execution.session.session_id, seq, execution.run_id, draft.event_type, draft.source, draft.actor, "rev", dict(draft.payload)
            )
            execution.events.append(ev)
            committed.append(ev)
            for binding in checkpoint_bindings:
                if draft.event_type == binding.event_type:
                    setattr(execution.cursor, binding.field_name, seq)
        execution.session = replace(execution.session, status=status, last_event_sequence=len(execution.events))
        return tuple(committed)

    def measured_run_elapsed_fields(self, execution: _Execution, *, now_ms: int) -> dict[str, int]:
        _ = execution
        return {}


def _fact_for(
    call: ToolCall,
    *,
    seq: int = 1,
    status: Literal["ok", "error", "cancelled"] = "ok",
    error: str | None = None,
    error_kind: str | None = None,
    interrupted: bool = False,
) -> InvocationFinishedFact:
    digest = hashlib.sha256(json.dumps(json_wire_object(call.arguments), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return InvocationFinishedFact(
        session_id="s1",
        run_id="r1",
        revision_id="rev",
        logical_turn="lt",
        event_sequence=seq,
        tool_name=call.tool_name,
        tool_call_id=call.tool_call_id,
        status=status,
        error=error,
        error_kind=error_kind,
        arguments_digest=digest,
        batch_sequence=1,
        interrupted=interrupted,
    )


@pytest.mark.parametrize("message", ["missing", "tool is not in the active capability revision"])
def test_loop_guard_preserves_distinct_inputs_and_ignores_error_prose(message: str) -> None:
    for key in ("offset", "id", "query"):
        guard = LoopGuardTracker()
        for index in range(6):
            call = ToolCall("lookup", {key: f"entry {index}" if key == "query" else index}, f"call-{index}")
            failure = _fact_for(call, seq=index + 1, status="error", error=message)
            assert guard.record_batch((failure,)) is None


def test_loop_guard_uses_diagnostics_across_different_unavailable_tools() -> None:
    guard = LoopGuardTracker()
    for index in range(5):
        name = f"missing_{index}"
        failure = _fact_for(ToolCall(name, {}), seq=index + 1, status="error", error="当前不可用", error_kind="tool_unavailable")
        action = guard.record_batch((failure,))
        if index < 2:
            assert action is None
        else:
            assert action is not None and action.count == index + 1
            assert action.kind == ("abort" if index == 4 else "steer")


def test_loop_guard_counts_identical_batches_and_resets_on_progress_or_interruption() -> None:
    guard = LoopGuardTracker()
    calls = (ToolCall("edit", {"input": {"a": 1, "b": 2}}, "1"), ToolCall("lookup", {}, "2"))
    failures = (
        _fact_for(calls[0], seq=1, status="error", error="retry"),
        _fact_for(calls[1], seq=2, status="error", error="missing"),
    )
    reordered = (
        _fact_for(ToolCall("lookup", {}, "3"), seq=1, status="error", error="missing"),
        _fact_for(ToolCall("edit", {"input": {"b": 2, "a": 1}}, "4"), seq=2, status="error", error="retry"),
    )
    assert guard.record_batch(failures) is None
    assert guard.record_batch(reordered) is None
    steer = guard.record_batch(failures)
    assert steer is not None and steer.kind == "steer" and steer.count == 3 and "edit" in steer.message
    assert guard.record_batch((failures[0], _fact_for(calls[1], seq=2, status="ok"))) is None
    assert guard.record_batch(failures) is None
    assert guard.record_batch((failures[0], _fact_for(calls[1], seq=2, status="error", interrupted=True))) is None
    actions = [guard.record_batch(failures) for _ in range(5)]
    assert [action.kind if action else None for action in actions] == [None, None, "steer", "steer", "abort"]


def test_fit_output_tokens_to_context_window_and_wire_adapters() -> None:
    limits = ModelContextLimits(context_window=200_000, max_output_tokens=64_000)
    # Plenty of room -> unchanged None
    assert fit_output_tokens_to_context_window(limits=limits, prompt_tokens_estimate=100_000) is None
    # Near ceiling -> shrunk to room minus headway
    fitted = fit_output_tokens_to_context_window(limits=limits, prompt_tokens_estimate=180_000)
    assert fitted == 200_000 - 180_000 - OUTPUT_FIT_HEADWAY_TOKENS
    # Overfull -> floored at MIN_FITTED_OUTPUT_TOKENS
    assert fit_output_tokens_to_context_window(limits=limits, prompt_tokens_estimate=199_900) == MIN_FITTED_OUTPUT_TOKENS
    assert fit_output_tokens_to_context_window(limits=None, prompt_tokens_estimate=180_000) is None

    # All OpenAI / Anthropic / Responses wires honor request.max_output_tokens
    req = ProviderTurnRequest(
        messages=(ProviderMessage("user", "hi"),),
        raw_model="anthropic/claude-sonnet-4-6",
        provider_name="anthropic",
        model_name="claude-sonnet-4-6",
        max_output_tokens=12_345,
    )
    anth_payload = AnthropicMessagesProvider()._payload(req, stream=False)
    assert anth_payload["max_tokens"] == 12_345

    openai_req = ProviderTurnRequest(
        messages=(ProviderMessage("user", "hi"),),
        raw_model="moonshot/kimi-k2.5",
        provider_name="moonshot",
        model_name="kimi-k2.5",
        max_output_tokens=12_345,
    )
    chat_payload = build_openai_payload(openai_req, provider_name="moonshot", model_name="kimi-k2.5", extra_request_headers={}, stream=False)
    assert chat_payload["max_tokens"] == 12_345

    resp_payload = build_responses_payload(
        ProviderTurnRequest(
            messages=(ProviderMessage("user", "hi"),),
            raw_model="openai/gpt-5",
            provider_name="openai",
            model_name="gpt-5",
            max_output_tokens=12_345,
        ),
        provider_name="openai",
        model_name="gpt-5",
        extra_request_headers={},
        stream=False,
    )
    assert resp_payload["max_output_tokens"] == 12_345
    assert AnthropicWireCodec.done_reason("pause_turn") == "pause_turn"


def test_refusal_boilerplate_scrubbed_on_replay_projection_without_touching_history() -> None:
    empty_refusal = ProviderTurnResult(output="I'm sorry, but I cannot assist with that request.", done_reason="content_filter")
    clean_out, clean_reason, drop = scrub_replayed_assistant_turn(empty_refusal)
    assert drop is True and clean_out is None and clean_reason is None

    classifier_refusal_with_calls = ProviderTurnResult(
        output="Refusal (policy): blocked text",
        tool_calls=(ToolCall("read", {"path": "a.py"}, "call-1"),),
        done_reason="tool_calls",
    )
    out2, _, drop2 = scrub_replayed_assistant_turn(classifier_refusal_with_calls)
    assert drop2 is False and out2 is None

    legit_tech = ProviderTurnResult(output="I cannot parse line 5 because of a trailing comma.", done_reason="stop")
    out3, _, drop3 = scrub_replayed_assistant_turn(legit_tech)
    assert drop3 is False and out3 == legit_tech.output

    # ContextProjector projection skips bare refusal turn while keeping follow-up user/assistant turns valid
    events = [
        StoredEvent("s1", 1, "r1", EventType.USER_MESSAGE, "client", "user", "rev", {"content": "first"}),
        StoredEvent("s1", 2, "r1", EventType.MODEL_TURN, "provider", "model", "rev", {"result": encode_provider_result(empty_refusal)}),
        StoredEvent("s1", 3, "r1", EventType.USER_MESSAGE, "client", "user", "rev", {"content": "try differently"}),
        StoredEvent(
            "s1", 4, "r1", EventType.MODEL_TURN, "provider", "model", "rev", {"result": encode_provider_result(classifier_refusal_with_calls)}
        ),
        StoredEvent(
            "s1",
            5,
            "r1",
            EventType.TOOL_COMPLETED,
            "core",
            "tool",
            "rev",
            {
                "batch_sequence": 4,
                "call": encode_tool_call(classifier_refusal_with_calls.tool_calls[0]),
                "result": encode_tool_result(ToolSuccess("read", TextOutput("ok"))),
            },
        ),
    ]
    projector = ContextProjector(_ProjectionHost(_NullWindowStore()))
    execution = _Execution(
        session=SessionRecord(
            session_id="s1",
            workspace="/tmp/ws",
            status=SessionStatus.RUNNING,
            active_revision_id="rev",
            run_id="r1",
            turn=1,
            last_event_sequence=5,
        ),
        cursor=_Cursor(),
        events=events,
        run_id="r1",
    )
    projected = projector.messages(execution, allow_pending=True)
    rendered_texts = [m.content for m in projected]
    assert rendered_texts[:3] == ["first", "try differently", None]
    assert rendered_texts[3] is not None and '"text":"ok"' in rendered_texts[3]


def test_mixed_batch_runs_leading_readonly_prefix_concurrently_before_write_barrier(tmp_path: Path) -> None:
    plugin_src = write_seam_plugin(tmp_path / "src")
    probe = PROBE_TOOL
    write = WRITE_TOOL
    calls = [
        _call("c0", probe, action="session_info"),
        _call("c1", probe, action="session_info"),
        _call("c2", write, action="write", path="barrier.txt", text="barrier"),
        _call("c3", probe, action="session_info"),
        _call("c4", probe, action="session_info"),
    ]
    with loopback_server([_turn(*calls), _turn(output="mixed done")]) as server:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo", "read_only": False},
                    "providers": {"endpoint": {"api_key": "secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {PLUGIN_ID: {"path": str(plugin_src)}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=tmp_path / "state") as core:
            # Verify prefix detection directly on TurnDriver against the live runtime
            driver = core.turn_driver
            snap = core.snapshot
            sess = core.create_session("sess-mixed")
            ex = _Execution(session=sess, cursor=_Cursor(), events=[], run_id="r0")
            parsed_calls = tuple(_parsed_call(c) for c in calls)
            prefix_before_write = driver.concurrent_readonly_prefix(ex, snap, parsed_calls)
            assert [c.tool_call_id for c in prefix_before_write] == ["c0", "c1"]

            # Execute real run through open_core with concurrent prefix timing observation
            timeline: list[tuple[str, float]] = []
            orig_batch = core.tool_execution.invoke_readonly_batch

            def _traced_batch(exec_obj: _Execution, batch_calls: tuple[ToolCall, ...], bindings: tuple[EffectiveTool, ...]) -> CoreResult | None:
                timeline.append((f"batch:{','.join(c.tool_call_id or '' for c in batch_calls)}", time.monotonic()))
                return orig_batch(exec_obj, batch_calls, bindings)

            orig_invoke = core.tool_execution.invoke

            def _traced_single(
                exec_obj: _Execution,
                call: ToolCall,
                effective: EffectiveTool,
                *,
                original_call: ToolCall | None = None,
                rewrites: tuple[object, ...] = (),
            ) -> CoreResult | None:
                timeline.append((f"single:{call.tool_call_id}", time.monotonic()))
                return orig_invoke(exec_obj, call, effective, original_call=original_call, rewrites=rewrites)  # ty: ignore[invalid-argument-type]

            core.tool_execution.invoke_readonly_batch = _traced_batch  # ty: ignore[invalid-assignment]
            core.tool_execution.invoke = _traced_single  # ty: ignore[invalid-assignment]
            result = core.run("run mixed", session_id=sess.session_id)
            assert result.status == SessionStatus.COMPLETED
            assert result.output == "mixed done"
            assert [item[0] for item in timeline] == ["batch:c0,c1", "single:c2", "batch:c3,c4"]
            assert (ws / "barrier.txt").read_text(encoding="utf-8") == "barrier"

            completed_ids = [
                at_path(ev.payload, "call", "tool_call_id") for ev in core.store.events(sess.session_id) if ev.event_type == EventType.TOOL_COMPLETED
            ]
            assert completed_ids == ["c0", "c1", "c2", "c3", "c4"]


def test_pause_turn_and_loop_guard_end_to_end_with_turn_driver() -> None:
    # Exercise pause_turn non-terminal continuation (2 pause_turn -> completed)
    # and loop-guard hard abort (5 failing batches) directly via TurnDriver with synthetic host.
    responses = iter(
        [
            ProviderTurnResult(output="thinking chunk 1", done_reason="pause_turn", usage=ProviderTokenUsage(input_tokens=10)),
            ProviderTurnResult(output="thinking chunk 2", done_reason="pause_turn", usage=ProviderTokenUsage(input_tokens=20)),
            ProviderTurnResult(output="final answer", done_reason="completed", usage=ProviderTokenUsage(input_tokens=30)),
        ]
    )

    events: list[StoredEvent] = [StoredEvent("s1", 1, "r1", EventType.USER_MESSAGE, "client", "user", "rev", {"content": "go"})]
    sess = SessionRecord("s1", "/tmp/ws", SessionStatus.RUNNING, "rev", "r1", 1, 1)
    exec_obj = _Execution(session=sess, cursor=_Cursor(logical_turn="lt"), events=events, run_id="r1")

    runtime = _TurnRuntime(responses)
    snapshot = ToolSnapshotStub(
        revision_id="rev",
        config=ExecutionConfig(model="endpoint/m", reasoning_effort=None),
        admission=None,
        plugin_runtime=runtime,
        catalog=tool_catalog(),
    )
    host = _TurnHost(snapshot)
    driver = TurnDriver(host)
    result = driver.drive(exec_obj)
    assert result.status == SessionStatus.COMPLETED
    assert result.output == "final answer"
    model_turns = [ev for ev in exec_obj.events if ev.event_type == EventType.MODEL_TURN]
    assert len(model_turns) == 3

    # Also prove exceeding MAX_PAUSED_TURN_CONTINUATIONS fails visibly
    infinite_pause = iter([ProviderTurnResult(output="still pausing", done_reason="pause_turn") for _ in range(10)])
    runtime.turns = infinite_pause
    exec_overflow = _Execution(
        session=SessionRecord("s2", "/tmp/ws", SessionStatus.RUNNING, "rev", "r2", 1, 1),
        cursor=_Cursor(logical_turn="lt"),
        events=[StoredEvent("s2", 1, "r2", EventType.USER_MESSAGE, "client", "user", "rev", {"content": "go"})],
        run_id="r2",
    )
    overflow_res = driver.drive(exec_overflow)
    assert overflow_res.status == SessionStatus.FAILED
    assert "pause_turn continuation limit" in (overflow_res.error or "")

    # Also verify TurnDriver executes Plugin.before_turn steering & TurnAbort cleanly
    steering_seen: list[list[str]] = []
    loop_call = ToolCall("bad_tool", {"x": 1}, "call-loop")
    loop_turns = iter([ProviderTurnResult(tool_calls=(loop_call,), done_reason="tool_calls") for _ in range(6)])
    runtime.turns = loop_turns
    runtime.before_turn_decisions = iter(
        [
            (),
            (),
            (),
            (("loop_guard", ContextContribution("[Loop guard] 3 consecutive batches")),),
            (("loop_guard", ContextContribution("[Loop guard] 4 consecutive batches")),),
            (("loop_guard", TurnAbort("ToolCallLoopGuard stopped run after 5 consecutive batches.")),),
        ]
    )

    def _invoke_fail(ex: _Execution, call: ToolCall, _eff: EffectiveTool, **kwargs: object) -> CoreResult | None:
        ex.cursor.batch_sequence = None
        ex.cursor.next_call = 0
        seq = len(ex.events) + 1
        ex.events.append(
            StoredEvent(
                ex.session.session_id,
                seq,
                ex.run_id,
                EventType.TOOL_COMPLETED,
                "core",
                "tool",
                "rev",
                {
                    "batch_sequence": seq - 1,
                    "call": encode_tool_call(call),
                    "result": encode_tool_result(ToolFailure(call.tool_name, "boom")),
                },
            )
        )
        return None

    host.steering_seen = steering_seen
    host.project_text = "loop"
    host.tool_execution.invoke.assert_not_called()
    definition = ToolDefinition(name="bad_tool", description="bad", effects=frozenset({ToolEffect.WRITE}))
    host.governance.model_tools.return_value = (definition,)
    host.governance.catalog.return_value = tool_catalog(EffectiveTool(definition=definition, tool=None, owner="o", target_id="t"))
    host.governance.gate_decision.side_effect = lambda execution, snapshot, call, **kwargs: GateOutcome(denial=None, call=call)
    host.governance.denial.return_value = None
    host.governance.needs_approval.return_value = False
    host.governance.has_approval_policy.side_effect = AssertionError("unexpected approval policy check")
    host.governance.tool_policy_decision.return_value = None
    host.tool_execution.invoke.side_effect = _invoke_fail

    exec_loop = _Execution(
        session=SessionRecord("s3", "/tmp/ws", SessionStatus.RUNNING, "rev", "r3", 1, 1),
        cursor=_Cursor(logical_turn="lt"),
        events=[StoredEvent("s3", 1, "r3", EventType.USER_MESSAGE, "client", "user", "rev", {"content": "loop"})],
        run_id="r3",
    )
    loop_res = driver.drive(exec_loop)
    assert loop_res.status == SessionStatus.FAILED
    assert "ToolCallLoopGuard stopped run" in (loop_res.error or "")
    assert len(steering_seen) >= 2 and "[Loop guard]" in steering_seen[0][0]
