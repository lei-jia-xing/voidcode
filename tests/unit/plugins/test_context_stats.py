"""Unit and end-to-end tests for /context telemetry, RequestWindow buckets, PrePruneSummary persistence, and TUI rendering."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path

import pytest

from tests.fixtures.core_factory import discard_core, loopback_server, register_core
from tests.fixtures.fake_services import FakeServices
from tests.fixtures.narrowing import as_mapping
from tests.fixtures.tui_stubs import StubClient, StubTerminal
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.capabilities.context_queries import (
    CONTEXT_STATS,
    CONTEXT_STATS_QUERY,
    ContextSegmentBreakdown,
    ContextStatsReport,
)
from voidcode.config import dumps_toml
from voidcode.core.storage.store import StoredEvent
from voidcode.core.transcript import context_records
from voidcode.plugins.compaction import SCHEMA_VERSION, compaction_plugin, create_plugin
from voidcode.plugins.compaction.compaction_plugin import (
    CompactionConfig,
    CompactionState,
    apply_projection,
    prepare_compaction_deactivation,
)
from voidcode.plugins.compaction.context_commands import create_context_command, create_context_query
from voidcode.plugins.compaction.context_render import render_context_markdown, render_context_ui
from voidcode.plugins.compaction.context_stats import ContextStatsCache, collect_context_stats
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandDescriptor,
    CommandInputSnapshot,
    CommandInvocation,
    SlashEntry,
)
from voidcode.sdk.hooks import PluginFact, RequestWindow, UsageFact, WindowBucket, WindowToolStats
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import own_json_object
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult
from voidcode.sdk.services import EventView, QueryContractError, QueryUnavailable
from voidcode.sdk.tools import TextOutput, ToolCall, ToolEffect, ToolSuccess
from voidcode.sdk.views import MAX_VIEW_DATA_BYTES, UiViewData
from voidcode.tui.catalog import cache as cache_catalog
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.ui_layout import InteractiveUiOverlay, render_ui_view

SESSION_ID = "sess-ctx"
RUN_ID = "run-ctx"
REVISION_ID = "rev-ctx"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(rows: list[str] | str) -> str:
    joined = rows if isinstance(rows, str) else "\n".join(rows)
    return _ANSI_RE.sub("", joined)


def _ctx() -> ToolContext:
    return ToolContext(Path("/workspace"), SESSION_ID, RUN_ID, "inv-ctx", REVISION_ID, "user")


def _event(sequence: int, event_type: str, payload: Mapping[str, object]) -> EventView:
    return EventView(
        sequence=sequence,
        event_type=event_type,
        run_id=RUN_ID,
        revision_id=REVISION_ID,
        source="core",
        actor="core",
        payload=payload,
    )


_EMPTY_BUCKET = WindowBucket()


def _intent(
    sequence: int,
    *,
    system_static: WindowBucket = _EMPTY_BUCKET,
    system_dynamic: WindowBucket = _EMPTY_BUCKET,
    user: WindowBucket = _EMPTY_BUCKET,
    assistant: WindowBucket = _EMPTY_BUCKET,
    tool_results: WindowBucket = _EMPTY_BUCKET,
    reasoning_characters: int = 0,
    image_count: int | None = 0,
    image_bytes: int | None = 0,
    tools: tuple[WindowToolStats, ...] = (),
    tool_schema_characters: int = 800,
    tool_count: int = 4,
) -> EventView:
    msg_chars = system_static.characters + system_dynamic.characters + user.characters + assistant.characters + tool_results.characters
    window = RequestWindow(
        message_characters=msg_chars,
        tool_schema_characters=tool_schema_characters,
        tool_count=tool_count,
        system_static=system_static,
        system_dynamic=system_dynamic,
        user=user,
        assistant=assistant,
        tool_results=tool_results,
        reasoning_characters=reasoning_characters,
        image_count=image_count,
        image_bytes=image_bytes,
        tools=tools,
    )
    return _event(
        sequence,
        "core.provider_intent",
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "request_window": window.as_payload()},
    )


def _turn(
    sequence: int,
    *,
    dispatch_sequence: int,
    output: str | None = None,
    reasoning: str | None = None,
    calls: tuple[ToolCall, ...] = (),
    input_tokens: int | None = 12_000,
    output_tokens: int | None = 400,
    cache_read_tokens: int | None = 9_000,
    cache_write_tokens: int | None = 1_200,
    uncached_input_tokens: int | None = 1_800,
) -> EventView:
    usage = (
        None
        if input_tokens is None
        else ProviderTokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            uncached_input_tokens=uncached_input_tokens,
        )
    )
    return _event(
        sequence,
        "core.model_turn",
        {
            "dispatch_sequence": dispatch_sequence,
            "result": encode_provider_result(
                ProviderTurnResult(output=output, reasoning=reasoning, tool_calls=calls, usage=usage),
            ),
        },
    )


def _tool_done(sequence: int, *, batch_sequence: int, call: ToolCall, text: str) -> EventView:
    result = ToolSuccess(call.tool_name, TextOutput(text))
    return _event(
        sequence,
        "core.tool_completed",
        {"batch_sequence": batch_sequence, "call": encode_tool_call(call), "result": encode_tool_result(result)},
    )


def test_request_window_buckets_and_tool_stats_roundtrip_and_validation() -> None:
    window = RequestWindow(
        message_characters=200,
        tool_schema_characters=50,
        tool_count=2,
        system_static=WindowBucket(count=1, characters=120),
        system_dynamic=WindowBucket(count=1, characters=80),
        image_count=0,
        image_bytes=0,
        tools=(WindowToolStats(tool_name="read", calls=2, characters=40, image_count=0, image_bytes=0),),
    )
    assert RequestWindow.from_payload(window.as_payload()) == window
    with pytest.raises(ValueError, match="non-negative integer"):
        WindowBucket(count=-1, characters=0)
    with pytest.raises(ValueError, match="tool_name"):
        WindowToolStats(tool_name="", calls=1, characters=1)


def test_context_stats_query_contract_and_strict_validation() -> None:
    class _UnavailableQueryServices(FakeServices):
        def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
            raise QueryUnavailable(f"no provider for {name}")

    with pytest.raises(QueryUnavailable):
        CONTEXT_STATS.ask(_UnavailableQueryServices(owner="other"))

    plugin = create_plugin(None)
    query = next(q for q in plugin.queries if q.name == CONTEXT_STATS_QUERY)
    assert query.handler({}, PluginQueryCaller(SESSION_ID, Path("/workspace"))) is None

    events = (
        _event(1, "core.user_message", {"content": "Check context"}),
        _intent(
            2,
            system_static=WindowBucket(count=1, characters=1000),
            user=WindowBucket(count=1, characters=200),
        ),
        _turn(3, dispatch_sequence=2, output="Checked.", input_tokens=3_000, cache_read_tokens=2_000),
    )
    services = FakeServices(events, owner="compaction", session_id=SESSION_ID)
    assert CONTEXT_STATS.ask(services) is None

    cache = ContextStatsCache()
    cmd = create_context_command(CompactionConfig(), cache=cache)
    res = cmd.invoke(CommandInvocation(_ctx(), "context", {}), services)
    assert res.status == "ok" and res.data is not None

    report = ContextStatsReport.from_query(res.data)
    assert report is not None
    assert own_json_object(report.as_payload()) == res.data

    services.queries_dict[CONTEXT_STATS_QUERY] = create_context_query(cache).handler({}, PluginQueryCaller(SESSION_ID, Path("/workspace")))
    asked = CONTEXT_STATS.ask(services)
    assert asked == report

    bad = dict(res.data)
    bad["unknown"] = 1
    assert ContextStatsReport.from_query(bad) is None
    with pytest.raises(ValueError, match="category"):
        ContextSegmentBreakdown.from_payload(
            {
                "category": "bogus",
                "label": "X",
                "count": 1,
                "characters": 1,
                "reasoning_characters": 0,
                "image_bytes": 0,
                "share_percent": 10.0,
                "estimated_tokens": 1,
            }
        )

    services.queries_dict[CONTEXT_STATS_QUERY] = {"bad": True}
    with pytest.raises(QueryContractError):
        CONTEXT_STATS.ask(services)


def test_collect_context_stats_empty_session_is_honest() -> None:
    services = FakeServices((), owner="compaction", session_id=SESSION_ID)
    report = collect_context_stats(services, CompactionConfig())
    assert report.telemetry.provider_name is None
    assert report.telemetry.dispatch_sequence is None
    assert report.telemetry.measured_input_tokens is None
    assert report.segments == ()
    assert report.top_tools == ()
    assert report.compaction.cumulative.compaction_count == 0
    ui_data = render_context_ui(report)
    rendered = _plain(render_ui_view(ui_data, 88))
    assert "No provider dispatch yet" in rendered
    assert "Compaction & Pre-Pruning" in rendered


def test_collect_context_stats_uses_catalog_window_before_first_dispatch() -> None:
    from voidcode.sdk.services import ConfigSummary

    class _ConfiguredServices(FakeServices):
        def __init__(self, model: str | None) -> None:
            super().__init__((), owner="compaction", session_id=SESSION_ID)
            self._model = model

        def config_summary(self) -> ConfigSummary:
            return ConfigSummary(
                model=self._model,
                reasoning_effort=None,
                approval_mode="ask",
                read_only=False,
                max_root_children=0,
                plugins=(),
            )

    known_report = collect_context_stats(_ConfiguredServices("openrouter/openai/gpt-6-luna"), CompactionConfig())
    assert known_report.telemetry.dispatch_sequence is None
    assert known_report.telemetry.provider_name == "openrouter"
    assert known_report.telemetry.model_name == "openai/gpt-6-luna"
    assert known_report.telemetry.context_window == 1_050_000
    assert known_report.telemetry.input_limit_tokens == 922_000
    assert known_report.gate.trigger_tokens == 892_500
    assert known_report.gate.reserve_tokens == 157_500
    known_rendered = _plain(render_ui_view(render_context_ui(known_report), 92))
    assert "openrouter/openai/gpt-6-luna" in known_rendered
    assert "1,050,000 window" in known_rendered
    assert "922,000 effective input limit" in known_rendered
    assert "none yet" in known_rendered
    assert "Auto unsized" not in known_rendered

    unknown_report = collect_context_stats(_ConfiguredServices("custom/unknown-model"), CompactionConfig())
    assert unknown_report.telemetry.context_window is None
    assert unknown_report.telemetry.input_limit_tokens is None
    assert unknown_report.gate.trigger_tokens == 0
    unknown_rendered = _plain(render_ui_view(render_context_ui(unknown_report), 92))
    assert "custom/unknown-model" in unknown_rendered
    assert "unknown" in unknown_rendered
    assert "Auto unsized" in unknown_rendered


def test_collect_context_stats_full_breakdown_tools_rollup_trailing_and_live_reclaimable() -> None:
    tool_stats = tuple(WindowToolStats(tool_name=f"tool_{i}", calls=1, characters=(9 - i) * 500, image_count=0, image_bytes=0) for i in range(9))

    read_call_old = ToolCall("read", {"path": "dup.py"}, "r1")
    read_call_new = ToolCall("read", {"path": "dup.py"}, "r2")
    events = (
        _event(1, "core.user_message", {"content": "Inspect all tools and dup.py"}),
        _turn(2, dispatch_sequence=2, calls=(read_call_old,), input_tokens=5_000),
        _tool_done(3, batch_sequence=2, call=read_call_old, text="line\n" * 300),
        _turn(4, dispatch_sequence=2, calls=(read_call_new,), input_tokens=8_000),
        _tool_done(5, batch_sequence=4, call=read_call_new, text="fresh content"),
        _intent(
            6,
            system_static=WindowBucket(count=1, characters=4_000),
            system_dynamic=WindowBucket(count=1, characters=500),
            user=WindowBucket(count=1, characters=600),
            assistant=WindowBucket(count=1, characters=1_000),
            reasoning_characters=500,
            tool_results=WindowBucket(count=9, characters=sum((9 - i) * 500 for i in range(9))),
            tools=tool_stats,
            tool_schema_characters=2_000,
            tool_count=10,
        ),
        _turn(
            7,
            dispatch_sequence=6,
            output="All inspected.",
            reasoning="thinking",
            input_tokens=20_000,
            cache_read_tokens=15_000,
            cache_write_tokens=1_000,
            uncached_input_tokens=4_000,
        ),
        _event(8, "core.user_message", {"content": "One more trailing message not dispatched yet " * 4}),
    )
    facts: list[PluginFact] = [
        UsageFact(
            session_id=SESSION_ID,
            run_id=RUN_ID,
            revision_id=REVISION_ID,
            logical_turn="t1",
            event_sequence=7,
            dispatch_sequence=6,
            provider_name="anthropic",
            model_name="claude-sonnet-4-5",
            usage=ProviderTokenUsage(
                input_tokens=20_000,
                output_tokens=400,
                cache_read_tokens=15_000,
                cache_write_tokens=1_000,
                uncached_input_tokens=4_000,
            ),
            input_limit_tokens=136_000,
            context_window=200_000,
            stored_estimate_tokens=19_500,
        )
    ]
    services = FakeServices(events, facts=facts, owner="compaction", session_id=SESSION_ID)
    report = collect_context_stats(services, CompactionConfig(keep_recent_tokens=10_000))

    tel = report.telemetry
    assert tel.provider_name == "anthropic" and tel.model_name == "claude-sonnet-4-5"
    assert tel.context_window == 200_000 and tel.input_limit_tokens == 136_000
    assert tel.measured_input_tokens == 20_000
    assert tel.cache_read_tokens == 15_000 and tel.cache_hit_percent == 75.0
    # Event 7 (turn output) + Event 8 (new user message) are both un-dispatched prompt items after dispatch #6.
    assert tel.trailing_events == 2 and tel.trailing_stored_estimate_tokens > 0
    assert report.gate.trigger_tokens == 170_000  # 200_000 - 15% reserve (30_000)
    assert report.gate.headroom_to_trigger_tokens == 150_000

    cats = {seg.category: seg for seg in report.segments}
    assert cats["tools_schema"].characters == 2_000 and cats["tools_schema"].count == 10
    assert cats["system_static"].characters == 4_000
    assert cats["system_dynamic"].characters == 500
    assert cats["user"].characters == 600
    assert cats["assistant"].characters == 1_000 and cats["assistant"].reasoning_characters == 500
    assert cats["tool_results"].characters == sum((9 - i) * 500 for i in range(9))
    assert all(seg.estimated_tokens is not None for seg in report.segments)

    # 9 tools -> top 7 + "other tools" rollup = 8 entries
    assert len(report.top_tools) == 8
    assert report.top_tools[0].tool_name == "tool_0" and report.top_tools[0].characters == 4_500
    assert report.top_tools[-1].tool_name == "other tools" and report.top_tools[-1].calls == 2

    # Superseded duplicate read outside the cache-warm suffix is surfaced honestly as reclaimable.
    assert report.compaction.live_reclaimable.superseded_reads_pruned == 1
    assert report.compaction.live_reclaimable.pruned_tokens_saved > 0

    ui_data = render_context_ui(report)
    assert len(json.dumps(asdict(ui_data.root)).encode("utf-8")) < MAX_VIEW_DATA_BYTES
    wide = _plain(render_ui_view(ui_data, 108))
    narrow = _plain(render_ui_view(ui_data, 56))
    assert "anthropic/claude-sonnet-4-5" in wide
    assert "Active Window Breakdown" in wide
    assert "Top Tool Outputs" in wide
    assert "75.0%" in wide
    assert "other tools" in wide
    assert len(narrow) > 0
    assert "Window Segments" in render_context_markdown(report)


def test_interrupted_dispatch_keeps_usage_unknown_and_images_suppress_segment_tokens() -> None:
    events = (
        _intent(1, user=WindowBucket(count=1, characters=100)),
        _turn(2, dispatch_sequence=1, output="ok", input_tokens=1_000),
        _intent(3, user=WindowBucket(count=1, characters=200), image_count=1, image_bytes=4096),
        _event(4, "core.provider_interrupted", {"dispatch_sequence": 3}),
    )
    services = FakeServices(events, owner="compaction", session_id=SESSION_ID)
    report = collect_context_stats(services, CompactionConfig())
    assert report.telemetry.dispatch_sequence == 3
    assert report.telemetry.dispatch_interrupted is True
    assert report.telemetry.measured_input_tokens is None
    assert report.telemetry.tokens_per_character is None
    cats = {seg.category: seg for seg in report.segments}
    assert "images" in cats and cats["images"].count == 1 and cats["images"].image_bytes == 4096
    assert cats["user"].estimated_tokens is None


def test_compaction_persists_pre_prune_stats_and_survives_deactivation_reset() -> None:
    old_read = ToolCall("read", {"path": "foo.py"}, "call-old")
    new_read = ToolCall("read", {"path": "foo.py"}, "call-new")
    huge_output = "\n".join(f"log line {i} " + ("x" * 100) for i in range(50))
    events = (
        _event(1, "core.user_message", {"content": "Analyze foo.py twice"}),
        _intent(2, user=WindowBucket(count=1, characters=50)),
        _turn(3, dispatch_sequence=2, calls=(old_read,), input_tokens=5_000),
        _tool_done(4, batch_sequence=3, call=old_read, text=huge_output),
        _turn(5, dispatch_sequence=2, calls=(new_read,), input_tokens=6_000),
        _tool_done(6, batch_sequence=5, call=new_read, text="short final read"),
        _turn(7, dispatch_sequence=2, output="Done", input_tokens=6_500),
    )
    services = FakeServices(events, owner="compaction", session_id=SESSION_ID, model_answer="compact summary")
    records = context_records(
        tuple(StoredEvent(SESSION_ID, e.sequence, RUN_ID, e.event_type, "core", "core", REVISION_ID, e.payload or {}) for e in events)
    )
    outcome = apply_projection(
        services,
        state=CompactionState(),
        version=0,
        config=CompactionConfig(keep_recent_tokens=0),
        reason="manual",
        events=records,
        reached_end=True,
        measured_input_tokens=6_500,
    )
    assert outcome.status == "projected"
    assert outcome.pre_prune is not None
    assert outcome.pre_prune.superseded_reads_pruned == 1
    assert outcome.pre_prune.pruned_tokens_saved > 0
    assert outcome.pre_prune.estimated_tokens_saved == outcome.pre_prune.pruned_tokens_saved + outcome.pre_prune.shaken_tokens_saved

    loaded_state, _ = compaction_plugin._store(services).load()
    assert loaded_state.last_projection is not None
    assert loaded_state.last_projection.pre_prune.superseded_reads_pruned == 1
    assert loaded_state.cumulative.compaction_count == 1
    assert loaded_state.cumulative.manual_count == 1
    assert loaded_state.cumulative.pre_prune.superseded_reads_pruned == 1

    # Deactivation clears live last_projection, keeping cursor & historical cumulative totals.
    deactivated = prepare_compaction_deactivation(loaded_state.to_payload(), "session", SESSION_ID, 7)
    parsed_after = CompactionState.from_payload(deactivated)
    assert parsed_after.last_projection is None
    assert parsed_after.cumulative == loaded_state.cumulative
    assert deactivated["schema_version"] == SCHEMA_VERSION


def test_tui_context_command_opens_interactive_overlay_and_closes_on_esc() -> None:
    class _ContextStubClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(revision_id="rev-ctx", commands=())

        def command_input(
            self,
            session_id: str,
            name: str,
            expected_revision: str,
            *,
            arguments: Mapping[str, object] | None = None,
        ) -> CommandInputSnapshot:
            assert session_id == "s-1" and name == "context" and expected_revision == "rev-ctx"
            _ = arguments
            command = create_context_command(CompactionConfig())
            assert command.prepare_input is not None
            presentation = command.prepare_input(
                CommandInvocation(_ctx(), "context", {}),
                FakeServices(owner="compaction"),
            )
            return CommandInputSnapshot(revision_id="rev-ctx", presentation=presentation)

    terminal = StubTerminal(width=92, height=30)
    app = CoreTuiApp(_ContextStubClient(), session_id="s-1", terminal=terminal)
    descriptor = CommandDescriptor(
        owner="compaction",
        name="context",
        description="Inspect context window",
        effects=(ToolEffect.READ,),
        has_input=True,
        entry=SlashEntry(path=("context",)),
    )
    cache_catalog(app, (descriptor,), "rev-ctx")

    for ch in "/context":
        app._handle_composer_key(Key(ch, text=ch))
    app._handle_composer_key(Key("enter"))
    assert app._work.wait_idle(timeout=5.0)
    while app._drain_events():
        pass

    assert isinstance(app.active_overlay, InteractiveUiOverlay)
    assert app.active_overlay.title == "Context Usage & Compaction"
    rendered = _plain(app.active_overlay.render_rows(90, app.styles, max_rows=22))
    assert "Compaction & Pre-Pruning" in rendered

    app._handle_overlay_key(Key("esc"))
    assert app.active_overlay is None
    assert app.composer.value == ""


def test_end_to_end_core_context_command_view_and_compaction_survival(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    workspace.mkdir()
    (workspace / "sample.py").write_text("alpha = 1\n" * 60, encoding="utf-8")

    read_args = json.dumps({"path": "sample.py"})
    replies = [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": read_args}}],
            },
            finish="tool_calls",
            usage={"prompt_tokens": 1_200, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 800}},
        ),
        openai_response(
            message={"role": "assistant", "content": "Sample checked cleanly."},
            finish="stop",
            usage={"prompt_tokens": 1_800, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 1_200}},
        ),
        openai_response(message={"role": "assistant", "content": "compact continuity summary"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/gpt-4o"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "secret-loopback", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {"compaction": {"enabled": True, "config": {"keep_recent_tokens": 0}}},
                }
            ),
            encoding="utf-8",
        )
        core = open_core(workspace, state_dir=state_dir)
        register_core(core)
        session_id = core.create_session("sess-e2e-ctx").session_id
        run_res = core.run("Read sample.py and summarize.", session_id=session_id)
        assert run_res.status == "completed"

        # 1. Core persists aggregated RequestWindow buckets and per-tool occupancy.
        intents = [ev for ev in core.events_after(session_id) if ev.event_type == "core.provider_intent"]
        assert intents
        win = RequestWindow.from_payload(as_mapping(intents[-1].payload["request_window"], what="request_window"))
        assert any(tool.tool_name == "read" and tool.calls == 1 for tool in win.tools)

        # 2. command_input (`/context`) reads live breakdown with zero new committed events.
        events_before = len(core.events_after(session_id))
        catalog = core.command_catalog()
        snap = core.command_input(session_id, "context", expected_revision=catalog.revision_id)
        assert len(core.events_after(session_id)) == events_before
        assert snap.presentation.view_type == "ui"
        ui_view = UiViewData.from_payload(snap.presentation.data)
        rendered_text = _plain(render_ui_view(ui_view, 100))
        assert "endpoint/gpt-4o" in rendered_text
        assert "Active Window Breakdown" in rendered_text
        assert "Top Tool Outputs" in rendered_text and "read" in rendered_text
        assert "1,200 read" in rendered_text

        # 3. Declarative views (`core.plugin_views`) include compaction.context.
        views = core.plugin_views(session_id)
        ctx_view = next((v for v in views.views if v.owner == "compaction" and v.name == "context"), None)
        assert ctx_view is not None and ctx_view.view_type == "ui" and ctx_view.live is False

        # 4. Compact once, then verify /context CLI invoke & Core reopen preserve PrePrune + cumulative counters.
        comp_res = core.invoke_command(session_id, "compact", {}, expected_revision=catalog.revision_id)
        assert comp_res.status == "ok" and comp_res.data is not None and comp_res.data["noop"] is False

        ctx_res = core.invoke_command(session_id, "context", {}, expected_revision=catalog.revision_id)
        assert ctx_res.status == "ok" and ctx_res.data is not None
        parsed = ContextStatsReport.from_query(ctx_res.data)
        assert parsed is not None
        assert parsed.compaction.cumulative.compaction_count == 1
        assert parsed.compaction.cumulative.manual_count == 1
        assert parsed.compaction.active_dropped_bytes is not None and parsed.compaction.active_dropped_bytes > 0

        core.close()
        discard_core(core)

        reopened = open_core(workspace, state_dir=state_dir)
        try:
            rev = reopened.command_catalog().revision_id
            re_ctx = reopened.invoke_command(session_id, "context", {}, expected_revision=rev)
            assert re_ctx.status == "ok" and re_ctx.data is not None
            re_parsed = ContextStatsReport.from_query(re_ctx.data)
            assert re_parsed is not None
            assert re_parsed.compaction.cumulative.compaction_count == 1
            assert re_parsed.compaction.active_dropped_bytes == parsed.compaction.active_dropped_bytes
        finally:
            reopened.close()
