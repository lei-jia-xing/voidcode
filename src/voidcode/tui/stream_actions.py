"""Extracted CoreTuiApp behavior: stream actions.

Methods are applied to the app through RuntimeActions mixins; the facade stays in
terminal_app.py and owns composition, not these responsibilities.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from voidcode.sdk._client_frames import HeadHydration
from voidcode.sdk.tools import (
    ToolResult,
)
from voidcode.sdk.transcript import (
    TranscriptTool,
)

from . import events
from .artifact_viewer import (
    InteractiveArtifactViewer,
)
from .formatting import NoticeTone
from .rendering import run_notice_rows
from .term import TerminalKittyReply

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


class StreamActions:
    def _record_user_prompt_history(self: CoreTuiApp, prompt: str) -> None:
        self.composer._push_history(prompt)

    def _apply_head_hydration(self: CoreTuiApp, hydration: HeadHydration, *, visible_count: int, rows: list[str]) -> None:
        committed = self.state.session_cursors.get(self.state.session_id, 0)
        if hydration.through_sequence > committed:
            self.state.session_cursors[self.state.session_id] = hydration.through_sequence
        self._stream_controller.hydrate_prefix_usage(
            hydration.prefix_usage,
            latest_input_tokens=hydration.latest_input_tokens,
            latest_output_tps=hydration.latest_output_tps,
        )
        if hydration.recent_prompts and not self.composer.history:
            self.composer.load_history(hydration.recent_prompts)
        if hydration.skipped_events > 0:
            notice = (
                f"Showing recent {visible_count} events ({hydration.skipped_events} earlier events omitted from scrollback; use /trace or /export)."
            )
            rows.append(self.styles.fg("dim", notice))

    def _record_model_turn(
        self: CoreTuiApp,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cost_usd: float | None = None,
        elapsed_ms: int | None = None,
        ttft_ms: int | None = None,
    ) -> None:
        self._stream_controller.record_model_turn(
            input_tokens,
            output_tokens,
            cost_usd=cost_usd,
            elapsed_ms=elapsed_ms,
            ttft_ms=ttft_ms,
        )

    def _record_model_query(
        self: CoreTuiApp,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cost_usd: float | None = None,
    ) -> None:
        self._stream_controller.record_model_query(input_tokens, output_tokens, cost_usd=cost_usd)

    def _record_tool_artifact(self: CoreTuiApp, target: TranscriptTool | ToolResult) -> None:
        self._stream_controller.record_tool_artifact(target)

    def _mark_run_active(self: CoreTuiApp) -> None:
        self._stream_controller.mark_run_active()

    def _mark_run_inactive(self: CoreTuiApp) -> None:
        self._stream_controller.mark_run_inactive()

    def _mark_command_active(self: CoreTuiApp) -> None:
        self._stream_controller.mark_command_active()

    def _mark_command_finished(self: CoreTuiApp) -> None:
        self._stream_controller.mark_command_finished()

    def _render_run_notice(self: CoreTuiApp, status: str, detail: object, rows: list[str], *, stop_cause: object = None) -> None:
        rows.extend(run_notice_rows(status, detail, self.styles, stop_cause=stop_cause))

    def _settle_stream(self: CoreTuiApp, dispatch_id: str | None = None) -> None:
        """Drop the live buffer the committed turn replaces; the rows settle, never replay."""
        self._stream_controller.settle_stream(dispatch_id)

    def _clear_run_tools(self: CoreTuiApp, session_id: str, run_id: str | None = None) -> None:
        self._stream_controller.clear_run_tools(session_id, run_id)

    def _clear_stream(self: CoreTuiApp) -> None:
        self._stream_controller.clear_stream()

    def _close_live_input(self: CoreTuiApp) -> None:
        """Stop polling; the open overlay (if any) is the caller's to clear."""
        self.state.live_input = None
        self.state.live_refresh_at = 0.0
        self._follower.abort_live()
        self.state.overlays.clear_suspended()

    def _apply_kitty_reply(self: CoreTuiApp, reply: TerminalKittyReply) -> None:
        viewer = self.state.overlays.active
        if isinstance(viewer, InteractiveArtifactViewer) and viewer.source.sha256 == reply.sha256:
            if reply.message != "OK":
                viewer.fail_image(reply.sha256, f"Kitty {reply.operation} rejected image: {reply.message}")
            elif reply.operation == "upload":
                viewer.mark_image_uploaded(reply.sha256)
            if (
                reply.operation == "upload"
                and self._artifact_ack_deadline is not None
                and self._artifact_ack_deadline[:2] == (viewer.identity, reply.sha256)
            ):
                # The awaited acknowledgement arrived (success or failure): release the deadline.
                self._artifact_ack_deadline = None

    def _queue_notice(
        self: CoreTuiApp,
        text: str,
        *,
        tone: NoticeTone = "info",
        session_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        """Hand worker-side text to the UI thread; only the main loop commits rows."""
        self.event_queue.put(
            events.NoticeEvent(
                text=text,
                tone=tone,
                session_id=self.state.session_id if session_id is None else session_id,
                generation=self._generation if generation is None else generation,
            )
        )

    def _upgrade_pending_notice(self: CoreTuiApp, action: str, *, session_id: str, generation: int) -> None:
        """Name a fenced refusal and refresh identity so the status line shows the fence."""
        self._refresh_health_async(session_id=session_id, generation=generation)
        self._queue_notice(
            f"Core is draining for an upgrade; {action} was not dispatched",
            tone="warning",
            session_id=session_id,
            generation=generation,
        )

    def _refresh_health_async(self: CoreTuiApp, *, session_id: str | None = None, generation: int | None = None) -> None:
        """Refresh server identity/liveness off the UI thread; stale replies are dropped."""
        self._follower.refresh_health(
            self.state.session_id if session_id is None else session_id,
            self._generation if generation is None else generation,
        )

    def _reconcile_connection_async(self: CoreTuiApp) -> None:
        """ONE connection-established reconciliation path, entirely off the UI thread.

        Runs on the first frame of every (re)connected stream — announced restart
        or silent drop. Fetches health + catalog + durable session status in one
        worker round, then hands the UI thread token-tagged envelopes.
        Optional views aren't fetched here; live views refresh separately through
        admitted live-input operations. Only the newest round renders (generation alone cannot
        order overlapping replies). Never resends the prompt, never touches the
        applied cursor.
        """
        self._follower.reconcile_connection(self.state.session_id)
