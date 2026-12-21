"""Stream state, hydration, and notice-queuing collaborator for ``CoreTuiApp``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from voidcode.sdk._client_frames import HeadHydration
from voidcode.sdk.tools import ToolResult
from voidcode.sdk.transcript import TranscriptTool

from . import events
from .artifact_viewer import InteractiveArtifactViewer
from .formatting import NoticeTone
from .rendering import run_notice_rows
from .term import TerminalKittyReply

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


class StreamCoordinator:
    """Coordinate stream telemetry, hydration, live-input teardown, and async health reconciliation."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app

    def record_user_prompt_history(self, prompt: str) -> None:
        self._app.composer._push_history(prompt)

    def apply_head_hydration(self, hydration: HeadHydration, *, visible_count: int, rows: list[str]) -> None:
        app = self._app
        committed = app.state.session_cursors.get(app.state.session_id, 0)
        if hydration.through_sequence > committed:
            app.state.session_cursors[app.state.session_id] = hydration.through_sequence
        app._stream_controller.hydrate_prefix_usage(
            hydration.prefix_usage,
            latest_input_tokens=hydration.latest_input_tokens,
            latest_cache_read_tokens=hydration.latest_cache_read_tokens,
            latest_output_tps=hydration.latest_output_tps,
        )
        if hydration.recent_prompts and not app.composer.history:
            app.composer.load_history(hydration.recent_prompts)
        if hydration.skipped_events > 0:
            notice = (
                f"Showing recent {visible_count} events ({hydration.skipped_events} earlier events omitted from scrollback; use /trace or /export)."
            )
            rows.append(app.styles.fg("dim", notice))

    def record_model_turn(
        self,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cache_read_tokens: int | None = None,
        cost_usd: float | None = None,
        elapsed_ms: int | None = None,
        ttft_ms: int | None = None,
    ) -> None:
        self._app._stream_controller.record_model_turn(
            input_tokens,
            output_tokens,
            cache_read_tokens=cache_read_tokens,
            cost_usd=cost_usd,
            elapsed_ms=elapsed_ms,
            ttft_ms=ttft_ms,
        )

    def record_model_query(
        self,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cost_usd: float | None = None,
    ) -> None:
        self._app._stream_controller.record_model_query(input_tokens, output_tokens, cost_usd=cost_usd)

    def record_tool_artifact(self, target: TranscriptTool | ToolResult) -> None:
        self._app._stream_controller.record_tool_artifact(target)

    def mark_run_active(self) -> None:
        self._app._stream_controller.mark_run_active()

    def mark_run_inactive(self) -> None:
        self._app._stream_controller.mark_run_inactive()

    def mark_command_active(self) -> None:
        self._app._stream_controller.mark_command_active()

    def mark_command_finished(self) -> None:
        self._app._stream_controller.mark_command_finished()

    def render_run_notice(self, status: str, detail: object, rows: list[str], *, stop_cause: object = None) -> None:
        rows.extend(run_notice_rows(status, detail, self._app.styles, stop_cause=stop_cause))

    def settle_stream(self, dispatch_id: str | None = None) -> None:
        """Drop the live buffer the committed turn replaces; the rows settle, never replay."""
        self._app._stream_controller.settle_stream(dispatch_id)

    def clear_run_tools(self, session_id: str, run_id: str | None = None) -> None:
        self._app._stream_controller.clear_run_tools(session_id, run_id)

    def clear_stream(self) -> None:
        self._app._stream_controller.clear_stream()

    def close_live_input(self) -> None:
        """Stop polling; the open overlay (if any) is the caller's to clear."""
        app = self._app
        app.state.live_input = None
        app.state.live_refresh_at = 0.0
        app._follower.abort_live()
        app.state.overlays.clear_suspended()

    def apply_kitty_reply(self, reply: TerminalKittyReply) -> None:
        app = self._app
        viewer = app.state.overlays.active
        if isinstance(viewer, InteractiveArtifactViewer) and viewer.source.sha256 == reply.sha256:
            if reply.message != "OK":
                viewer.fail_image(reply.sha256, f"Kitty {reply.operation} rejected image: {reply.message}")
            elif reply.operation == "upload":
                viewer.mark_image_uploaded(reply.sha256)
            if (
                reply.operation == "upload"
                and app._artifact_ack_deadline is not None
                and app._artifact_ack_deadline[:2] == (viewer.identity, reply.sha256)
            ):
                # The awaited acknowledgement arrived (success or failure): release the deadline.
                app._artifact_ack_deadline = None

    def queue_notice(
        self,
        text: str,
        *,
        tone: NoticeTone = "info",
        session_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        """Hand worker-side text to the UI thread; only the main loop commits rows."""
        app = self._app
        app.event_queue.put(
            events.NoticeEvent(
                text=text,
                tone=tone,
                session_id=app.state.session_id if session_id is None else session_id,
                generation=app._generation if generation is None else generation,
            )
        )

    def upgrade_pending_notice(self, action: str, *, session_id: str, generation: int) -> None:
        """Name a fenced refusal and refresh identity so the status line shows the fence."""
        self.refresh_health_async(session_id=session_id, generation=generation)
        self.queue_notice(
            f"Core is draining for an upgrade; {action} was not dispatched",
            tone="warning",
            session_id=session_id,
            generation=generation,
        )

    def refresh_health_async(self, *, session_id: str | None = None, generation: int | None = None) -> None:
        """Refresh server identity/liveness off the UI thread; stale replies are dropped."""
        app = self._app
        app._follower.refresh_health(
            app.state.session_id if session_id is None else session_id,
            app._generation if generation is None else generation,
        )

    def reconcile_connection_async(self) -> None:
        """ONE connection-established reconciliation path, entirely off the UI thread.

        Runs on the first frame of every (re)connected stream — announced restart
        or silent drop. Fetches health + catalog + durable session status in one
        worker round, then hands the UI thread token-tagged envelopes.
        Optional views aren't fetched here; live views refresh separately through
        admitted live-input operations. Only the newest round renders (generation alone cannot
        order overlapping replies). Never resends the prompt, never touches the
        applied cursor.
        """
        app = self._app
        app._follower.reconcile_connection(app.state.session_id)
