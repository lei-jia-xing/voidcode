"""Focused single-responsibility TUI controllers over explicit ``TuiState``."""

from __future__ import annotations

import time
from collections.abc import Mapping

from voidcode.projections.model_usage import compute_output_tps
from voidcode.sdk import ui
from voidcode.sdk.command_help import command_label
from voidcode.sdk.commands import CommandDescriptor, SlashEntry
from voidcode.sdk.services import SessionUsageReport
from voidcode.sdk.tools import ToolResult
from voidcode.sdk.transcript import TranscriptTool

from .artifact_viewer import artifact_sources
from .composer import editor_hotkeys
from .formatting import StatusLineKind
from .gates import GateState
from .tui_state import TuiState
from .view_renderers import render_thinking

#: Bound formatting work per live reasoning frame; the committed result stays complete.
_LIVE_REASONING_PREVIEW_CHARS = 4096

#: Friendly labels for built-in client key actions displayed in /hotkeys.
_CLIENT_ACTION_LABELS: Mapping[str, str] = {
    "artifacts.open": "Inspect latest tool artifacts",
    "composer.edit": "Edit composer draft in $EDITOR",
    "copy.picker": "Browse and copy code, diff, or reply",
    "followup.withdraw": "Recall last queued or cancelled follow-up",
    "image.attach_path": "Attach image by file path",
    "image.attach_clipboard": "Paste image from clipboard",
    "image.remove_last": "Remove last pending image",
    "live_view.open": "Open active live view",
    "palette.open": "Open fuzzy command palette (M-x)",
    "theme.picker": "Open theme picker",
    "thinking.toggle": "Toggle expanded reasoning blocks",
}


class StreamController:
    """Owns live stream text/reasoning buffers, Markdown caching, and active-tool tracking."""

    def __init__(self, state: TuiState) -> None:
        self._state = state

    def _accumulate_cost(self, cost_usd: float | None) -> None:
        if cost_usd is None:
            self._state.has_unknown_cost = True
            return
        previous = self._state.cumulative_cost_usd
        self._state.cumulative_cost_usd = cost_usd if previous is None else (previous + cost_usd)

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
        if input_tokens is not None:
            self._state.latest_input_tokens = input_tokens
            self._state.latest_cache_read_tokens = cache_read_tokens
            self._state.cumulative_input_tokens += input_tokens
        else:
            self._state.latest_input_tokens = None
            self._state.latest_cache_read_tokens = None
        if output_tokens is not None:
            self._state.cumulative_output_tokens += output_tokens
        self._accumulate_cost(cost_usd)
        self._state.latest_output_tps = compute_output_tps(
            output_tokens,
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
        """Record standalone model query totals without overwriting main context-window or decode-speed gauges."""
        if input_tokens is not None:
            self._state.cumulative_input_tokens += input_tokens
        if output_tokens is not None:
            self._state.cumulative_output_tokens += output_tokens
        self._accumulate_cost(cost_usd)

    def hydrate_prefix_usage(
        self,
        report: SessionUsageReport | None,
        *,
        latest_input_tokens: int | None = None,
        latest_cache_read_tokens: int | None = None,
        latest_output_tps: float | None = None,
    ) -> None:
        """Hydrate cumulative and latest-turn gauges cleanly from pre-tail core usage totals."""
        if report is not None:
            self._state.cumulative_input_tokens = report.input_tokens or 0
            self._state.cumulative_output_tokens = report.output_tokens or 0
            if report.total_cost_usd is not None:
                self._state.cumulative_cost_usd = report.total_cost_usd
                self._state.has_unknown_cost = False
            elif report.turn_count > 0:
                self._state.cumulative_cost_usd = None
                self._state.has_unknown_cost = True
            else:
                self._state.cumulative_cost_usd = None
                self._state.has_unknown_cost = False
        if latest_input_tokens is not None:
            self._state.latest_input_tokens = latest_input_tokens
            self._state.latest_cache_read_tokens = latest_cache_read_tokens
        if latest_output_tps is not None:
            self._state.latest_output_tps = latest_output_tps

    def record_tool_artifact(self, target: TranscriptTool | ToolResult) -> None:
        if isinstance(target, TranscriptTool):
            tool_name = target.call.tool_name or "tool"
            result = target.result
        else:
            tool_name = target.tool_name or "tool"
            result = target
        sources = artifact_sources(result)
        if sources:
            entry = (tool_name, sources)
            self._state.latest_tool_artifacts = entry
            history = self._state.tool_artifact_history
            if not history or history[-1] != entry:
                history.append(entry)
                if len(history) > 64:
                    del history[: len(history) - 64]

    def mark_run_active(self) -> None:
        working = self._state.working
        if not working.run_active or working.run_started_at is None:
            working.run_started_at = time.monotonic()
        working.run_active = True

    def mark_run_inactive(self) -> None:
        working = self._state.working
        working.run_active = False
        if not working.active_tools:
            working.run_started_at = None

    def mark_command_active(self) -> None:
        self._state.working.commands_in_flight += 1

    def mark_command_finished(self) -> None:
        working = self._state.working
        working.commands_in_flight = max(0, working.commands_in_flight - 1)
        if not working.commands_in_flight and not working.run_active:
            working.cancel_pending = False

    def settle_stream(self, dispatch_id: str | None = None) -> None:
        working = self._state.working
        if dispatch_id:
            working.stream_buffers.pop(dispatch_id, None)
            working.stream_reasoning.pop(dispatch_id, None)
            if working.stream_dispatch == dispatch_id:
                working.stream_dispatch = None
                working.markdown_cache.reset()
        else:
            working.stream_buffers.clear()
            working.stream_reasoning.clear()
            working.stream_dispatch = None
            working.markdown_cache.reset()

    def clear_stream(self) -> None:
        self.settle_stream(None)
        working = self._state.working
        if not working.active_tools:
            self.mark_run_inactive()
        working.cancel_pending = False
        self._state.status_line = ""
        self._state.status_line_kind = StatusLineKind.NOTICE

    def clear_run_tools(self, session_id: str, run_id: str | None = None) -> None:
        tools = self._state.working.active_tools
        to_remove = [
            inv_id
            for inv_id, tool in tools.items()
            if tool.session_id == session_id and (run_id is None or tool.run_id is None or tool.run_id == run_id)
        ]
        for inv_id in to_remove:
            tools.pop(inv_id, None)

    def live_stream_rows(self, width: int, styles) -> list[str]:
        working = self._state.working
        dispatch = working.stream_dispatch
        if dispatch is None:
            return []
        reasoning_text = "".join(working.stream_reasoning.get(dispatch, []))
        text = "".join(working.stream_buffers.get(dispatch, []))
        if not text and not reasoning_text:
            return []
        rows: list[str] = []
        if reasoning_text:
            rows.append(styles.fg("dim", f"Thinking… ({len(reasoning_text)} chars)"))
            if self._state.thinking_expanded:
                preview = reasoning_text[-_LIVE_REASONING_PREVIEW_CHARS:]
                if len(preview) < len(reasoning_text):
                    preview = "…\n" + preview
                rows.extend(render_thinking(preview, width, styles, collapsed=False))
        if text:
            rows.extend(working.markdown_cache.render(dispatch, text, width, styles))
        return rows


class SessionController:
    """Resets session-scoped TUI state cleanly when switching sessions."""

    def __init__(self, state: TuiState, stream: StreamController) -> None:
        self._state = state
        self._stream = stream

    def reset_for_switch(self, new_session_id: str, *, current_history: tuple[str, ...]) -> tuple[str, ...]:
        if self._state.session_id:
            self._state.session_histories[self._state.session_id] = current_history
        self._state.session_id = new_session_id
        self._state.live_input = None
        self._state.live_refresh_at = 0.0
        self._state.overlays.reset_session()
        self._state.pending_images.clear()
        self._state.attachment_path = None
        self._state.gates = GateState()
        self._state.working.active_tools.clear()
        self._state.working.queued_followups = ()
        self._state.working.followup_withdrawing = False
        self._state.live_views = ()
        self._state.live_views_error = None
        self._state.live_views_outage_status = False
        self._state.live_views_inflight = False
        self._state.live_views_refresh_at = 0.0
        self._state.working.commands_in_flight = 0
        self._stream.clear_stream()
        self._state.latest_input_tokens = None
        self._state.latest_cache_read_tokens = None
        self._state.cumulative_input_tokens = 0
        self._state.cumulative_output_tokens = 0
        self._state.cumulative_cost_usd = None
        self._state.has_unknown_cost = False
        self._state.latest_output_tps = None
        self._state.latest_tool_artifacts = None
        self._state.tool_artifact_history.clear()
        self._state.working.stream_ready = False
        return self._state.session_histories.get(new_session_id, ())


def build_hotkeys_view(
    *,
    client_bindings: Mapping[str, str],
    shortcut_bindings: Mapping[str, CommandDescriptor],
    shortcut_conflicts: Mapping[str, tuple[str, ...]],
    unknown_overrides: Mapping[str, str] | None = None,
) -> ui.UiViewData:
    """Build declarative UI overlay documenting active composer, client, and catalog shortcuts."""
    editor_rows = editor_hotkeys(set(client_bindings) | set(shortcut_bindings) | set(shortcut_conflicts))
    client_rows = tuple(
        (chord, _CLIENT_ACTION_LABELS.get(action, action)) for chord, action in sorted(client_bindings.items(), key=lambda item: item[0])
    )
    catalog_rows = tuple(
        (
            chord,
            f"{command_label(descriptor) if isinstance(descriptor.entry, SlashEntry) else descriptor.name} — {descriptor.description}",
        )
        for chord, descriptor in sorted(shortcut_bindings.items(), key=lambda item: item[0])
    )

    nodes: list[ui.UiNode] = [
        ui.text("Active bindings including [tui.keys] overrides.", highlight="dim"),
    ]
    if client_rows:
        nodes.append(ui.divider("Client Shortcuts"))
        nodes.append(ui.table(("Chord", "Action"), client_rows))
    if catalog_rows:
        nodes.append(ui.divider("Plugin & Catalog Chords"))
        nodes.append(ui.table(("Chord", "Command"), catalog_rows))
    if shortcut_conflicts:
        conflict_rows = tuple(
            (chord, f"Conflict: {', '.join(f'/{c.replace(chr(46), chr(32))}' for c in names)}") for chord, names in sorted(shortcut_conflicts.items())
        )
        nodes.append(ui.divider("Unbound Conflicts"))
        nodes.append(ui.table(("Chord", "Claimants"), conflict_rows))
    if unknown_overrides:
        bad_rows = tuple((chord, f"Unknown target: {target}") for chord, target in sorted(unknown_overrides.items()))
        nodes.append(ui.divider("Unmatched [tui.keys] Overrides"))
        nodes.append(ui.table(("Chord", "Target"), bad_rows))
    nodes.append(ui.divider("Editor & Overlay Navigation"))
    nodes.append(ui.table(("Chord", "Action"), (*editor_rows, ("j / k / g / G", "Scroll open Markdown or UI overlays"))))
    nodes.append(ui.row(ui.key_hint("j/k", "Scroll"), ui.key_hint("esc", "Close"), gap=2))
    return ui.UiViewData(root=ui.col(*nodes))
