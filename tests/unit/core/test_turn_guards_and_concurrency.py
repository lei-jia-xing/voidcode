"""Tests for ToolCallLoopGuard, dynamic output cap, pause_turn continuation, mixed READ-prefix concurrency, and refusal replay."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.s5_plugin import PLUGIN_ID, PROBE_TOOL, WRITE_TOOL, write_s5_plugin
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native._anthropic_wire import AnthropicWireCodec
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.capabilities.providers.native.openai_payload import build_payload as build_openai_payload
from voidcode.capabilities.providers.native.openai_responses import build_responses_payload
from voidcode.config import dumps_toml
from voidcode.core.context_projection import ContextProjector, scrub_replayed_assistant_turn
from voidcode.core.coverage import (
    MIN_FITTED_OUTPUT_TOKENS,
    OUTPUT_FIT_HEADWAY_TOKENS,
    fit_output_tokens_to_context_window,
)
from voidcode.core.engine._loop_guard import ToolCallLoopGuard
from voidcode.core.engine.turn_execution import TurnDriver
from voidcode.core.events import EventType
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.storage.store import SessionRecord, SessionStatus, StoredEvent
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.provider import (
    ModelContextLimits,
    ProviderMessage,
    ProviderTokenUsage,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from voidcode.sdk.tools import TextOutput, ToolCall, ToolDefinition, ToolEffect, ToolFailure, ToolSuccess


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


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
    fake_store = SimpleNamespace(window_projection=lambda _sid: None)
    projector = ContextProjector(SimpleNamespace(store=fake_store, dispatch=None, artifact_page=lambda *_: None))  # type: ignore[arg-type]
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
    plugin_src = write_s5_plugin(tmp_path / "src")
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
            driver = core._turn_driver
            snap = core._snapshot
            sess = core.create_session("sess-mixed")
            ex = _Execution(session=sess, cursor=_Cursor(), events=[], run_id="r0")
            parsed_calls = tuple(ToolCall(c["function"]["name"], json.loads(c["function"]["arguments"]), c["id"]) for c in calls)  # type: ignore[index]
            prefix_before_write = driver._concurrent_readonly_prefix(ex, snap, parsed_calls)
            assert [c.tool_call_id for c in prefix_before_write] == ["c0", "c1"]

            # Execute real run through open_core with concurrent prefix timing observation
            timeline: list[tuple[str, float]] = []
            orig_batch = driver._host.invoke_readonly_batch

            def _traced_batch(exec_obj, batch_calls, bindings):
                timeline.append((f"batch:{','.join(c.tool_call_id for c in batch_calls)}", time.monotonic()))
                return orig_batch(exec_obj, batch_calls, bindings)

            orig_invoke = driver._host.invoke

            def _traced_single(exec_obj, call, effective):
                timeline.append((f"single:{call.tool_call_id}", time.monotonic()))
                return orig_invoke(exec_obj, call, effective)

            driver._host.invoke_readonly_batch = _traced_batch  # type: ignore[method-assign]
            driver._host.invoke = _traced_single  # type: ignore[method-assign]
            result = core.run("run mixed", session_id=sess.session_id)
            assert result.status == SessionStatus.COMPLETED
            assert result.output == "mixed done"
            assert [item[0] for item in timeline] == ["batch:c0,c1", "single:c2", "batch:c3,c4"]
            assert (ws / "barrier.txt").read_text(encoding="utf-8") == "barrier"

            completed_ids = [
                ev.payload["call"]["tool_call_id"] for ev in core.store.events(sess.session_id) if ev.event_type == EventType.TOOL_COMPLETED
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

    def _commit(ex, status, checkpoint_kind, *drafts, checkpoint_bindings=(), **_kwargs):
        from dataclasses import replace

        committed = []
        for draft in drafts:
            seq = len(ex.events) + 1
            ev = StoredEvent(ex.session.session_id, seq, ex.run_id, draft.event_type, draft.source, draft.actor, "rev", dict(draft.payload))
            ex.events.append(ev)
            committed.append(ev)
            for attr, ev_type in checkpoint_bindings:
                if draft.event_type == ev_type:
                    setattr(ex.cursor, attr, seq)
        ex.session = replace(ex.session, status=status, last_event_sequence=len(ex.events))
        return tuple(committed)

    snapshot = SimpleNamespace(
        revision_id="rev",
        config=SimpleNamespace(model="endpoint/m", reasoning_effort=None),
        admission=None,
        native_tools={},
        plugin_runtime=SimpleNamespace(
            providers={"endpoint": object()},
            provider_supports_streaming=lambda _p: False,
            provider_model_limits=lambda _p, _m: ModelContextLimits(context_window=10_000, max_output_tokens=4_000),
            propose_turn=lambda req, provider: next(responses),
        ),
    )

    class _DispatchCtx:
        def __enter__(self):
            return snapshot

        def __exit__(self, *_args):
            return False

    host = SimpleNamespace(
        revision_id="rev",
        default_abort=SimpleNamespace(cancelled=False),
        active_abort=lambda _sid: None,
        snapshot=snapshot,
        dispatch=lambda _desc: _DispatchCtx(),
        validate_model_target=lambda m, **_k: (m.partition("/")[0], m.partition("/")[2]),
        session_overlay_records=lambda _sid: (),
        budget_admission=None,
        session_budgets=lambda _sid: (),
        get_session_usage=lambda *a, **k: None,
        merge_child_messages=lambda _ex: None,
        unresolved_parent_awaits=lambda _sid: (),
        lifecycle_events=lambda *a, **k: (),
        settle_unsettled_dispatches=lambda _ex: None,
        visible_tools=lambda *_a, **_k: (ToolDefinition(name="bad_tool", description="bad", effects=frozenset({ToolEffect.WRITE})),),
        project_messages=lambda _ex, **_k: (ProviderMessage("user", "go"),),
        pending_activation_request=lambda _ex: None,
        commit=_commit,
        measured_run_elapsed_fields=lambda _ex: {},
        session_read_only=lambda _sid: False,
    )
    driver = TurnDriver(host)  # type: ignore[arg-type]
    # Note: host.result/stop/fail live on TurnTerminalMixin via driver itself; attach fake result store if needed
    result = driver.drive(exec_obj)
    assert result.status == SessionStatus.COMPLETED
    assert result.output == "final answer"
    model_turns = [ev for ev in exec_obj.events if ev.event_type == EventType.MODEL_TURN]
    assert len(model_turns) == 3

    # Also prove exceeding MAX_PAUSED_TURN_CONTINUATIONS fails visibly
    infinite_pause = iter([ProviderTurnResult(output="still pausing", done_reason="pause_turn") for _ in range(10)])
    snapshot.plugin_runtime.propose_turn = lambda req, provider: next(infinite_pause)  # type: ignore[attr-defined]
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
    snapshot.plugin_runtime.propose_turn = lambda req, provider: next(loop_turns)  # type: ignore[attr-defined]

    def _project_recording(ex, **_k):
        if ex.ephemeral_steering:
            steering_seen.append(list(ex.ephemeral_steering))
            ex.ephemeral_steering.clear()
        return (ProviderMessage("user", "loop"),)

    def _invoke_fail(ex, call, _eff):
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

    host.project_messages = _project_recording  # type: ignore[assignment]
    host.catalog_tool = lambda _ex, _sn, name: SimpleNamespace(
        definition=ToolDefinition(name=name, description="bad", effects=frozenset({ToolEffect.WRITE})),
        digest="d",
        owner="o",
        target_id="t",
    )
    host.denial = lambda *_a, **_k: None
    host.gate_denial = lambda *_a, **_k: None
    host.needs_approval = lambda _d: False
    host.invoke = _invoke_fail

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
