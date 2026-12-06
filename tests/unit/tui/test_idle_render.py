"""Idle TUI must not wake: renders happen on input/events/timers only."""

from __future__ import annotations

import threading
import time

from tests.fixtures.polling import wait_for
from tests.fixtures.tui_stubs import StubClient as _IdleClient
from tests.fixtures.tui_stubs import StubTerminal as _IdleTerminal
from voidcode.tui.events import WakeEvent
from voidcode.tui.terminal_app import CoreTuiApp


def test_idle_main_loop_renders_once_then_sleeps() -> None:
    """No input/events/timers: exactly the initial paint, then silence (no 30 Hz wakeups)."""
    terminal = _IdleTerminal()
    app = CoreTuiApp(_IdleClient(), session_id="", terminal=terminal)
    app.running = True
    worker = threading.Thread(target=app._main_loop, daemon=True)
    worker.start()
    try:
        wait_for(lambda: len(terminal.frames) >= 1, what="the initial idle paint")
        settled = len(terminal.frames)
        time.sleep(0.4)
        assert len(terminal.frames) == settled
    finally:
        app.running = False
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_queued_frame_renders_while_idle() -> None:
    """One queued frame wakes an idle loop into exactly one more render."""
    terminal = _IdleTerminal()
    app = CoreTuiApp(_IdleClient(), session_id="", terminal=terminal)
    app.running = True
    worker = threading.Thread(target=app._main_loop, daemon=True)
    worker.start()
    try:
        wait_for(lambda: len(terminal.frames) >= 1, what="the initial idle paint")
        settled = len(terminal.frames)
        app.event_queue.put(WakeEvent())
        wait_for(lambda: len(terminal.frames) >= settled + 1, what="one frame after WakeEvent")
        assert len(terminal.frames) == settled + 1
    finally:
        app.running = False
        worker.join(timeout=5)
        assert not worker.is_alive()
