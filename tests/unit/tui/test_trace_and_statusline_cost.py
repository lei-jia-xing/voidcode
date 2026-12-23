"""Tests for statusline cost/speed metrics and the read-only /trace TUI overlay."""

from __future__ import annotations

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal, make_stream_event, plain_rows, settle_app, strip_ansi
from voidcode.config import parse_config
from voidcode.core.events import EventType
from voidcode.projections.model_usage import ModelUsage, compute_output_tps
from voidcode.sdk._client_common import (
    CoreClientError,
    HealthModel,
    HealthStatus,
)
from voidcode.sdk.codec import encode_provider_result
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult
from voidcode.sdk.trace import (
    SessionTraceReport,
    TraceSpan,
    TruncationMetrics,
)
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.input_catalog import InputCatalog
from voidcode.tui.keys import Key
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.ui_layout import InteractiveUiOverlay, render_ui_view


def _plain(rows: list[str] | str) -> str:
    return strip_ansi(rows) if isinstance(rows, str) else plain_rows(rows)


def _health(*, context_window: int = 200_000) -> HealthStatus:
    return HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/tmp/ws",
        revision_id="rev-1",
        launch_protocol=1,
        core_version="0.1.0",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt-5.2",
            provider="openai",
            model="gpt-5.2",
            reasoning_effort="high",
            reasoning_levels=("low", "medium", "high"),
            context_window=context_window,
        ),
    )


class _TraceStubClient(StubClient):
    def __init__(self, *, report: SessionTraceReport | None = None, trace_error: Exception | None = None) -> None:
        super().__init__(revision_id="rev-1", workspace="/tmp/ws")
        self.report = report
        self.trace_error = trace_error
        self.trace_calls: list[tuple[str, bool]] = []

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        del since_sequence, until_sequence
        self.trace_calls.append((session_id, include_children))
        if self.trace_error is not None:
            raise self.trace_error
        assert self.report is not None
        return self.report


def test_compute_output_tps_decode_e2e_and_invalid_boundaries() -> None:
    # Decode phase subtracts TTFT when 0 < ttft_ms < elapsed_ms
    tps = compute_output_tps(200, elapsed_ms=2500, ttft_ms=500)
    assert tps == pytest.approx(100.0)

    # Without TTFT, or when TTFT is invalid/zero/exceeds elapsed, falls back to E2E elapsed
    assert compute_output_tps(150, elapsed_ms=1500, ttft_ms=None) == pytest.approx(100.0)
    assert compute_output_tps(150, elapsed_ms=1500, ttft_ms=0) == pytest.approx(100.0)
    assert compute_output_tps(150, elapsed_ms=1500, ttft_ms=1500) == pytest.approx(100.0)

    # Missing, zero, negative, or bool fields never fabricate speeds
    assert compute_output_tps(None, elapsed_ms=1000) is None
    assert compute_output_tps(0, elapsed_ms=1000) is None
    assert compute_output_tps(10, elapsed_ms=0) is None
    assert compute_output_tps(10, elapsed_ms=-5) is None
    assert compute_output_tps(True, elapsed_ms=1000) is None  # type: ignore[arg-type]
    assert compute_output_tps(10, elapsed_ms=True) is None  # type: ignore[arg-type]


def test_stream_events_track_cost_and_speed_honestly_and_reset_on_switch() -> None:
    terminal = StubTerminal(width=120, height=24)
    app = CoreTuiApp(StubClient(revision_id="rev-1", workspace="/tmp/ws"), session_id="session-alpha", terminal=terminal)
    app.state.upgrade = _health()
    rows: list[str] = []

    try:
        # Turn 1: known cost + TTFT -> decode tok/s = 1000 / ((10500 - 500) / 1000) = 100.0 tok/s
        turn1 = ProviderTurnResult(
            usage=ProviderTokenUsage(input_tokens=5000, output_tokens=1000, cost_usd=0.042),
        )
        ev1 = make_stream_event(
            1,
            EventType.MODEL_TURN.value,
            session_id="session-alpha",
            content=turn1,
            result=encode_provider_result(turn1),
            elapsed_ms=10500,
            ttft_ms=500,
            cost_usd=0.042,
        )
        handle_stream_event(app, ev1, rows)

        assert app.state.cumulative_cost_usd == pytest.approx(0.042)
        assert app.state.has_unknown_cost is False
        assert app.state.latest_output_tps == pytest.approx(100.0)
        rendered1 = _plain(render_statusline_row(app.statusline_snapshot(), width=120, styles=Styles()))
        assert "5.0k/200k" in rendered1
        assert "6.0k · $0.042" in rendered1

        # Turn 2: unpriced model turn marks total approximate (~$0.042) and clears speed when unmeasured
        malformed_decoded = ModelUsage.from_event(
            {"elapsed_ms": True, "cost_usd": float("nan"), "ttft_ms": -10, "usage": {"cache_write_tokens": -5}},
            None,
        )
        assert malformed_decoded.elapsed_ms is None
        assert malformed_decoded.cost_usd is None
        assert malformed_decoded.ttft_ms is None
        assert malformed_decoded.cache_write_tokens is None

        typed_cw = ModelUsage.from_event(
            {},
            ProviderTurnResult(usage=ProviderTokenUsage(input_tokens=100, output_tokens=20, cache_write_tokens=64)),
        )
        assert typed_cw.cache_write_tokens == 64
        mapping_cw = ModelUsage.from_event({"usage": {"input_tokens": 100, "output_tokens": 20, "cache_write_tokens": 32}}, None)
        assert mapping_cw.cache_write_tokens == 32

        turn2 = ProviderTurnResult(
            usage=ProviderTokenUsage(input_tokens=8000, output_tokens=500, cost_usd=None),
        )
        ev2 = make_stream_event(
            2,
            EventType.MODEL_TURN.value,
            session_id="session-alpha",
            content=turn2,
            result=encode_provider_result(turn2),
            elapsed_ms=True,
        )
        handle_stream_event(app, ev2, rows)

        assert app.state.cumulative_cost_usd == pytest.approx(0.042)
        assert app.state.has_unknown_cost is True
        assert app.state.latest_output_tps is None
        rendered2 = _plain(render_statusline_row(app.statusline_snapshot(), width=120, styles=Styles()))
        assert "14.5k · ~$0.042" in rendered2

        # Side MODEL_QUERY updates cumulative tokens and cost without overriding context meter or speed
        ev_query = make_stream_event(
            3,
            EventType.MODEL_QUERY.value,
            session_id="session-alpha",
            usage={"input_tokens": 200, "output_tokens": 50},
            cost_usd=0.008,
        )
        handle_stream_event(app, ev_query, rows)
        assert app.state.latest_input_tokens == 8000
        assert app.state.cumulative_input_tokens == 13200
        assert app.state.cumulative_output_tokens == 1550
        assert app.state.cumulative_cost_usd == pytest.approx(0.050)
        assert app.state.latest_output_tps is None

        # Switching sessions resets cost, unknown-cost flag, and speed cleanly
        app._switch_session("session-beta")
        assert app.state.cumulative_cost_usd is None
        assert app.state.has_unknown_cost is False
        assert app.state.latest_output_tps is None
    finally:
        app._work.shutdown(join_timeout=2)


def test_statusline_cost_and_speed_segments_and_narrow_compaction() -> None:
    cfg = parse_config(
        {
            "tui": {
                "theme": "tokyonight",
                "statusline": {"segments": ["mode", "model", "usage", "cost", "speed"], "separator": " · "},
            }
        }
    )
    chrome = resolve_chrome(cfg.tui)
    client = StubClient(workspace="/tmp/ws")

    # Separate "cost" segment suppresses duplicate cost inside "usage"; unmeasured cost/speed are omitted
    snap_unknown = StatuslineSnapshot(
        chrome=chrome,
        upgrade=_health(),
        client=client,
        session_id="s1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=4000,
        cumulative_input_tokens=5000,
        cumulative_output_tokens=1200,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
        cumulative_cost_usd=None,
        has_unknown_cost=True,
        latest_output_tps=None,
    )
    unknown_row = _plain(render_statusline_row(snap_unknown, width=100, styles=Styles()))
    assert "6.2k total" in unknown_row
    assert "$" not in unknown_row
    assert "tok/s" not in unknown_row

    # Known cost + speed render cleanly on wide screens and compact on narrow screens
    snap_measured = StatuslineSnapshot(
        chrome=chrome,
        upgrade=_health(),
        client=client,
        session_id="s1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=4000,
        cumulative_input_tokens=15000,
        cumulative_output_tokens=1800,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
        cumulative_cost_usd=0.042,
        has_unknown_cost=False,
        latest_output_tps=54.3,
    )
    wide = _plain(render_statusline_row(snap_measured, width=100, styles=Styles()))
    assert "16.8k total" in wide
    assert "$0.042" in wide
    assert "54.3 tok/s" in wide

    narrow_speed = _plain(render_statusline_row(snap_measured, width=54, styles=Styles()))
    assert "54/s" in narrow_speed or "$0.042" in narrow_speed

    # Embedded usage+cost mode shrinks usage+cost cleanly before dropping it
    cfg_embedded = parse_config({"tui": {"statusline": {"segments": ["model", "usage"], "separator": " · "}}})
    snap_embedded = StatuslineSnapshot(
        chrome=resolve_chrome(cfg_embedded.tui),
        upgrade=_health(),
        client=client,
        session_id="s1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=None,
        cumulative_input_tokens=15000,
        cumulative_output_tokens=1800,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
        cumulative_cost_usd=0.042,
        has_unknown_cost=False,
        latest_output_tps=None,
    )
    wide_embedded = _plain(render_statusline_row(snap_embedded, width=50, styles=Styles()))
    assert wide_embedded == "openai/gpt-5.2 · 16.8k · $0.042"
    compact_embedded = _plain(render_statusline_row(snap_embedded, width=30, styles=Styles()))
    assert compact_embedded == "openai/gpt-5.2 · 16.8k · $0.04"
    tight_embedded = _plain(render_statusline_row(snap_embedded, width=24, styles=Styles()))
    assert tight_embedded == "openai/gpt-5.2 · 16.8k"


def test_trace_catalog_route_has_no_cost_command_and_opens_readonly_overlay() -> None:
    report = SessionTraceReport(
        session_id="s1\x1b[31m-evil",
        since_sequence=0,
        through_sequence=12,
        include_children=True,
        span_count=5,
        truncation=TruncationMetrics(
            total_tool_calls=4,
            truncated_results=2,
            recovered_truncated_results=1,
            reread_tool_calls=1,
            truncation_rate=0.5,
            reread_rate=0.25,
        ),
        spans=(
            TraceSpan(
                span_id="run:s1:r1",
                parent_span_id=None,
                kind="run",
                name="run:r1",
                session_id="s1",
                run_id="r1",
                start_sequence=1,
                end_sequence=12,
                status="completed",
                elapsed_ms=2400,
                children=(
                    TraceSpan(
                        span_id="turn:s1:2",
                        parent_span_id="run:s1:r1",
                        kind="provider_turn",
                        name="openai/gpt-5.2",
                        session_id="s1",
                        run_id="r1",
                        start_sequence=2,
                        end_sequence=8,
                        status="completed",
                        elapsed_ms=1400,
                        ttft_ms=400,
                        input_tokens=4200,
                        output_tokens=200,
                        cache_read_tokens=3000,
                        cost_usd=0.018,
                        children=(
                            TraceSpan(
                                span_id="tool:s1:call-1",
                                parent_span_id="turn:s1:2",
                                kind="tool",
                                name="read",
                                session_id="s1",
                                run_id="r1",
                                start_sequence=6,
                                end_sequence=7,
                                status="completed",
                                elapsed_ms=35,
                                owner="files",
                                truncated=True,
                                reread=True,
                            ),
                            TraceSpan(
                                span_id="child:s2",
                                parent_span_id="tool:s1:call-1",
                                kind="child_session",
                                name="child:s2\x1b[2J",
                                session_id="s2",
                                child_session_id="s2",
                                status="failed",
                                elapsed_ms=650,
                                error_kind="tool_error",
                                children=(
                                    TraceSpan(
                                        span_id="turn:s2:1",
                                        parent_span_id="child:s2",
                                        kind="provider_turn",
                                        name="openai/gpt-5.2-mini",
                                        session_id="s2",
                                        status="completed",
                                        elapsed_ms=600,
                                        ttft_ms=100,
                                        input_tokens=800,
                                        output_tokens=100,
                                        cost_usd=0.002,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    client = _TraceStubClient(report=report)
    terminal = StubTerminal(width=110, height=30)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)

    try:
        catalog = app._input_catalog
        assert isinstance(catalog, InputCatalog)
        suggestions = [item.path for item in catalog.complete("")]
        assert "/trace" in suggestions
        assert "/cost" not in suggestions

        assert app._dispatch_slash_command("/trace") is True
        settle_app(app)

        assert client.trace_calls == [("s1", True)]
        overlay = app.active_overlay
        assert isinstance(overlay, InteractiveUiOverlay)
        assert overlay.view.actions == ()
        assert "Session Trace (/trace ·" in overlay.title
        assert "\x1b" not in overlay.title

        wide_raw = "\n".join(render_ui_view(overlay.view, width=106, styles=Styles()))
        assert "\x1b[31m" not in wide_raw
        assert "\x1b[2J" not in wide_raw
        wide_text = _plain(wide_raw)
        assert "2 turns" in wide_text
        assert "latest TTFT 100ms" in wide_text
        assert "latest 200 tok/s" in wide_text
        assert "in 5.0k · out 300 · cached 3.0k" in wide_text
        assert "$0.020" in wide_text
        assert "2 truncated (50%)" in wide_text
        assert "1 recovered" in wide_text
        assert "1 reread (25%)" in wide_text
        assert "openai/gpt-5.2" in wide_text
        assert "trunc+reread" in wide_text
        assert "err:tool_error" in wide_text

        # Narrow responsive table branch hides standalone State/TTFT columns cleanly
        narrow_text = _plain(render_ui_view(overlay.view, width=76, styles=Styles()))
        assert "openai/gpt-5.2" in narrow_text
        assert "4.2k→200" in narrow_text

        # Control sequences inside untrusted session/span strings are escaped before ANSI output
        raw_rendered = "\n".join(overlay.render_rows(width=100, styles=Styles()))
        assert "\x1b[31m" not in raw_rendered
        assert "\x1b[2J" not in raw_rendered

        # Esc closes read-only overlay cleanly
        app._dispatch_keys([Key("escape")])
        assert app.active_overlay is None
    finally:
        app._work.shutdown(join_timeout=2)


def test_trace_empty_report_and_failure_visibility() -> None:
    empty_client = _TraceStubClient(report=SessionTraceReport(session_id="s-empty", span_count=0))
    terminal = StubTerminal(width=90, height=24)
    app = CoreTuiApp(empty_client, session_id="s-empty", terminal=terminal)

    try:
        app._dispatch_slash_command("/trace")
        settle_app(app)
        overlay = app.active_overlay
        assert isinstance(overlay, InteractiveUiOverlay)
        plain = _plain(overlay.render_rows(width=90, styles=Styles()))
        assert "No trace spans recorded" in plain
        assert "0 turns" in plain
        assert "0 tool calls" in plain
        app._dispatch_keys([Key("escape")])
        assert app.active_overlay is None

        # Failing client.trace surfaces visible error row and clears loading status
        failing_client = _TraceStubClient(trace_error=CoreClientError("trace storage unavailable", code="trace_failed"))
        failing_terminal = StubTerminal(width=90, height=24)
        failing_app = CoreTuiApp(failing_client, session_id="s-fail", terminal=failing_terminal)
        try:
            failing_app._dispatch_slash_command("/trace")
            settle_app(failing_app)
            assert failing_app.active_overlay is None
            assert failing_app.status_line == ""
            committed = _plain(failing_terminal.committed)
            assert "Failed to load trace: trace storage unavailable" in committed
        finally:
            failing_app._work.shutdown(join_timeout=2)
    finally:
        app._work.shutdown(join_timeout=2)
