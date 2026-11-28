"""Failures stay complete, control-safe, and visible outside transient status rows."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from voidcode.sdk.client import ClientCapabilities, CommandCatalog, CoreClientError, EventFrame, SessionRow, StreamEvent
from voidcode.sdk.views import PluginViewDescriptor, ViewsSnapshot
from voidcode.tui import operations
from voidcode.tui.clipboard_image import ClipboardImageUnavailable
from voidcode.tui.events import FollowupFailedEvent, LiveViewsFailedEvent, NoticeEvent, StreamEventEvent
from voidcode.tui.terminal_app import CoreTuiApp


class _StubTerminal:
    width = 100
    content_width = 100
    height = 24
    eof = False
    color_system = None

    def query_default_background_rgb(self) -> None:
        return None

    def __init__(self) -> None:
        self.committed: list[str] = []
        self.frames: list[list[str]] = []

    def commit_rows(self, rows: list[str]) -> None:
        self.committed.extend(rows)

    def paint_frame(self, frame: Any) -> None:
        self.frames.append(list(frame.rows))


class _StubClient:
    capabilities = ClientCapabilities()

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())

    def views(self, session_id: str) -> ViewsSnapshot:
        return ViewsSnapshot(revision_id="rev-1", views=())

    def get_session(self, session_id: str) -> SessionRow:
        return SessionRow(
            session_id=session_id,
            workspace="/ws",
            status="idle",
            active_revision_id="rev-1",
            run_id=None,
            turn=0,
            last_event_sequence=0,
        )


def _plain(rows: list[str]) -> str:
    return "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", row) for row in rows)


def _app(client: Any | None = None) -> tuple[CoreTuiApp, _StubTerminal]:
    terminal = _StubTerminal()
    app = CoreTuiApp(client or _StubClient(), session_id="s1", terminal=terminal)  # type: ignore[arg-type]
    app._refresh_followups = lambda: None  # type: ignore[method-assign]
    app._refresh_live_views = lambda: None  # type: ignore[method-assign]
    return app, terminal


def _event(sequence: int, event_type: str, payload: dict[str, object]) -> StreamEvent:
    return StreamEvent(
        session_id="s1",
        sequence=sequence,
        type=event_type,
        run_id="run-1",
        revision_id="rev-1",
        source="core",
        actor="core",
        payload=payload,
    )


def test_status_line_sanitizes_controls_and_newlines() -> None:
    app, _ = _app()
    app.status_line = "bad\x1b[2J\nnext"

    assert "\x1b" not in app.status_line
    assert "bad" in app.status_line and "next" in app.status_line


def test_narrow_status_row_wraps_instead_of_clipping_the_reason() -> None:
    app, terminal = _app()
    terminal.width = 20
    terminal.content_width = 20
    app.status_line = "Failure with a long explanation and TAIL"

    app._render_frame()

    assert "TAIL" in _plain(terminal.frames[-1])
    assert "\x1b[2J" not in app.status_line


def test_followup_failure_commits_full_multiline_reason() -> None:
    app, terminal = _app()
    app.event_queue.put(
        FollowupFailedEvent(
            prompt="retry me",
            error="first line\nsecond line with the actionable tail",
            session_id="s1",
            generation=app._generation,
        )
    )

    app._drain_events()

    assert app.composer.value == "retry me"
    assert app.status_line.startswith("Error: first line")
    text = _plain(terminal.committed)
    assert "first line" in text and "second line with the actionable tail" in text


def test_live_view_failure_drops_stale_state_and_deduplicates_reason() -> None:
    app, terminal = _app()
    stale = PluginViewDescriptor(
        owner="subagents",
        name="monitor",
        title="Monitor",
        view_type="status",
        data={"label": "state", "value": "running"},
        live=True,
    )
    app._live_views = (stale,)
    app._run_active = True
    frame = LiveViewsFailedEvent(error="server unavailable", session_id="s1", generation=app._generation)

    app.event_queue.put(frame)
    app._drain_events()
    first = list(terminal.committed)
    app.event_queue.put(frame)
    app._drain_events()

    assert app._live_views == ()
    assert app._live_views_error == "server unavailable"
    assert terminal.committed == first
    assert "server unavailable" in _plain(first)


def test_malformed_session_event_is_contained_and_cursor_advances() -> None:
    app, terminal = _app()
    malformed = _event(
        1,
        "core.tool_intent",
        {
            "invocation_id": "call-1",
            "call": {"tool_name": "read", "arguments": {}, "tool_call_id": "call-1"},
            "icon": {"glyph": 7},
        },
    )
    app.event_queue.put(StreamEventEvent(frame=EventFrame(session_id="s1", event=malformed), session_id="s1", generation=app._generation))
    app.event_queue.put(
        StreamEventEvent(
            frame=EventFrame(session_id="s1", event=_event(2, "core.user_message", {"content": "still alive"})),
            session_id="s1",
            generation=app._generation,
        )
    )

    app._drain_events()

    assert app._session_cursors["s1"] == 2
    text = _plain(terminal.committed)
    assert "sequence=1 type=core.tool_intent error=ValueError" in text
    assert "glyph" not in text


def test_model_switch_config_read_failure_returns_a_visible_event(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "voidcode.toml"
    config_path.write_text("schema_version = 1\n", encoding="utf-8")
    original_read = Path.read_bytes

    def refused(path: Path, *args: object, **kwargs: object) -> bytes:
        if path == config_path:
            raise PermissionError("config read refused")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", refused)
    event = operations.switch_model(
        _StubClient(),
        workspace=tmp_path,
        field="model",
        value="openai/gpt-5.2",
        revision="rev-1",
        session_id="s1",
        generation=1,
    )

    assert event.ok is False
    assert event.stage == "config"
    assert "config read refused" in event.error


def test_reconnect_health_failure_is_committed_instead_of_silently_returning() -> None:
    class _FailingHealthClient(_StubClient):
        def health(self):
            raise CoreClientError("health unavailable", code="health_failed")

    app, terminal = _app(_FailingHealthClient())
    app._follower.reconcile_connection("s1")
    assert app._work.wait_idle(timeout=5)

    app._drain_events()

    text = _plain(terminal.committed)
    assert "Reconnect refresh incomplete" not in text
    assert "health (health unavailable)" in text


def test_terminal_input_outage_emits_a_visible_retry_notice() -> None:
    class _FailingTerminal(_StubTerminal):
        def read_bytes(self, timeout: float | None = 0.0) -> bytes:
            raise OSError("input descriptor lost")

        def drain_kitty_replies(self) -> tuple[()]:
            return ()

    terminal = _FailingTerminal()
    app = CoreTuiApp(_StubClient(), session_id="s1", terminal=terminal)  # type: ignore[arg-type]
    app._start_input_thread()
    try:
        frame = app.event_queue.get(timeout=5)
        assert isinstance(frame, NoticeEvent)
        assert "Terminal input unavailable (OSError); retrying" == frame.text
    finally:
        app._input_stop.set()
        thread = app._input_thread
        if thread is not None:
            thread.join(timeout=2)
        app._work.shutdown(join_timeout=2)


def test_slow_clipboard_failure_cannot_cross_a_session_generation(monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocked() -> None:
        started.set()
        release.wait(5)
        raise ClipboardImageUnavailable("clipboard stayed unavailable")

    monkeypatch.setattr("voidcode.tui.input_actions.read_clipboard_image", blocked)
    app, terminal = _app()
    app._attach_clipboard_image()
    assert started.wait(5)
    app._follower.new_epoch()
    release.set()
    assert app._work.wait_idle(timeout=5)

    app._drain_events()

    assert terminal.committed == []


def test_remote_disconnect_emits_one_actionable_notice() -> None:
    class _DisconnectClient:
        capabilities = ClientCapabilities()

        async def events_stream(self, *_args: object, **_kwargs: object):
            raise CoreClientError("socket closed", code="outcome_unknown")
            yield  # pragma: no cover - makes this an async generator

    app, terminal = _app(_DisconnectClient())
    app._follower.start_stream("s1")
    try:
        frame = app.event_queue.get(timeout=5)
        assert isinstance(frame, NoticeEvent)
        assert frame.tone == "warning"
        assert "reconnecting automatically" in frame.text
        assert "inspect session history" in frame.text
        app.event_queue.put(frame)
        app._drain_events()
        assert "inspect session history" in _plain(terminal.committed)
    finally:
        app._stop_event.set()
        app._work.shutdown(join_timeout=2)
