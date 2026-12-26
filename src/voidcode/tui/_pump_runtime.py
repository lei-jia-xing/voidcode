"""Stream, runtime lifecycle, command/live view, and gate handlers for the TUI event pump."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from voidcode.sdk._client_common import StreamEvent
from voidcode.sdk.views import ChoicesViewData, MarkdownViewData, PluginViewDescriptor, UiViewData, parse_view_data

from . import catalog
from .artifact_viewer import InteractiveArtifactViewer
from .events import (
    CancelDoneEvent,
    CommandDoneEvent,
    CommandInputReadyEvent,
    CommandPresentationEvent,
    ConfirmationEvent,
    DecisionDoneEvent,
    FormLoadEvent,
    GateAcceptedEvent,
    HealthEvent,
    InputEofEvent,
    InputEvent,
    InvokeAcceptedEvent,
    KittyReplyEvent,
    LiveInputReadyEvent,
    LiveViewsFailedEvent,
    LiveViewsLoadedEvent,
    NoticeEvent,
    ReconciledEvent,
    RunRejectedEvent,
    RunStatusEvent,
    RunWaitingEvent,
    ServerRestartEvent,
    StreamErrorEvent,
    StreamEventEvent,
    StreamHeadEvent,
)
from .formatting import command_result_rows, format_help_rows, notice_row, prefixed_rows, safe
from .gates import ApprovalRequested, ConfirmationGate, ConfirmationRequested, GateDecided
from .input_catalog import _TUI_CONTROLS
from .stream_handlers import handle_stream_event
from .views import (
    InteractiveAsk,
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveMarkdown,
    InteractiveUiOverlay,
    render_plugin_view,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp

logger = logging.getLogger(__name__)


def _handle_input(app: CoreTuiApp, frame: InputEvent, _rows: list[str]) -> None:
    app._handle_input_bytes(frame.chunk, arrived_at=frame.arrived_at)


def _handle_input_eof(app: CoreTuiApp, _frame: InputEofEvent, _rows: list[str]) -> None:
    app.running = False


def _handle_kitty(app: CoreTuiApp, frame: KittyReplyEvent, _rows: list[str]) -> None:
    app._apply_kitty_reply(frame.reply)


def _report_stream_event_error(app: CoreTuiApp, event: StreamEvent, rows: list[str], error: Exception) -> None:
    logger.warning("discarding malformed session event %s at sequence %s", event.type, event.sequence, exc_info=error)
    detail = f"sequence={event.sequence} type={event.type} error={type(error).__name__}"
    rows.extend(prefixed_rows("Error: session event:", detail, app.styles, slot="error"))


def _handle_stream_head(app: CoreTuiApp, frame: StreamHeadEvent, rows: list[str]) -> None:
    hydration = frame.frame.hydration
    if hydration is not None:
        app._apply_head_hydration(hydration, visible_count=len(frame.frame.events), rows=rows)
    if frame.frame.events or (hydration is not None and hydration.skipped_events > 0):
        app.state.welcomed_sessions.add(app.state.session_id)
    for event in frame.frame.events:
        try:
            handle_stream_event(app, event, rows)
        except Exception as exc:
            _report_stream_event_error(app, event, rows, exc)
    app._refresh_followups()
    app._refresh_live_views()


def _handle_stream_event(app: CoreTuiApp, frame: StreamEventEvent, rows: list[str]) -> None:
    app.state.welcomed_sessions.add(app.state.session_id)
    event = frame.frame.event
    try:
        handle_stream_event(app, event, rows)
    except Exception as exc:
        _report_stream_event_error(app, event, rows, exc)
    if event.type.startswith("plugin.") or event.type in {
        "core.plugin_notice",
        "core.hook_invoked",
        "core.window_projected",
        "core.continuation_started",
        "core.child_spawned",
        "core.child_yielded",
        "core.child_finished",
        "core.composition_requested",
        "core.composition_settled",
        "core.command_completed",
        "core.activation_committed",
        "core.tool_intent",
        "core.tool_completed",
        "core.tool_interrupted",
        "core.run_completed",
        "core.run_failed",
        "core.run_interrupted",
        "core.session_rewound",
    }:
        app._refresh_live_views()


def _handle_server_restart(app: CoreTuiApp, _frame: ServerRestartEvent, _rows: list[str]) -> None:
    # Watermark only: queued but uncommitted events must never be dropped.
    app.set_connection_status("Reconnecting…")
    if isinstance(app.active_overlay, InteractiveArtifactViewer):
        app.active_overlay.connection_notice = "Core restarted/reconnecting; immutable source identity retained."


def _handle_stream_error(app: CoreTuiApp, frame: StreamErrorEvent, rows: list[str]) -> None:
    rows.extend(prefixed_rows("Error: event stream:", frame.error or "Stream stopped", app.styles, slot="error"))
    if isinstance(app.active_overlay, InteractiveArtifactViewer):
        app.active_overlay.connection_notice = f"Core connection error: {frame.error or 'stream stopped'}"


def _handle_health(app: CoreTuiApp, frame: HealthEvent, _rows: list[str]) -> None:
    if frame.token.aborted:
        return
    app.state.upgrade = frame.health
    gate_open = app.pending_approval is not None or isinstance(app.active_overlay, InteractiveConfirmation)
    if frame.health.fenced:
        app.set_connection_status("Core upgrade in progress: dispatch paused")
    elif not gate_open:
        app.clear_connection_status()


def _handle_reconciled(app: CoreTuiApp, frame: ReconciledEvent, rows: list[str]) -> None:
    if frame.token.aborted:
        return
    if frame.catalog is not None:
        catalog.cache(app, frame.catalog.commands, frame.catalog.revision_id, plugins=frame.catalog.plugins)
    elif frame.failures and not app.catalog_revision:
        failure = next((item for item in frame.failures if item.stage == "catalog"), None)
        if failure is not None:
            catalog.unavailable(app, failure.detail, rows=rows)
    if frame.session_status:
        app.status_line = f"Run {frame.session_status}" if frame.session_status in ("running", "waiting") else app.status_line
    remaining = [item for item in frame.failures if not (item.stage == "catalog" and not app.catalog_revision)]
    if remaining:
        detail = "\n".join(str(item) for item in remaining)
        rows.extend(prefixed_rows("Warning: reconnect refresh:", detail, app.styles, slot="warning"))
    app._refresh_followups()
    app._refresh_live_views()
    app._runtime.maybe_submit_initial_prompt(frame)


def _handle_notice(app: CoreTuiApp, frame: NoticeEvent, rows: list[str]) -> None:
    rows.append(notice_row(frame.text, frame.tone, app.styles))


def _handle_command_done(app: CoreTuiApp, frame: CommandDoneEvent, rows: list[str]) -> None:
    app._mark_command_finished()
    fenced = app.state.upgrade is not None and app.state.upgrade.fenced
    gate_open = app.pending_approval is not None or isinstance(app.active_overlay, InteractiveConfirmation)
    if frame.status in ("ok", "error") and not fenced and not gate_open:
        app.status_line = ""
    if frame.result is not None:
        rendered_rows = command_result_rows(frame.name, frame.result, app.styles, app.terminal.content_width)
        if frame.name == "help" and frame.result.status == "ok" and frame.result.presentation is None:
            rendered_rows = format_help_rows("\n".join(rendered_rows), app.terminal.content_width)
            if isinstance(frame.result.data, Mapping) and "commands" in frame.result.data:
                controls = ["", "TUI Controls:"]
                for control in _TUI_CONTROLS:
                    controls.append(f"  /{control.usage} — {control.summary}")
                rendered_rows.extend(format_help_rows("\n".join(controls), app.terminal.content_width))
        rows.extend(rendered_rows)
    if frame.status == "ok":
        app._refresh_live_views()


def _handle_command_input_ready(app: CoreTuiApp, frame: CommandInputReadyEvent, rows: list[str]) -> None:
    if frame.token.aborted or frame.revision_id != app.catalog_revision:
        return
    app.clear_loading_status()
    if app.active_overlay is not None or app.pending_approval is not None:
        return
    if app.state.upgrade is not None and app.state.upgrade.fenced:
        return
    if frame.error:
        app.state.live_input = None
        app.state.live_refresh_at = 0.0
        rows.append(app.styles.fg("error", f"Command input unavailable: {safe(frame.error)}"))
        return
    view = frame.view
    if not isinstance(view, PluginViewDescriptor):
        return
    refresh_after_ms = frame.refresh_after_ms
    if refresh_after_ms is not None:
        action = frame.action or view.name
        if not app._mount_live_view(
            view,
            app.catalog_revision,
            name=action,
            arguments=dict(frame.arguments),
            refresh_after_ms=refresh_after_ms,
        ):
            app._close_live_input()
            rows.append(app.styles.fg("warning", f"Live view {action or 'unavailable'} returned an unsupported type; refresh paused"))
    elif not app._mount_interactive_view(view, app.catalog_revision, from_input=True):
        rows.extend(render_plugin_view(view, app.terminal.content_width, app.styles))


def _handle_live_input_ready(app: CoreTuiApp, frame: LiveInputReadyEvent, rows: list[str]) -> None:
    if frame.token.aborted:
        return
    live = app.state.live_input
    if live is None or not isinstance(app.active_overlay, (InteractiveChoices, InteractiveMarkdown, InteractiveUiOverlay)):
        return
    if live.source is not app.active_overlay:
        return
    same_action = frame.action == live.name
    same_args = dict(frame.arguments) == dict(live.arguments)
    if not (same_action and same_args):
        return
    if frame.revision_id != app.catalog_revision or frame.revision_id != live.revision:
        return
    refresh_after_ms = frame.refresh_after_ms
    cadence = live.refresh_after_ms if live.refresh_after_ms is not None else refresh_after_ms
    view = frame.view
    if frame.error or not isinstance(view, PluginViewDescriptor):
        detail = frame.error or "view unavailable"
        rows.extend(prefixed_rows("Error: live view refresh:", detail, app.styles, slot="error"))
        app.status_line = "Refresh failed · reopen to retry"
        if isinstance(cadence, int):
            app.state.live_refresh_at = time.monotonic() + cadence / 1000.0
        return
    try:
        data = parse_view_data(view.view_type, view.data)
    except Exception as exc:
        logger.warning("live view refresh returned invalid data", exc_info=True)
        rows.extend(prefixed_rows("Error: live view refresh:", f"invalid view data ({type(exc).__name__})", app.styles, slot="error"))
        app.status_line = "Refresh failed · reopen to retry"
        if isinstance(cadence, int):
            app.state.live_refresh_at = time.monotonic() + cadence / 1000.0
        return
    if view.view_type == "choices" and isinstance(app.active_overlay, InteractiveChoices):
        if not isinstance(data, ChoicesViewData):
            return
        app.active_overlay.update_view(data)
        app.active_overlay.revision_id = frame.revision_id
        app.active_overlay.title = view.title
    elif view.view_type == "markdown" and isinstance(app.active_overlay, InteractiveMarkdown):
        if not isinstance(data, MarkdownViewData):
            return
        previous_scroll = app.active_overlay.scroll
        app.active_overlay.view = data
        app.active_overlay.revision_id = frame.revision_id
        app.active_overlay.title = view.title
        app.active_overlay.selected_index = min(app.active_overlay.selected_index, max(0, len(data.actions) - 1))
        app.active_overlay.scroll = previous_scroll
    elif view.view_type == "ui" and isinstance(app.active_overlay, InteractiveUiOverlay):
        if not isinstance(data, UiViewData):
            return
        previous_scroll = app.active_overlay.scroll
        app.active_overlay.view = data
        app.active_overlay.revision_id = frame.revision_id
        app.active_overlay.title = view.title
        app.active_overlay.selected_index = min(app.active_overlay.selected_index, max(0, len(data.actions) - 1))
        app.active_overlay.scroll = previous_scroll
    else:
        rows.append(app.styles.fg("warning", f"Live view returned {view.view_type}; refresh paused until reopened"))
        app._close_live_input()
        return
    app._arm_live_input(
        name=live.name,
        arguments=live.arguments,
        revision=frame.revision_id,
        refresh_after_ms=refresh_after_ms if refresh_after_ms is not None else cadence,
        source=app.active_overlay,
    )


def _handle_command_presentation(app: CoreTuiApp, frame: CommandPresentationEvent, _rows: list[str]) -> None:
    if frame.token.aborted:
        return
    view = frame.view
    if isinstance(view, PluginViewDescriptor) and frame.revision_id == app.catalog_revision:
        if app.pending_approval is None and app.active_overlay is None:
            if frame.refresh_after_ms is not None:
                app._mount_live_view(
                    view,
                    frame.revision_id,
                    name=frame.action or view.name,
                    arguments=dict(frame.arguments),
                    refresh_after_ms=frame.refresh_after_ms,
                )
            else:
                app._mount_interactive_view(view, frame.revision_id)


def _handle_gate_accepted(app: CoreTuiApp, frame: GateAcceptedEvent, _rows: list[str]) -> None:
    app.state.in_flight.discard(frame.request_id)
    if frame.request_id:
        app._apply_gate_change(GateDecided(frame.request_id))
    app.status_line = ""


def _handle_decision_done(app: CoreTuiApp, frame: DecisionDoneEvent, _rows: list[str]) -> None:
    if frame.request_id in app.state.in_flight and frame.submitted_status_line is not None and app.status_line == frame.submitted_status_line:
        approval = app.state.overlays.approval
        active = app.active_overlay
        if (approval is not None and approval.request_id == frame.request_id) or (
            isinstance(active, (InteractiveAsk, InteractiveConfirmation)) and active.request_id == frame.request_id
        ):
            # The error notice already explains the rejection. Do not leave a
            # fake pending-operation indicator or clear a newer gate's status.
            app.status_line = ""
    app.state.in_flight.discard(frame.request_id)


def _handle_invoke_accepted(app: CoreTuiApp, frame: InvokeAcceptedEvent, _rows: list[str]) -> None:
    app.state.in_flight.discard(frame.request_id)
    overlay = app.active_overlay
    if (
        frame.request_id
        and isinstance(overlay, (InteractiveChoices, InteractiveForm, InteractiveMarkdown, InteractiveUiOverlay))
        and frame.request_id == f"invoke:{frame.action}@{frame.revision_id}"
        and overlay.revision_id == frame.revision_id
        and overlay is frame.overlay
    ):
        app._close_live_input()
        app.state.overlays.clear_active()
        app._present_queued_confirmation()


def _handle_run_status(app: CoreTuiApp, frame: RunStatusEvent, rows: list[str]) -> None:
    if frame.status in ("failed", "interrupted") and not frame.run_id:
        app._render_run_notice(frame.status, frame.error, rows)
    if frame.status in ("completed", "failed", "interrupted"):
        # The durable terminal event may have settled the run before the RPC
        # response arrived. In that case, any subsequent user notice is newer.
        if app.state.working.run_active or app.state.working.cancel_pending:
            app.status_line = ""
        app._mark_run_inactive()
        app.state.working.cancel_pending = False
    elif frame.status == "queued":
        app.set_followup_queued_status("Follow-up queued for when run yields · Esc to interrupt")
    elif frame.status in ("running", "waiting"):
        app._mark_run_active()
        app.status_line = ""


def _handle_cancel_done(app: CoreTuiApp, _frame: CancelDoneEvent, _rows: list[str]) -> None:
    # Cancellation progress is represented by this flag, not the status line.
    app.state.working.cancel_pending = False


def _handle_run_rejected(app: CoreTuiApp, frame: RunRejectedEvent, _rows: list[str]) -> None:
    app._mark_run_inactive()
    app.state.working.cancel_pending = False
    if not app.composer.value:
        app.composer.set_text(frame.prompt)
        app._restore_attachments(frame.images)


def _handle_run_waiting(app: CoreTuiApp, frame: RunWaitingEvent, _rows: list[str]) -> None:
    app._apply_gate_change(ApprovalRequested(frame.gate))


def _handle_confirmation(app: CoreTuiApp, frame: ConfirmationEvent, _rows: list[str]) -> None:
    gate = ConfirmationGate.from_request(frame.confirmation, revision_id=frame.revision_id)
    app._apply_gate_change(ConfirmationRequested(gate))


def _handle_form_load(app: CoreTuiApp, frame: FormLoadEvent, _rows: list[str]) -> None:
    form = frame.form
    if isinstance(form, InteractiveForm) and form is app.active_overlay:
        if frame.data is not None:
            form.populate_from_load_action(frame.data)
        if frame.error:
            form.load_error = frame.error


def _handle_live_views_loaded(app: CoreTuiApp, frame: LiveViewsLoadedEvent, _rows: list[str]) -> None:
    app.state.live_views_inflight = False
    app.state.live_views = tuple(view for view in frame.views if view.is_live_strip or view.is_statusline)
    app.state.live_views_error = None
    if app.state.live_views_outage_status:
        app.state.live_views_outage_status = False
        app.status_line = ""
    if app.state.live_views_dirty:
        app._refresh_live_views()
        return
    has_active_strip = any(view.is_live_strip for view in app.state.live_views)
    if app.state.working.run_active or app.state.working.active_tools or has_active_strip:
        app.state.live_views_refresh_at = time.monotonic() + 1.0
    else:
        app.state.live_views_refresh_at = 0.0


def _handle_live_views_failed(app: CoreTuiApp, frame: LiveViewsFailedEvent, rows: list[str]) -> None:
    app.state.live_views_inflight = False
    changed = app.state.live_views_error != frame.error
    app.state.live_views_error = frame.error
    app.state.live_views = ()  # never present stale child state as current
    retrying = app.state.working.run_active or bool(app.state.working.active_tools)
    if changed:
        next_action = "retrying while activity continues" if retrying else "will retry on next session activity"
        rows.extend(prefixed_rows("Warning: live views:", f"{frame.error} · {next_action}", app.styles, slot="warning"))
    app.state.live_views_outage_status = True
    app.status_line = "Live views unavailable · " + ("retrying" if retrying else "retry on next activity")
    if retrying:
        app.state.live_views_refresh_at = time.monotonic() + 2.0
    else:
        app.state.live_views_refresh_at = 0.0
