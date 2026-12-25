"""Main-loop, timer, and live-refresh runtime driver for ``CoreTuiApp``."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from . import catalog, events, operations
from .event_pump import drain_events
from .rendering import QUIT_ARM_SECONDS
from .rendering import banner_rows as _banner_rows
from .views import (
    InteractiveChoices,
    InteractiveMarkdown,
    InteractiveUiOverlay,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


#: Fallback live-view cadence when a reply carries no explicit refresh interval.
_LIVE_REFRESH_FALLBACK_SECONDS = 60.0
#: Spinner/live cadence while animations run (~12 fps is smooth for Braille spinners).
_SPINNER_TICK_SECONDS = 1 / 12
#: Retry nap for instant-returning read doubles.
_INPUT_RETRY_SECONDS = 0.01
#: Input-fd read slice: bounds each locked terminal read.
_INPUT_READ_SLICE_SECONDS = 0.05
#: Idle queue-block ceiling.
_MAX_IDLE_BLOCK_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class _Deadline:
    at: float
    fire: Callable[[], bool]


class RuntimeDriver:
    """Own TUI lifecycle, input reader thread, timers, and event-loop pumping."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app

    def run(self) -> int:
        app = self._app
        app.running = True
        try:
            app._init_session()
            catalog.load(app)
            app._maybe_welcome()
            app._start_event_stream()
            return app._main_loop()
        finally:
            app.running = False
            app._stop_event.set()
            app._input_stop.set()
            # Cancel the stream before shutdown joins its worker: an idle follow
            # stream is waiting on async network events, and cancellation wakes it.
            app._completion.cancel()
            try:
                if app._stream_cancel is not None:
                    app._stream_cancel.close()
            finally:
                app._work.shutdown()
                app._artifact_exports.cleanup()
                if app.owns_terminal:
                    app.terminal.close()

    def init_session(self) -> None:
        app = self._app
        if app.state.session_id:
            # Explicit reference must resolve safely, never create a new named session.
            record = app.client.resolve_session(app.state.session_id)
        elif app._continue_latest:
            record = app.client.resolve_session("latest", include_archived=False)
        else:
            record = app.client.create_session()
        if not record.session_id:
            raise RuntimeError("Server returned a session without session_id")
        app.state.session_id = record.session_id
        # Routine attachment is quiet: ids are diagnostics, not idle chrome.
        app.status_line = ""

    def maybe_submit_initial_prompt(self, frame: events.ReconciledEvent) -> None:
        """Consume the launch intent once on a healthy, attached and hydrated session."""
        app = self._app
        if not app._initial_prompt_pending:
            return
        app._initial_prompt_pending = False
        if frame.failures or app.state.upgrade is None or app.state.upgrade.fenced or not app.catalog_revision:
            app.status_line = "Initial prompt kept · reconnect and press Enter to submit"
            return
        if (
            frame.session_status not in ("idle", "completed", "failed", "interrupted")
            or app.pending_approval is not None
            or app.active_overlay is not None
            or app.state.working.run_active
        ):
            app.status_line = "Initial prompt kept · finish the current interaction before submitting"
            return
        # Remote clients cannot reliably infer session overlays from a missing
        # default model. Do not start an unverified model turn automatically.
        if app.model_missing:
            app._commands.show_model_setup()
            return
        health_model = app.state.upgrade.model
        if health_model is None or (health_model.raw is None and app.client.model_missing_for(app.state.session_id) is not False):
            app.status_line = "Model readiness unknown · initial prompt kept"
            return
        app._input_router.submit_initial_prompt()

    def maybe_welcome(self) -> None:
        """Commit the welcome mark once when the attached session is durably empty."""
        app = self._app
        if app.state.session_id in app.state.welcomed_sessions or app.state.session_cursors.get(app.state.session_id, 0):
            return
        try:
            if app.client.get_session(app.state.session_id).last_event_sequence:
                app.state.welcomed_sessions.add(app.state.session_id)
                return
        except Exception:
            return
        rows = _banner_rows(app.banner, app.styles, width=app.terminal.content_width)
        app.state.welcomed_sessions.add(app.state.session_id)
        if rows:
            app.terminal.commit_rows(rows)

    def start_event_stream(self) -> None:
        """Begin following the current session; the follower owns thread + cancel lifecycle."""
        app = self._app
        app._follower.start_stream(app.state.session_id)

    def note_stream_reconnect(self) -> None:
        """Clear stream readiness; the follower calls this on every reconnect."""
        self._app.state.working.stream_ready = False

    def _immediate_render_key(self) -> tuple[object, ...]:
        app = self._app
        working = app.state.working
        return (
            working.run_active,
            working.cancel_pending,
            tuple(working.active_tools),
            working.stream_dispatch,
            working.queued_followups,
            app.state.pending_images.items,
            app.state.attachment_path,
            app.state.live_views,
            app.state.status_line,
            app.state.status_line_kind,
            app.state.upgrade,
            app.state.quit_armed_at,
            app.state.session_id,
            app.composer.value,
            app.composer.cursor,
            app.composer.completion,
            app.composer._completion_index,
            app.styles.theme_name,
            app.terminal.width,
            app.terminal.height,
            app.active_overlay,
            app.pending_approval,
        )

    def main_loop(self) -> int:
        app = self._app
        app._start_input_thread()
        last_render_at = time.monotonic()
        pending_render = False
        last_key = self._immediate_render_key()
        try:
            app._render_frame()
            last_render_at = time.monotonic()
            last_key = self._immediate_render_key()
            while app.running:
                animating = self._animations_live()
                timeout = self._idle_timeout(next_spinner_at=last_render_at + _SPINNER_TICK_SECONDS if animating else None)
                was_painted = bool(getattr(app.terminal, "_painted", False))
                drained = app._drain_events(timeout=timeout)
                wiped = was_painted and not bool(getattr(app.terminal, "_painted", False))
                fired = self._fire_due_timers()
                now = time.monotonic()
                animating = self._animations_live()
                current_key = self._immediate_render_key()
                immediate = (
                    wiped or fired or not animating or app.active_overlay is not None or app.pending_approval is not None or current_key != last_key
                )
                if drained or pending_render or animating or fired:
                    if (immediate and (drained or fired or pending_render or current_key != last_key or wiped)) or (
                        animating and now - last_render_at >= _SPINNER_TICK_SECONDS
                    ):
                        app._render_frame()
                        last_render_at = time.monotonic()
                        pending_render = False
                        last_key = self._immediate_render_key()
                    elif drained and animating:
                        pending_render = True
        finally:
            app._input_stop.set()
            thread, app._input_thread = app._input_thread, None
            if thread is not None:
                thread.join(timeout=1.0)
        return 0

    def start_input_thread(self) -> None:
        """Read terminal bytes on a daemon thread; the main loop stays in queue.get."""
        app = self._app
        app._input_stop.clear()

        def worker() -> None:
            input_failed = False
            last_winch_seq = getattr(app.terminal, "_winch_seq", 0)
            while not app._input_stop.is_set():
                try:
                    with app._terminal_read_lock:
                        chunk = app.terminal.read_bytes(timeout=_INPUT_READ_SLICE_SECONDS)
                        replies = list(app.terminal.drain_kitty_replies())
                except Exception as exc:
                    if app._input_stop.is_set():
                        return
                    if not input_failed:
                        app.event_queue.put(
                            events.NoticeEvent(
                                text=f"Terminal input unavailable ({type(exc).__name__}); retrying",
                                tone="warning",
                                session_id=app.state.session_id,
                                generation=app._generation,
                            )
                        )
                    input_failed = True
                    time.sleep(_INPUT_RETRY_SECONDS)
                    continue
                input_failed = False
                winch_seq = getattr(app.terminal, "_winch_seq", 0)
                if winch_seq != last_winch_seq:
                    last_winch_seq = winch_seq
                    app.event_queue.put(events.WakeEvent())
                if not chunk and not replies:
                    if app._input_stop.is_set():
                        return
                    if app.terminal.eof:
                        app.event_queue.put(events.InputEofEvent())
                        return
                    time.sleep(_INPUT_RETRY_SECONDS)
                    continue
                if chunk:
                    app.event_queue.put(events.InputEvent(chunk=chunk, arrived_at=time.monotonic()))
                for reply in replies:
                    app.event_queue.put(events.KittyReplyEvent(reply=reply))

        app._input_thread = app._work.start("Input", worker)
        if app._input_thread is None:
            raise RuntimeError("TUI work group is already shut down")

    def _animations_live(self) -> bool:
        working = self._app.state.working
        return bool(working.run_active or working.stream_dispatch is not None or working.active_tools)

    def _live_input_gate(self) -> Literal["armed", "paused", "stale", "off"]:
        state = self._app.state
        live = state.live_input
        if live is None or state.live_refresh_at <= 0.0:
            return "off"
        if state.overlays.approval is not None:
            return "paused"
        overlay = state.overlays.active
        if not isinstance(overlay, (InteractiveChoices, InteractiveMarkdown, InteractiveUiOverlay)):
            return "paused"
        return "armed" if overlay.revision_id == live.revision else "stale"

    def _fire_live_input_due(self) -> bool:
        self.poll_live_input()
        return False

    def _fire_live_views_due(self) -> bool:
        self._poll_live_views()
        return False

    def _expire_quit_arm(self) -> bool:
        self._app.state.quit_armed_at = float("-inf")
        return True

    def _scheduled_deadlines(self, *, include_stale: bool) -> tuple[_Deadline, ...]:
        app = self._app
        deadlines: list[_Deadline] = []
        if app._escape_flush_at:
            deadlines.append(_Deadline(app._escape_flush_at, lambda: app._handle_input_bytes(b"")))
        gate = self._live_input_gate()
        if gate == "armed" or (include_stale and gate == "stale"):
            deadlines.append(_Deadline(app.state.live_refresh_at, self._fire_live_input_due))
        if self.live_views_armed():
            deadlines.append(_Deadline(app.state.live_views_refresh_at, self._fire_live_views_due))
        if app._artifact_ack_deadline is not None:
            deadlines.append(_Deadline(app._artifact_ack_deadline[2], lambda: True))
        if app.state.quit_armed_at != float("-inf"):
            deadlines.append(_Deadline(app.state.quit_armed_at + QUIT_ARM_SECONDS, self._expire_quit_arm))
        return tuple(deadlines)

    def _idle_timeout(self, *, next_spinner_at: float | None = None) -> float:
        """Seconds until the next timer fire; fully idle parks on the liveness snooze."""
        now = time.monotonic()
        waits = [max(0.0, d.at - now) for d in self._scheduled_deadlines(include_stale=False)]
        if self._animations_live():
            wait = _SPINNER_TICK_SECONDS if next_spinner_at is None else max(0.0, next_spinner_at - now)
            waits.append(wait)
        # Fully idle: a long liveness snooze, not a spin. Real events, input,
        # and the shutdown wake return from queue.get immediately; renders
        # still happen only on drained frames, fired timers, or animations.
        return min(min(waits), _MAX_IDLE_BLOCK_SECONDS) if waits else _MAX_IDLE_BLOCK_SECONDS

    def _fire_due_timers(self) -> bool:
        """Run due timer actions; returns True when visible state may have changed."""
        now = time.monotonic()
        resized = self._app.terminal.resize_pending()
        if resized:
            self._app.state.quit_armed_at = float("-inf")
        fired = resized
        for deadline in self._scheduled_deadlines(include_stale=True):
            if now >= deadline.at and deadline.fire():
                fired = True
        return fired

    def poll_live_input(self) -> None:
        """Fire one live refresh when its deadline passes and the view still owns focus."""
        app = self._app
        gate = self._live_input_gate()
        if gate in ("off", "paused"):
            return
        if time.monotonic() < app.state.live_refresh_at:
            return
        if gate == "stale":
            app.state.live_input = None
            app.state.live_refresh_at = 0.0
            return
        app.state.live_refresh_at = time.monotonic() + _LIVE_REFRESH_FALLBACK_SECONDS  # rearmed by the reply; never stacks workers
        app._sessions.refresh_live_input_async()

    def live_views_armed(self) -> bool:
        state = self._app.state
        return state.live_views_refresh_at > 0.0 and (
            state.working.run_active or bool(state.working.active_tools) or any(view.is_live_strip for view in state.live_views)
        )

    def _poll_live_views(self) -> None:
        app = self._app
        if not self.live_views_armed():
            return
        if time.monotonic() < app.state.live_views_refresh_at:
            return
        app.state.live_views_refresh_at = time.monotonic() + _LIVE_REFRESH_FALLBACK_SECONDS
        app._refresh_live_views()

    def refresh_live_views(self) -> None:
        app = self._app
        if app.state.live_views_inflight:
            app.state.live_views_dirty = True
            return
        app.state.live_views_dirty = False
        app.state.live_views_inflight = True
        session_id, generation = app.state.session_id, app._generation
        app._work.submit(
            "CoreLiveViews",
            lambda: app.event_queue.put(operations.load_live_views(app.client, session_id=session_id, generation=generation)),
        )

    def live_stream_rows(self, width: int) -> list[str]:
        """Partial markdown and reasoning of the in-flight dispatch for the live region."""
        app = self._app
        return app._stream_controller.live_stream_rows(width, app.styles)

    def drain_events(self, timeout: float | None = None) -> int:
        """Drain typed frames through the one pump/router in ``event_pump``."""
        return drain_events(self._app, timeout)
