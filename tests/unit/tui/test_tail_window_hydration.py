"""Tests for tail-window stream replay, prefix usage hydration, and TUI session attach/switch."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from tests.fixtures.narrowing import as_mapping, at_path
from tests.fixtures.tui_stubs import StubTerminal, plain_rows
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.projections.model_usage import ModelUsage, compute_output_tps
from voidcode.projections.usage import UsageProjector
from voidcode.sdk._client_common import CoreClientError
from voidcode.sdk._client_frames import (
    EventFrame,
    HeadFrame,
    HeadHydration,
)
from voidcode.sdk._client_run_models import RunSpec
from voidcode.sdk.services.budgets import SessionUsageReport
from voidcode.transport.http import create_core_app
from voidcode.transport.projection import resolve_head_stream_start
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.session_follower import SessionFollower
from voidcode.tui.terminal_app import CoreTuiApp


def _write_scripted_provider_workspace(tmp_path: Path) -> Path:
    """Create a workspace with one deterministic provider plugin returning priced usage and measurable delay."""
    plugin_dir = tmp_path / "scripted_provider"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "__init__.py").write_text(
        """from __future__ import annotations

import time

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult


class ScriptedProvider:
    configuration_mode = "workspace"
    name = "scripted"

    def __init__(self) -> None:
        self._turn = 0

    def propose_turn(self, request):
        _ = request
        self._turn += 1
        time.sleep(0.02)
        return ProviderTurnResult(
            output=f"reply-{self._turn}",
            usage=ProviderTokenUsage(
                input_tokens=100 * self._turn,
                output_tokens=20 * self._turn,
                cache_read_tokens=10 * self._turn,
                uncached_input_tokens=90 * self._turn,
                cost_usd=0.01 * self._turn,
            ),
            done_reason="stop",
        )


def create_plugin(config):
    _ = config
    return Plugin(providers=(ScriptedProvider(),))
""",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    plugins: dict[str, object] = {name: {"enabled": False} for name in bundled_sources()}
    plugins["scripted"] = {"path": str(plugin_dir), "enabled": True}
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "scripted/test-model"},
                "providers": {"scripted": {"base_url": "http://127.0.0.1/unused"}},
                "plugins": plugins,
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _drain_tui_until(app: CoreTuiApp, predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if predicate():
            return
        time.sleep(0.01)
    app._drain_events()
    assert predicate(), "timed out waiting for TUI state condition"


def _stop_tui(app: CoreTuiApp) -> None:
    app._stop_event.set()
    cancel = app._stream_cancel
    if cancel is not None:
        cancel.close()
    app._work.shutdown(join_timeout=5.0)


def test_head_hydration_round_trip_and_strict_validation() -> None:
    report = SessionUsageReport(
        session_id="sess-1",
        input_tokens=300,
        output_tokens=60,
        cache_read_tokens=30,
        uncached_input_tokens=270,
        total_cost_usd=0.03,
        has_unknown_usage=False,
        turn_count=2,
        elapsed_seconds=1.5,
        since_sequence=0,
        until_sequence=10,
        through_sequence=10,
    )
    hydration = HeadHydration(
        through_sequence=10,
        skipped_events=10,
        prefix_usage=report,
        latest_input_tokens=200,
        latest_cache_read_tokens=120,
        latest_output_tps=40.5,
        recent_prompts=("first prompt", "second prompt"),
    )
    payload = hydration.as_payload()
    assert HeadHydration.from_payload(payload) == hydration

    minimal = HeadHydration(through_sequence=0, skipped_events=0)
    assert HeadHydration.from_payload(minimal.as_payload()) == minimal

    bad_payloads: list[object] = [
        "not-a-mapping",
        {**payload, "unexpected": 1},
        {**payload, "through_sequence": -1},
        {**payload, "skipped_events": True},
        {**payload, "latest_input_tokens": -5},
        {**payload, "latest_output_tps": float("nan")},
        {**payload, "recent_prompts": ["ok", 123]},
        {**payload, "prefix_usage": {"session_id": "sess-1"}},
    ]
    for bad in bad_payloads:
        with pytest.raises((CoreClientError, ValueError)):
            if isinstance(bad, Mapping):
                HeadHydration.from_payload(as_mapping(bad, what="head hydration payload"))
            else:
                # Deliberate non-mapping wire value: the runtime guard must refuse it.
                HeadHydration.from_payload(bad)  # ty: ignore[invalid-argument-type]  # deliberate non-mapping for runtime refusal


def test_core_tail_window_recent_prompts_and_latest_metrics(tmp_path: Path) -> None:
    workspace = _write_scripted_provider_workspace(tmp_path)
    prompts = ("prompt-1", "prompt-2", "prompt-3", "prompt-4")

    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session_id = core.create_session().session_id
        for prompt in prompts:
            result = core.run(prompt, session_id=session_id)
            assert result.status == "completed", result.error

        events = core.store.events(session_id)
        last_seq = events[-1].sequence
        assert last_seq == len(events)
        assert last_seq > 12

        # When total events fit inside tail_limit, no prefix is skipped.
        no_skip_cursor, no_skip = core.store.tail_window(session_id, after_sequence=0, tail_limit=last_seq)
        assert (no_skip_cursor, no_skip) == (0, 0)

        # When total events exceed tail_limit, cursor lands before the last 6 events.
        cursor, skipped = core.store.tail_window(session_id, after_sequence=0, tail_limit=6)
        assert cursor == last_seq - 6
        assert skipped == cursor

        assert core.store.recent_user_prompts(session_id, until_sequence=last_seq, limit=2) == ("prompt-3", "prompt-4")
        prefix_prompts = core.store.recent_user_prompts(session_id, until_sequence=cursor, limit=100)
        expected_prefix_prompts = tuple(
            str(ev.payload["content"]) for ev in events if ev.sequence <= cursor and ev.event_type == EventType.USER_MESSAGE
        )
        assert prefix_prompts == expected_prefix_prompts

        usage = UsageProjector(core.store)
        assert usage.latest_model_turn(core.session(session_id), through_sequence=0) == ModelUsage()
        prefix_model_turns = [ev for ev in events if ev.sequence <= cursor and ev.event_type == EventType.MODEL_TURN]
        assert prefix_model_turns
        last_prefix_turn = prefix_model_turns[-1]
        turn_result = last_prefix_turn.payload["result"]
        assert isinstance(turn_result, Mapping)
        turn_usage = turn_result["usage"]
        assert isinstance(turn_usage, Mapping)
        expected_in = int(turn_usage["input_tokens"])
        expected_out = int(turn_usage["output_tokens"])
        elapsed_ms = last_prefix_turn.payload.get("elapsed_ms")
        assert isinstance(elapsed_ms, int), f"expected int elapsed_ms, got {type(elapsed_ms).__name__}"
        ttft_ms = last_prefix_turn.payload.get("ttft_ms")
        assert ttft_ms is None or isinstance(ttft_ms, int), f"expected int|None ttft_ms, got {type(ttft_ms).__name__}"
        expected_tps = compute_output_tps(
            expected_out,
            elapsed_ms=elapsed_ms,
            ttft_ms=ttft_ms,
        )
        _, head = resolve_head_stream_start(
            core, session_id, after_sequence=0, tail_limit=6, through_sequence=core.session_row(session_id).last_event_sequence
        )
        assert head is not None
        assert head.latest_input_tokens == expected_in
        assert head.latest_output_tps == pytest.approx(expected_tps)


def test_tail_window_excludes_provider_progress_events(tmp_path: Path) -> None:
    from voidcode.core.storage.store import CheckpointKind, EventDraft, SessionStatus

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "voidcode.toml").write_text("schema_version = 1\n", encoding="utf-8")
    with open_core(ws, state_dir=tmp_path / "state") as core:
        sid = core.create_session().session_id
        for idx in range(5):
            sess = core.store.session(sid)
            core.store.commit(
                sid,
                expected_sequence=sess.last_event_sequence,
                expected_run_id=None,
                run_id=f"r-{idx}",
                revision_id=core.revision_id,
                events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": f"msg-{idx}"}),),
                status=SessionStatus.IDLE,
                checkpoint_kind=CheckpointKind.TERMINAL,
                checkpoint_payload={},
            )
        sess = core.store.session(sid)
        core.store.commit(
            sid,
            expected_sequence=sess.last_event_sequence,
            expected_run_id=None,
            run_id="r-prog",
            revision_id=core.revision_id,
            events=tuple(EventDraft(EventType.PROVIDER_PROGRESS, "provider", "model", {"text": f"t{i}"}) for i in range(40)),
            status=SessionStatus.IDLE,
            checkpoint_kind=CheckpointKind.TERMINAL,
            checkpoint_payload={},
        )
        assert core.store.tail_window(sid, after_sequence=0, tail_limit=10) == (0, 0)
        cursor, skipped = core.store.tail_window(sid, after_sequence=0, tail_limit=3)
        assert skipped == 2
        assert cursor == 2


def test_local_and_rpc_clients_tail_window_and_resume_consistency(tmp_path: Path) -> None:
    workspace = _write_scripted_provider_workspace(tmp_path)
    state_dir = tmp_path / "state"
    token = "tail-rpc-secret"

    app = create_core_app(workspace=workspace, state_dir=state_dir, bearer_token=token)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started

    try:
        core = app._core
        assert core is not None
        session_id = core.create_session().session_id
        for idx in range(1, 5):
            res = core.run(f"turn {idx}", session_id=session_id)
            assert res.status == "completed", res.error

        all_events = core.store.events(session_id)
        last_seq = all_events[-1].sequence
        tail_limit = 6
        expected_start, expected_hydration = resolve_head_stream_start(
            core,
            session_id,
            after_sequence=0,
            tail_limit=tail_limit,
            through_sequence=last_seq,
        )
        assert expected_hydration is not None
        assert expected_start == expected_hydration.through_sequence == last_seq - tail_limit
        assert expected_hydration.skipped_events == last_seq - tail_limit

        local = CoreLocalClient(core, workspace=workspace)
        rpc = CoreRpcClient(f"http://127.0.0.1:{port}", token=token)
        try:

            async def read_once(client: CoreLocalClient | CoreRpcClient, after: int, limit: int | None) -> HeadFrame:
                async for frame in client.events_stream(session_id, after_sequence=after, follow=False, tail_limit=limit):
                    assert isinstance(frame, HeadFrame)
                    return frame
                raise AssertionError("expected HeadFrame")

            # 1) Initial attach with tail_limit=6 yields identical tail slice + HeadHydration over local & RPC.
            for client in (local, rpc):
                head = asyncio.run(read_once(client, 0, tail_limit))
                assert [ev.sequence for ev in head.events] == list(range(expected_start + 1, last_seq + 1))
                assert head.hydration == expected_hydration

                # Large tail_limit replays full history without hydration envelope.
                full_head = asyncio.run(read_once(client, 0, 200))
                assert len(full_head.events) == len(all_events)
                assert full_head.hydration is None

                # Resuming with after_sequence > 0 never skips events even if tail_limit is tiny.
                # Specifically split right on a PROVIDER_INTENT sequence (before its MODEL_TURN)
                # to ensure prefix_usage and replayed tail events never double-count the turn.
                intent_seq = next(ev.sequence for ev in all_events if ev.event_type == EventType.PROVIDER_INTENT and ev.sequence > 4)
                resume_head = asyncio.run(read_once(client, intent_seq, 2))
                assert [ev.sequence for ev in resume_head.events] == list(range(intent_seq + 1, last_seq + 1))
                assert resume_head.hydration is not None
                assert resume_head.hydration.skipped_events == 0
                assert resume_head.hydration.through_sequence == intent_seq
                assert resume_head.hydration.prefix_usage == UsageProjector(core.store).committed_prefix_report(
                    core.session(session_id), through_sequence=intent_seq
                )
                assert resume_head.hydration.prefix_usage is not None
                assert resume_head.hydration.prefix_usage.has_unknown_usage is False
                tail_in = 0
                for ev in resume_head.events:
                    if ev.type == EventType.MODEL_TURN.value:
                        raw_input_tokens = at_path(ev.payload, "result", "usage", "input_tokens")
                        assert isinstance(raw_input_tokens, int), f"expected int input_tokens, got {type(raw_input_tokens).__name__}"
                        tail_in += raw_input_tokens
                assert (resume_head.hydration.prefix_usage.input_tokens or 0) + tail_in == core.reports.usage(session_id).input_tokens

            # 2) Live RPC follow after skipped head-tail subscription delivers new events without window stall.
            async def rpc_follow_after_tail_skip() -> list[int]:
                seqs: list[int] = []
                async for frame in rpc.events_stream(session_id, after_sequence=0, follow=True, tail_limit=tail_limit):
                    if isinstance(frame, HeadFrame):
                        assert frame.hydration is not None and frame.hydration.skipped_events > 0
                        rpc.run(session_id, RunSpec("turn 5"))
                    elif isinstance(frame, EventFrame):
                        seqs.append(frame.event.sequence)
                        if frame.event.type == EventType.RUN_COMPLETED.value:
                            break
                return seqs

            live_seqs = asyncio.run(rpc_follow_after_tail_skip())
            assert live_seqs and live_seqs[0] == last_seq + 1
        finally:
            rpc.close()
    finally:
        server.should_exit = True
        worker.join(timeout=15.0)
        assert not worker.is_alive()


def test_tui_tail_window_hydrates_usage_prompts_notice_and_session_switch(tmp_path: Path) -> None:
    workspace = _write_scripted_provider_workspace(tmp_path)
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        sess_a = core.create_session().session_id
        for prompt in ("alpha-1", "alpha-2", "alpha-3", "alpha-4"):
            assert core.run(prompt, session_id=sess_a).status == "completed"

        sess_b = core.create_session().session_id
        for prompt in ("beta-1", "beta-2"):
            assert core.run(prompt, session_id=sess_b).status == "completed"

        last_a = core.session(sess_a).last_event_sequence
        last_b = core.session(sess_b).last_event_sequence
        expected_usage_a = core.reports.usage(sess_a)
        expected_usage_b = core.reports.usage(sess_b)
        usage = UsageProjector(core.store)
        latest_a = usage.latest_model_turn(core.session(sess_a), through_sequence=last_a)
        latest_b = usage.latest_model_turn(core.session(sess_b), through_sequence=last_b)

        client = CoreLocalClient(core, workspace=workspace)
        terminal = StubTerminal(width=100, height=24)
        app = CoreTuiApp(client, session_id=sess_a, terminal=terminal)
        app._follower = SessionFollower(
            client=client,
            queue=app.event_queue,
            stop_event=app._stop_event,
            cursors=app.state.session_cursors,
            on_reconnect=app._note_stream_reconnect,
            work=app._work,
            tail_limit=6,
        )
        app._init_session()
        app._start_event_stream()
        try:
            _drain_tui_until(app, lambda: app.state.session_cursors.get(sess_a, 0) >= last_a)

            committed = plain_rows(terminal.committed)
            assert "earlier events omitted from scrollback; use /trace or /export" in committed
            assert app.state.cumulative_input_tokens == expected_usage_a.input_tokens
            assert app.state.cumulative_output_tokens == expected_usage_a.output_tokens
            assert app.state.cumulative_cost_usd == pytest.approx(expected_usage_a.total_cost_usd)
            assert app.state.has_unknown_cost is False
            assert app.state.latest_input_tokens == latest_a.input_tokens
            assert app.state.latest_output_tps == pytest.approx(latest_a.output_tps)
            for earlier_prompt in ("alpha-1", "alpha-2", "alpha-3", "alpha-4"):
                assert earlier_prompt in app.composer.history

            # Switch to session B (total events <= tail_limit or > tail_limit; either way exact totals apply).
            app._switch_session(sess_b)
            _drain_tui_until(
                app,
                lambda: app.state.session_id == sess_b and app.state.session_cursors.get(sess_b, 0) >= last_b,
            )
            assert app.state.cumulative_input_tokens == expected_usage_b.input_tokens
            assert app.state.cumulative_output_tokens == expected_usage_b.output_tokens
            assert app.state.cumulative_cost_usd == pytest.approx(expected_usage_b.total_cost_usd)
            assert app.state.latest_input_tokens == latest_b.input_tokens
            assert app.state.latest_output_tps == pytest.approx(latest_b.output_tps)

            # Switch back to session A where cursor is already at last_a (events=() on HeadFrame):
            # prefix hydration must still restore session A's full cumulative totals instead of 0.
            app._switch_session(sess_a)
            _drain_tui_until(
                app,
                lambda: app.state.session_id == sess_a and app.state.cumulative_input_tokens == expected_usage_a.input_tokens,
            )
            assert app.state.cumulative_output_tokens == expected_usage_a.output_tokens
            assert app.state.cumulative_cost_usd == pytest.approx(expected_usage_a.total_cost_usd)
            assert app.state.has_unknown_cost is False
            assert app.state.latest_input_tokens == latest_a.input_tokens
            assert app.state.latest_output_tps == pytest.approx(latest_a.output_tps)
        finally:
            _stop_tui(app)
