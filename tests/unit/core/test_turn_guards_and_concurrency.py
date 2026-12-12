"""Tests for ToolCallLoopGuard, dynamic output cap, pause_turn continuation, mixed READ-prefix concurrency, and refusal replay."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Literal

from jsonschema.protocols import Validator

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.narrowing import as_mapping, at_path
from tests.fixtures.seam_plugin import PLUGIN_ID, PROBE_TOOL, WRITE_TOOL, write_seam_plugin
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native._anthropic_wire import AnthropicWireCodec
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.capabilities.providers.native.openai_payload import build_payload as build_openai_payload
from voidcode.capabilities.providers.native.openai_responses import build_responses_payload
from voidcode.config import dumps_toml
from voidcode.core.activation import Admission, ExecutionConfig
from voidcode.core.cancellation import Cancellation
from voidcode.core.context_projection import ContextProjector, ProjectionSnapshot, scrub_replayed_assistant_turn
from voidcode.core.coverage import (
    MIN_FITTED_OUTPUT_TOKENS,
    OUTPUT_FIT_HEADWAY_TOKENS,
    fit_output_tokens_to_context_window,
)
from voidcode.core.engine._capability import _Snapshot
from voidcode.core.engine._loop_guard import ToolCallLoopGuard
from voidcode.core.engine._turn_contracts import TurnExecutionSnapshot
from voidcode.core.engine.commit_pipeline import CheckpointBinding, RootBudgetGrant
from voidcode.core.engine.governance import GateOutcome
from voidcode.core.engine.turn_execution import CoreResult, TurnDriver
from voidcode.core.events import EventType
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SessionOverlayRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
    WindowProjectionRecord,
)
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.hooks import ToolPolicyDecision, ToolPolicyPhase
from voidcode.sdk.observed_effects import Change
from voidcode.sdk.provider import (
    ModelContextLimits,
    ProviderMessage,
    ProviderTokenUsage,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from voidcode.sdk.services import ArtifactPage, ArtifactReference, BudgetExhaustion, PluginBudget, SessionUsageReport
from voidcode.sdk.tools import TextOutput, ToolCall, ToolDefinition, ToolEffect, ToolFailure, ToolResult, ToolSuccess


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

    @property
    def providers(self) -> tuple[str, ...]:
        return ("endpoint",)

    @property
    def tool_definitions(self) -> Mapping[str, ToolDefinition]:
        return {}

    @property
    def tool_validators(self) -> Mapping[str, Validator]:
        return {}

    def owner(self, tool_name: str) -> str:
        raise KeyError(f"Tool {tool_name} not found in catalog")

    def provider_supports_streaming(self, provider: str) -> bool:
        return False

    def provider_model_limits(self, provider: str, model_name: str) -> ModelContextLimits | None:
        return ModelContextLimits(context_window=10_000, max_output_tokens=4_000)

    def propose_turn(self, request: ProviderTurnRequest, *, provider: str) -> ProviderTurnResult:
        return next(self.turns)

    def pre_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return ()


class _SnapshotDispatch:
    """Dispatch context yielding the synthetic snapshot unchanged."""

    def __init__(self, snapshot_: _Snapshot) -> None:
        self._snapshot = snapshot_

    def __enter__(self) -> _Snapshot:
        return self._snapshot

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> bool:
        return False


class _TurnHost:
    """TurnExecutionHost stub for driver paths that never touch a real store or activation."""

    def __init__(self, snapshot_: _Snapshot) -> None:
        self._snapshot_value = snapshot_
        self._default_abort = Cancellation()
        self.project_text = "go"
        self.steering_seen: list[list[str]] | None = None
        self.catalog_enabled = False
        self.invoke_impl: Callable[[_Execution, ToolCall, EffectiveTool], CoreResult | None] | None = None

    @property
    def revision_id(self) -> str:
        return self._snapshot_value.revision_id

    @property
    def default_abort(self) -> Cancellation:
        return self._default_abort

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    def stage_queued_activation_requests(self, execution: object) -> None:
        _ = execution

    def active_abort(self, session_id: str) -> Cancellation | None:
        _ = session_id
        return None

    @property
    def snapshot(self) -> _Snapshot:
        return self._snapshot_value

    @property
    def store(self) -> SqliteStore:
        raise AssertionError("synthetic host has no store; a pending activation must not consult it")

    def dispatch(self, description: str) -> AbstractContextManager[_Snapshot]:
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

    def catalog_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None:
        _ = execution, snapshot
        if not self.catalog_enabled:
            raise AssertionError("catalog_tool must not be called before the loop-guard phase")
        return EffectiveTool(
            definition=ToolDefinition(name=name, description="bad", effects=frozenset({ToolEffect.WRITE})),
            tool=None,
            owner="o",
            target_id="t",
            digest="d",
        )

    def effective_tool(self, execution: _Execution, snapshot: TurnExecutionSnapshot, name: str) -> EffectiveTool | None:
        _ = execution, snapshot, name
        raise AssertionError("effective_tool must not be called by the synthetic host")

    def visible_tools(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        *,
        refresh: bool = False,
    ) -> tuple[ToolDefinition, ...]:
        _ = execution, snapshot, refresh
        return (ToolDefinition(name="bad_tool", description="bad", effects=frozenset({ToolEffect.WRITE})),)

    def denial(self, call: ToolCall, definition: ToolDefinition, *, read_only: bool) -> str | None:
        _ = call, definition, read_only
        return None

    def gate_denial(self, execution: _Execution, snapshot: TurnExecutionSnapshot, call: ToolCall, *, readonly: bool) -> str | None:
        _ = execution, snapshot, call, readonly
        return None

    def gate_decision(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        allow_rewrite: bool,
    ) -> GateOutcome:
        _ = execution, snapshot, readonly, allow_rewrite
        return GateOutcome(denial=None, call=call)

    def needs_approval(self, definition: ToolDefinition) -> bool:
        _ = definition
        return False

    def tool_policy_decision(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        definition: ToolDefinition,
        effective: EffectiveTool,
        *,
        restrictive: bool,
        phase: ToolPolicyPhase,
    ) -> tuple[str, ToolPolicyDecision] | None:
        _ = execution, snapshot, call, definition, effective, restrictive, phase
        return None

    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool:
        _ = session_id, tool_name, arguments, definition_digest, target_id
        raise AssertionError("needs_approval is False, so an approval policy must not be consulted")

    def prepare_activation_target(self) -> tuple[str, Admission]:
        raise AssertionError("activation must not be prepared by the synthetic host")

    def pending_activation_request(self, execution: _Execution) -> Mapping[str, object] | None:
        _ = execution
        return None

    def activate(self, *, session_id: str, source: str, request_id: str, target_revision_id: str) -> Mapping[str, object]:
        _ = session_id, source, request_id, target_revision_id
        raise AssertionError("pending_activation_request is None, so activate must not be called")

    def session_budgets(self, session_id: str) -> Sequence[PluginBudget]:
        _ = session_id
        return ()

    def get_session_usage(
        self,
        session_id: str,
        *,
        since_sequence: int | None = None,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        _ = session_id, since_sequence, session
        raise AssertionError("no budgets are registered, so usage must not be consulted")

    def cancel_pending_continuations(self, session_id: str, reason: str) -> None:
        _ = session_id, reason
        raise AssertionError("stop must not be called on the synthetic host paths")

    def merge_child_messages(self, execution: _Execution) -> None:
        _ = execution

    def unresolved_parent_awaits(self, parent_session_id: str) -> tuple[tuple[str, str, str], ...]:
        _ = parent_session_id
        return ()

    def lifecycle_events(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        kind: Literal["session_start", "session_end"],
        *,
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
    ) -> tuple[EventDraft, ...]:
        _ = execution, snapshot, kind, status, error
        return ()

    def project_messages(
        self,
        execution: _Execution,
        *,
        model: str,
        tool_schema_characters: int,
        allow_pending: bool = False,
    ) -> tuple[ProviderMessage, ...]:
        _ = model, tool_schema_characters, allow_pending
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

    def invoke(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        *,
        original_call: ToolCall | None = None,
        rewrites: tuple[object, ...] = (),
    ) -> CoreResult | None:
        _ = original_call, rewrites
        if self.invoke_impl is None:
            raise AssertionError("invoke must not be called before the loop-guard phase")
        return self.invoke_impl(execution, call, effective)

    def invoke_readonly_batch(
        self,
        execution: _Execution,
        calls: tuple[ToolCall, ...],
        bindings: tuple[EffectiveTool, ...],
    ) -> CoreResult | None:
        _ = execution, calls, bindings
        raise AssertionError("the loop-guard tool writes, so readonly batches must not run")

    def report(
        self,
        execution: _Execution,
        call: ToolCall,
        result: ToolResult,
        *,
        interrupted: bool = False,
        staged_state: tuple[StagedStateUpdate, ...] = (),
        staged_events: tuple[EventDraft, ...] = (),
        staged_conts: tuple[StagedContinuationDraft, ...] = (),
        staged_cancels: tuple[StagedCancellation, ...] = (),
        staged_budget: PluginBudget | None | Literal["clear"] = None,
        staged_receipts: tuple[ObserverReceiptRecord, ...] = (),
        staged_wakeups: tuple[StagedWakeup, ...] = (),
        staged_wakeup_cancels: tuple[StagedWakeupCancel, ...] = (),
        budget_exhaustion: BudgetExhaustion | None = None,
        staged_observations: tuple[Change, ...] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        prefix_events: tuple[EventDraft, ...] = (),
        ask_answer_guard: str | None = None,
    ) -> None:
        _ = (
            execution,
            call,
            result,
            interrupted,
            staged_state,
            staged_events,
            staged_conts,
            staged_cancels,
            staged_budget,
            staged_receipts,
            staged_wakeups,
            staged_wakeup_cancels,
            budget_exhaustion,
            staged_observations,
            pinned_run_id,
            enforce_pin,
            prefix_events,
            ask_answer_guard,
        )
        raise AssertionError("report must not be called on the synthetic host paths")

    def interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None:
        _ = execution, budget_exhaustion, pinned_run_id, enforce_pin
        raise AssertionError("interrupt_batch must not be called on the synthetic host paths")

    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        completed_continuation_id: str | None = None,
        completed_continuation_status: ContinuationStatus = ContinuationStatus.COMPLETED,
        reserve_root: bool = False,
        root_budget_grant: RootBudgetGrant | tuple[str, int, str] | None = None,
        start_turn: bool = False,
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]:
        _ = kind, staged_state, staged_continuations, staged_cancellations, staged_wakeups, staged_wakeup_cancels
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
                attr, ev_type = (binding.field_name, binding.event_type) if isinstance(binding, CheckpointBinding) else binding
                if draft.event_type == ev_type:
                    setattr(execution.cursor, attr, seq)
        execution.session = replace(execution.session, status=status, last_event_sequence=len(execution.events))
        return tuple(committed)

    def measured_run_elapsed_fields(self, execution: _Execution, *, now_ms: int) -> dict[str, int]:
        _ = execution
        return {}


def test_tool_call_loop_guard_detects_repeated_failures_preserves_pagination_and_resets_on_success() -> None:
    guard = ToolCallLoopGuard(threshold=3, hard_stop=5)

    # Distinct offsets must NOT trip normalized matching
    for offset in (0, 100, 200, 300):
        c = ToolCall("read", {"path": "src/a.py", "offset": offset}, f"id-{offset}")
        assert guard.record_batch((c,), (ToolFailure("read", "missing offset"),)) is None

    # Repeated normalized failing invocation (attempt number tweaked) trips steering at 3, hard stop at 5
    for attempt in (1, 2):
        c = ToolCall("edit", {"path": "src/a.py", "note": f"try {attempt}"}, f"e-{attempt}")
        assert guard.record_batch((c,), (ToolFailure("edit", "stale_edit"),)) is None

    c3 = ToolCall("edit", {"path": "src/a.py", "note": "try 3"}, "e-3")
    steer = guard.record_batch((c3,), (ToolFailure("edit", "stale_edit"),))
    assert steer is not None and steer.kind == "steer" and steer.count == 3 and "edit" in steer.message

    # Productive success resets streak cleanly
    assert guard.record_batch((c3,), (ToolSuccess("edit", TextOutput("ok")),)) is None

    # Repeat 5 identical failing calls -> hard abort
    actions = [guard.record_batch((c3,), (ToolFailure("edit", "stale_edit"),)) for _ in range(5)]
    assert actions[0] is None and actions[1] is None
    assert actions[2] is not None and actions[2].kind == "steer"
    assert actions[3] is not None and actions[3].kind == "steer"
    assert actions[4] is not None and actions[4].kind == "abort"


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
            orig_batch = core.invoke_readonly_batch

            def _traced_batch(exec_obj: _Execution, batch_calls: tuple[ToolCall, ...], bindings: tuple[EffectiveTool, ...]) -> CoreResult | None:
                timeline.append((f"batch:{','.join(c.tool_call_id or '' for c in batch_calls)}", time.monotonic()))
                return orig_batch(exec_obj, batch_calls, bindings)

            orig_invoke = core.invoke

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

            core.invoke_readonly_batch = _traced_batch  # ty: ignore[invalid-assignment]
            core.invoke = _traced_single  # ty: ignore[invalid-assignment]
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
    snapshot = _Snapshot(
        revision_id="rev",
        config=ExecutionConfig(model="endpoint/m", reasoning_effort=None),
        admission=None,
        plugin_runtime=runtime,
        native_tools={},
        native_validators={},
        native_commands={},
        tools=(),
        commands=(),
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

    # Also verify TurnDriver injects LoopGuard steering at turn 3 and aborts at turn 5
    steering_seen: list[list[str]] = []
    loop_call = ToolCall("bad_tool", {"x": 1}, "call-loop")
    loop_turns = iter([ProviderTurnResult(tool_calls=(loop_call,), done_reason="tool_calls") for _ in range(6)])
    runtime.turns = loop_turns

    def _invoke_fail(ex: _Execution, call: ToolCall, _eff: EffectiveTool) -> CoreResult | None:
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
    host.catalog_enabled = True
    host.invoke_impl = _invoke_fail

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
