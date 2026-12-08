"""Typed event pump and handlers for the inline TUI.

Workers construct ``tui.events`` frames; this module owns the one drain loop,
the session/generation guards, and the handler table. ``CoreTuiApp`` remains
the state owner; handlers call its state and rendering methods directly.
"""

from __future__ import annotations

import logging
import queue
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from voidcode.sdk.client import StreamEvent
from voidcode.sdk.views import ChoicesViewData, MarkdownViewData, PluginViewDescriptor, UiViewData, parse_view_data

from . import catalog
from .artifact_viewer import InteractiveArtifactViewer
from .events import (
    ArtifactErrorEvent,
    ArtifactEvent,
    ArtifactImageErrorEvent,
    ArtifactImageEvent,
    ArtifactImageProgressEvent,
    ArtifactOpenEvent,
    ArtifactPageEvent,
    ArtifactTransmittedEvent,
    CancelDoneEvent,
    ClipboardImageEvent,
    CommandDoneEvent,
    CommandInputReadyEvent,
    CommandPresentationEvent,
    ConfirmationEvent,
    CopySnippetsFailedEvent,
    CopySnippetsLoadedEvent,
    DecisionDoneEvent,
    FollowupFailedEvent,
    FollowupQueuedEvent,
    FollowupsLoadedEvent,
    FollowupsLoadFailedEvent,
    FollowupWithdrawFailedEvent,
    FollowupWithdrawnEvent,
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
    ModelChoicesLoadedEvent,
    ModelSwitchDoneEvent,
    NoticeEvent,
    PathCompletionEvent,
    PermissionRevokedEvent,
    PermissionsFailedEvent,
    PermissionsLoadedEvent,
    ReconciledEvent,
    RewindFilePreviewEvent,
    RewindPointsFailedEvent,
    RewindPointsLoadedEvent,
    RunRejectedEvent,
    RunStatusEvent,
    RunWaitingEvent,
    ServerRestartEvent,
    SessionCreatedEvent,
    SessionCreateFailedEvent,
    SessionRewindFailedEvent,
    SessionRewoundEvent,
    SessionsFailedEvent,
    SessionsLoadedEvent,
    StreamErrorEvent,
    StreamEventEvent,
    StreamHeadEvent,
    ThemeSavedEvent,
    TraceFailedEvent,
    TraceLoadedEvent,
    TranscriptExportedEvent,
    TranscriptExportFailedEvent,
    WakeEvent,
)
from .formatting import command_result_rows, model_segment, notice_row, prefixed_rows, safe
from .gates import ApprovalRequested, ConfirmationGate, ConfirmationRequested, GateDecided
from .stream_handlers import handle_stream_event
from .views import (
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


def drain_events(app: CoreTuiApp, timeout: float | None = None) -> int:
    """Drain typed frames; with timeout, block for the first. Returns frames dequeued."""
    rows_to_commit: list[str] = []
    processed = 0
    wait = timeout
    while True:
        try:
            frame = app.event_queue.get_nowait() if wait is None else app.event_queue.get(timeout=max(0.0, wait))
            wait = None
        except queue.Empty:
            break
        processed += 1
        if frame.generation is not None and frame.generation != app._generation:
            continue  # a worker from a previous session: never touch this UI
        if frame.session_id is not None and frame.session_id != app.session_id:
            continue  # a result for another session can never commit rows here
        if not app._stream_ready and isinstance(frame, (StreamHeadEvent, StreamEventEvent, ServerRestartEvent, StreamErrorEvent)):
            # A frame on a not-ready stream means a (re)connection was just
            # established: run the one reconciliation path. The worker rearms
            # the flag on every reconnect, so announced restarts and silent
            # drops share this code path — no per-frame re-trigger.
            app._stream_ready = True
            app._reconcile_connection_async()
        match frame:
            case WakeEvent():
                pass
            case InputEvent():
                _handle_input(app, frame, rows_to_commit)
            case InputEofEvent():
                _handle_input_eof(app, frame, rows_to_commit)
            case KittyReplyEvent():
                _handle_kitty(app, frame, rows_to_commit)
            case StreamHeadEvent():
                _handle_stream_head(app, frame, rows_to_commit)
            case StreamEventEvent():
                _handle_stream_event(app, frame, rows_to_commit)
            case ServerRestartEvent():
                _handle_server_restart(app, frame, rows_to_commit)
            case StreamErrorEvent():
                _handle_stream_error(app, frame, rows_to_commit)
            case HealthEvent():
                _handle_health(app, frame, rows_to_commit)
            case ReconciledEvent():
                _handle_reconciled(app, frame, rows_to_commit)
            case NoticeEvent():
                _handle_notice(app, frame, rows_to_commit)
            case CommandDoneEvent():
                _handle_command_done(app, frame, rows_to_commit)
            case CommandInputReadyEvent():
                _handle_command_input_ready(app, frame, rows_to_commit)
            case LiveInputReadyEvent():
                _handle_live_input_ready(app, frame, rows_to_commit)
            case CommandPresentationEvent():
                _handle_command_presentation(app, frame, rows_to_commit)
            case GateAcceptedEvent():
                _handle_gate_accepted(app, frame, rows_to_commit)
            case DecisionDoneEvent():
                _handle_decision_done(app, frame, rows_to_commit)
            case InvokeAcceptedEvent():
                _handle_invoke_accepted(app, frame, rows_to_commit)
            case PathCompletionEvent():
                app._apply_path_completion(frame, rows_to_commit)
            case RunStatusEvent():
                _handle_run_status(app, frame, rows_to_commit)
            case CancelDoneEvent():
                _handle_cancel_done(app, frame, rows_to_commit)
            case FollowupQueuedEvent():
                _handle_followup_queued(app, frame, rows_to_commit)
            case FollowupFailedEvent():
                _handle_followup_failed(app, frame, rows_to_commit)
            case ClipboardImageEvent():
                _handle_clipboard_image(app, frame, rows_to_commit)
            case FollowupsLoadedEvent():
                _handle_followups_loaded(app, frame, rows_to_commit)
            case FollowupsLoadFailedEvent():
                _handle_followups_load_failed(app, frame, rows_to_commit)
            case FollowupWithdrawnEvent():
                _handle_followup_withdrawn(app, frame, rows_to_commit)
            case FollowupWithdrawFailedEvent():
                _handle_followup_withdraw_failed(app, frame, rows_to_commit)
            case RunRejectedEvent():
                _handle_run_rejected(app, frame, rows_to_commit)
            case RunWaitingEvent():
                _handle_run_waiting(app, frame, rows_to_commit)
            case ConfirmationEvent():
                _handle_confirmation(app, frame, rows_to_commit)
            case FormLoadEvent():
                _handle_form_load(app, frame, rows_to_commit)
            case SessionsLoadedEvent():
                _handle_sessions_loaded(app, frame, rows_to_commit)
            case SessionsFailedEvent():
                _handle_sessions_failed(app, frame, rows_to_commit)
            case PermissionsLoadedEvent():
                _handle_permissions_loaded(app, frame)
            case PermissionsFailedEvent():
                _handle_permissions_failed(app, frame, rows_to_commit)
            case PermissionRevokedEvent():
                _handle_permission_revoked(app, frame, rows_to_commit)
            case SessionCreatedEvent():
                _handle_session_created(app, frame, rows_to_commit)
            case SessionCreateFailedEvent():
                _handle_session_create_failed(app, frame, rows_to_commit)
            case RewindPointsLoadedEvent():
                _handle_rewind_points_loaded(app, frame)
            case RewindFilePreviewEvent():
                _handle_rewind_file_preview(app, frame)
            case RewindPointsFailedEvent():
                _handle_rewind_points_failed(app, frame, rows_to_commit)
            case SessionRewoundEvent():
                _handle_session_rewound(app, frame, rows_to_commit)
            case SessionRewindFailedEvent():
                _handle_session_rewind_failed(app, frame, rows_to_commit)
            case LiveViewsLoadedEvent():
                _handle_live_views_loaded(app, frame, rows_to_commit)
            case LiveViewsFailedEvent():
                _handle_live_views_failed(app, frame, rows_to_commit)
            case TraceLoadedEvent():
                _handle_trace_loaded(app, frame)
            case TraceFailedEvent():
                _handle_trace_failed(app, frame, rows_to_commit)
            case CopySnippetsLoadedEvent():
                _handle_copy_snippets_loaded(app, frame)
            case CopySnippetsFailedEvent():
                _handle_copy_snippets_failed(app, frame, rows_to_commit)
            case TranscriptExportedEvent():
                _handle_transcript_exported(app, frame, rows_to_commit)
            case TranscriptExportFailedEvent():
                _handle_transcript_export_failed(app, frame, rows_to_commit)
            case ModelChoicesLoadedEvent():
                _handle_model_choices_loaded(app, frame, rows_to_commit)
            case ModelSwitchDoneEvent():
                _handle_model_switch_done(app, frame, rows_to_commit)
            case ThemeSavedEvent():
                _handle_theme_saved(app, frame, rows_to_commit)
            case ArtifactPageEvent():
                _handle_artifact_page(app, frame)
            case ArtifactErrorEvent():
                _handle_artifact_error(app, frame)
            case ArtifactOpenEvent():
                _handle_artifact_open(app, frame)
            case ArtifactImageProgressEvent():
                _handle_artifact_image_progress(app, frame)
            case ArtifactImageEvent():
                _handle_artifact_image(app, frame)
            case ArtifactImageErrorEvent():
                _handle_artifact_image_error(app, frame)
            case ArtifactTransmittedEvent():
                _handle_artifact_transmitted(app, frame)
            case _:
                raise TypeError(f"unhandled TUI frame: {type(frame).__name__}")
    if rows_to_commit:
        app.terminal.commit_rows(rows_to_commit)
    return processed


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
        app._welcomed_sessions.add(app.session_id)
    for event in frame.frame.events:
        try:
            handle_stream_event(app, event, rows)
        except Exception as exc:
            _report_stream_event_error(app, event, rows, exc)
    app._refresh_followups()
    app._refresh_live_views()


def _handle_stream_event(app: CoreTuiApp, frame: StreamEventEvent, rows: list[str]) -> None:
    app._welcomed_sessions.add(app.session_id)
    event = frame.frame.event
    try:
        handle_stream_event(app, event, rows)
    except Exception as exc:
        _report_stream_event_error(app, event, rows, exc)
    if event.type in {
        "core.child_spawned",
        "core.child_finished",
        "core.tool_intent",
        "core.tool_completed",
        "core.tool_interrupted",
        "core.run_completed",
        "core.run_failed",
        "core.run_interrupted",
    }:
        app._refresh_live_views()


def _handle_server_restart(app: CoreTuiApp, _frame: ServerRestartEvent, _rows: list[str]) -> None:
    # Watermark only: queued but uncommitted events must never be dropped.
    app.status_line = "Reconnecting…"
    if isinstance(app.active_overlay, InteractiveArtifactViewer):
        app.active_overlay.connection_notice = "Core restarted/reconnecting; immutable source identity retained."


def _handle_stream_error(app: CoreTuiApp, frame: StreamErrorEvent, rows: list[str]) -> None:
    rows.extend(prefixed_rows("Error: event stream:", frame.error or "Stream stopped", app.styles, slot="error"))
    if isinstance(app.active_overlay, InteractiveArtifactViewer):
        app.active_overlay.connection_notice = f"Core connection error: {frame.error or 'stream stopped'}"


def _handle_health(app: CoreTuiApp, frame: HealthEvent, _rows: list[str]) -> None:
    if frame.token.aborted:
        return
    app.upgrade = frame.health
    gate_open = app.pending_approval is not None or isinstance(app.active_overlay, InteractiveConfirmation)
    if frame.health.fenced:
        app.status_line = "Core upgrade in progress: dispatch paused"
    elif not gate_open:
        app.status_line = ""


def _handle_reconciled(app: CoreTuiApp, frame: ReconciledEvent, rows: list[str]) -> None:
    if frame.token.aborted:
        return
    if frame.catalog is not None:
        catalog.cache(app, frame.catalog.commands, frame.catalog.revision_id)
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


def _handle_notice(app: CoreTuiApp, frame: NoticeEvent, rows: list[str]) -> None:
    rows.append(notice_row(frame.text, frame.tone, app.styles))


def _handle_command_done(app: CoreTuiApp, frame: CommandDoneEvent, rows: list[str]) -> None:
    app._mark_command_finished()
    fenced = app.upgrade is not None and app.upgrade.fenced
    gate_open = app.pending_approval is not None or isinstance(app.active_overlay, InteractiveConfirmation)
    if frame.status in ("ok", "error") and not fenced and not gate_open:
        app.status_line = ""
    if frame.result is not None:
        rows.extend(command_result_rows(frame.name, frame.result, app.styles, app.terminal.width))
    if frame.status == "ok":
        app._refresh_live_views()


def _handle_command_input_ready(app: CoreTuiApp, frame: CommandInputReadyEvent, rows: list[str]) -> None:
    if frame.token.aborted or frame.revision_id != app.catalog_revision:
        return
    app.clear_loading_status()
    if app.active_overlay is not None or app.pending_approval is not None:
        return
    if app.upgrade is not None and app.upgrade.fenced:
        return
    if frame.error:
        app._live_input = None
        app._live_refresh_at = 0.0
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
        rows.extend(render_plugin_view(view, app.terminal.width, app.styles))


def _handle_live_input_ready(app: CoreTuiApp, frame: LiveInputReadyEvent, rows: list[str]) -> None:
    if frame.token.aborted:
        return
    live = app._live_input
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
            app._live_refresh_at = time.monotonic() + cadence / 1000.0
        return
    try:
        data = parse_view_data(view.view_type, view.data)
    except Exception as exc:
        logger.warning("live view refresh returned invalid data", exc_info=True)
        rows.extend(prefixed_rows("Error: live view refresh:", f"invalid view data ({type(exc).__name__})", app.styles, slot="error"))
        app.status_line = "Refresh failed · reopen to retry"
        if isinstance(cadence, int):
            app._live_refresh_at = time.monotonic() + cadence / 1000.0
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
            app._mount_interactive_view(view, frame.revision_id)


def _handle_gate_accepted(app: CoreTuiApp, frame: GateAcceptedEvent, _rows: list[str]) -> None:
    app._in_flight.discard(frame.request_id)
    if frame.request_id:
        app._apply_gate_change(GateDecided(frame.request_id))
    app.status_line = ""


def _handle_decision_done(app: CoreTuiApp, frame: DecisionDoneEvent, _rows: list[str]) -> None:
    app._in_flight.discard(frame.request_id)


def _handle_invoke_accepted(app: CoreTuiApp, frame: InvokeAcceptedEvent, _rows: list[str]) -> None:
    app._in_flight.discard(frame.request_id)
    overlay = app.active_overlay
    if (
        frame.request_id
        and isinstance(overlay, (InteractiveChoices, InteractiveForm, InteractiveMarkdown, InteractiveUiOverlay))
        and frame.request_id == f"invoke:{frame.action}@{frame.revision_id}"
        and overlay.revision_id == frame.revision_id
        and overlay is frame.overlay
    ):
        app._close_live_input()
        app._overlays.clear_active()
        app._present_queued_confirmation()


def _handle_run_status(app: CoreTuiApp, frame: RunStatusEvent, rows: list[str]) -> None:
    if frame.status in ("failed", "interrupted") and not frame.run_id:
        app._render_run_notice(frame.status, frame.error, rows)
    if frame.status in ("completed", "failed", "interrupted"):
        app._mark_run_inactive()
        app._cancel_pending = False
        app.status_line = ""
    elif frame.status == "queued":
        app.set_followup_queued_status("Follow-up queued for when run yields · Esc to interrupt")
    elif frame.status in ("running", "waiting"):
        app._mark_run_active()
        app.status_line = ""


def _handle_cancel_done(app: CoreTuiApp, _frame: CancelDoneEvent, _rows: list[str]) -> None:
    app._cancel_pending = False
    app.status_line = ""


def _handle_followup_queued(app: CoreTuiApp, _frame: FollowupQueuedEvent, _rows: list[str]) -> None:
    app.set_followup_queued_status("Follow-up queued for when run yields · Esc to interrupt")
    app._refresh_followups()


def _handle_clipboard_image(app: CoreTuiApp, frame: ClipboardImageEvent, rows: list[str]) -> None:
    if frame.error is not None:
        message = safe(frame.error)
        rows.append(app.styles.fg("warning", message))
        app.status_line = message
        return
    if frame.image is None:
        message = "Clipboard image unavailable: empty clipboard reply"
        rows.append(app.styles.fg("warning", message))
        app.status_line = message
        return
    if app._accept_pending_image(frame.image):
        app._announce_pending_images("Attached clipboard image")


def _handle_followup_failed(app: CoreTuiApp, frame: FollowupFailedEvent, rows: list[str]) -> None:
    if not app.composer.value.strip():
        app.composer.set_text(frame.prompt)
        app._restore_attachments(frame.images)
    rows.extend(prefixed_rows("Error: follow-up:", frame.error, app.styles, slot="error"))
    app.status_line = f"Error: {frame.error}"


def _handle_followups_loaded(app: CoreTuiApp, frame: FollowupsLoadedEvent, _rows: list[str]) -> None:
    app._queued_followups = frame.followups


def _handle_followups_load_failed(app: CoreTuiApp, frame: FollowupsLoadFailedEvent, rows: list[str]) -> None:
    rows.extend(prefixed_rows("Warning: queued follow-ups:", frame.error, app.styles, slot="warning"))
    if not app.status_line:
        app.status_line = "Warning: could not load queued follow-ups"


def _handle_followup_withdrawn(app: CoreTuiApp, frame: FollowupWithdrawnEvent, rows: list[str]) -> None:
    app._followup_withdrawing = False
    receipt = frame.receipt
    app._queued_followups = tuple(item for item in app._queued_followups if item.continuation_id != receipt.continuation_id)
    if not app.composer.value.strip():
        app.composer.set_text(receipt.prompt)
        if receipt.image_count > 0:
            app.status_line = "Recalled prompt text (attached images cannot be re-edited in composer)"
        else:
            app.status_line = "Queued follow-up recalled to composer"
        return
    rows.append(app.styles.fg("warning", f"[Queued follow-up recalled while composer held a draft]: {safe(receipt.prompt)}"))
    app.status_line = "Recalled follow-up shown in transcript (composer already has a draft)"


def _handle_followup_withdraw_failed(app: CoreTuiApp, frame: FollowupWithdrawFailedEvent, rows: list[str]) -> None:
    app._followup_withdrawing = False
    rows.extend(prefixed_rows("Error: follow-up withdrawal:", frame.error, app.styles, slot="error"))
    app.status_line = "Could not withdraw follow-up"
    app._refresh_followups()


def _handle_run_rejected(app: CoreTuiApp, frame: RunRejectedEvent, _rows: list[str]) -> None:
    app._mark_run_inactive()
    app._cancel_pending = False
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


def _handle_sessions_loaded(app: CoreTuiApp, frame: SessionsLoadedEvent, _rows: list[str]) -> None:
    app.status_line = ""
    app._present_sessions(list(frame.sessions))


def _handle_sessions_failed(app: CoreTuiApp, frame: SessionsFailedEvent, rows: list[str]) -> None:
    rows.append(app.styles.fg("error", f"Failed to list sessions: {safe(frame.error or 'unknown error')}"))


def _handle_permissions_loaded(app: CoreTuiApp, frame: PermissionsLoadedEvent) -> None:
    app.status_line = ""
    app._present_permissions(frame.rules)


def _handle_permissions_failed(app: CoreTuiApp, frame: PermissionsFailedEvent, rows: list[str]) -> None:
    app.status_line = ""
    rows.append(app.styles.fg("error", f"Failed to load permissions: {safe(frame.error or 'unknown error')}"))


def _handle_trace_loaded(app: CoreTuiApp, frame: TraceLoadedEvent) -> None:
    app.clear_loading_status()
    app._present_trace(frame.report)


def _handle_trace_failed(app: CoreTuiApp, frame: TraceFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to load trace: {safe(frame.error or 'unknown error')}"))


def _handle_copy_snippets_loaded(app: CoreTuiApp, frame: CopySnippetsLoadedEvent) -> None:
    app.clear_loading_status()
    app._present_copy_picker(frame.snippets)


def _handle_copy_snippets_failed(app: CoreTuiApp, frame: CopySnippetsFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to load copyable snippets: {safe(frame.error or 'unknown error')}"))


def _handle_transcript_exported(app: CoreTuiApp, frame: TranscriptExportedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(
        app.styles.fg(
            "success",
            f"Exported {frame.entries_count} entries ({frame.byte_len:,} bytes, {safe(frame.fmt)}) -> {safe(frame.path)}",
        )
    )


def _handle_transcript_export_failed(app: CoreTuiApp, frame: TranscriptExportFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to export transcript: {safe(frame.error or 'unknown error')}"))


def _handle_permission_revoked(app: CoreTuiApp, frame: PermissionRevokedEvent, rows: list[str]) -> None:
    if frame.error:
        app.status_line = ""
        rows.append(app.styles.fg("error", f"Failed to revoke approval rule {safe(frame.rule_id)}: {safe(frame.error)}"))
        return
    if frame.revoked:
        app.status_line = "Approval rule revoked"
        rows.append(app.styles.fg("success", f"[Approval rule revoked: {safe(frame.rule_id)}]"))
        return
    app.status_line = ""
    rows.append(app.styles.fg("warning", f"Approval rule not found or already revoked: {safe(frame.rule_id)}"))


def _handle_session_created(app: CoreTuiApp, frame: SessionCreatedEvent, rows: list[str]) -> None:
    if frame.new_session_id:
        app.status_line = ""
        app._switch_session(frame.new_session_id)
    else:
        rows.append(app.styles.fg("error", "Failed to create session: empty session id"))


def _handle_session_create_failed(app: CoreTuiApp, frame: SessionCreateFailedEvent, rows: list[str]) -> None:
    rows.append(app.styles.fg("error", f"Failed to create session: {safe(frame.error or 'unknown error')}"))


def _handle_rewind_points_loaded(app: CoreTuiApp, frame: RewindPointsLoadedEvent) -> None:
    app.clear_loading_status()
    app._present_rewind_picker(frame.points, turn_index=frame.turn_index)


def _handle_rewind_file_preview(app: CoreTuiApp, frame: RewindFilePreviewEvent) -> None:
    app.clear_loading_status()
    app._present_rewind_file_preview(frame)


def _handle_rewind_points_failed(app: CoreTuiApp, frame: RewindPointsFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to load rewind points: {safe(frame.error or 'unknown error')}"))


def _handle_session_rewound(app: CoreTuiApp, frame: SessionRewoundEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    receipt = frame.receipt
    app._switch_session(receipt.session.session_id)
    if receipt.restored_prompt is not None and not app.composer.value:
        app.composer.set_text(receipt.restored_prompt)
    if receipt.restored_images:
        app._restore_attachments(receipt.restored_images)
    app.status_line = f"Rewound to {receipt.session.session_id[:8]}"
    dst = safe(receipt.session.session_id[:8])
    src = safe(receipt.source_session_id[:8])
    rows.append(app.styles.fg("dim", f"Switched to rewound session {dst} (from {src}; kept {receipt.through_sequence} events)"))
    if receipt.effects is not None:
        eff = receipt.effects
        if eff.forked_children:
            forked_desc = ", ".join(f"{safe(c.logical_child_id[:8])}@seq{c.through_sequence}" for c in eff.forked_children[:4])
            if len(eff.forked_children) > 4:
                forked_desc += f" (+{len(eff.forked_children) - 4})"
            rows.append(app.styles.fg("dim", f"Cascaded child forks ({len(eff.forked_children)}): {forked_desc}"))
        if eff.pruned_children:
            rows.append(app.styles.fg("dim", f"Pruned post-cut children: {len(eff.pruned_children)}"))
        if eff.cancelled_children or eff.cancelled_processes:
            rows.append(
                app.styles.fg(
                    "warning",
                    f"Cancelled active work: {len(eff.cancelled_children)} child(ren), {len(eff.cancelled_processes)} process(es)",
                )
            )
        if eff.state_actions:
            owners = ", ".join(dict.fromkeys(safe(a.owner) for a in eff.state_actions))
            rows.append(app.styles.fg("dim", f"Restored plugin states: {owners}"))
        if eff.irreversible_effects and frame.file_restore is None:
            names = ", ".join(dict.fromkeys(safe(e.tool_name) for e in eff.irreversible_effects))
            rows.append(app.styles.fg("warning", f"External side-effect boundary after cut: {names}"))
    if frame.file_restore is not None:
        restored = frame.file_restore.get("restored")
        deleted = frame.file_restore.get("deleted")
        conflicts = frame.file_restore.get("skipped_conflicts")
        uncaptured = frame.file_restore.get("uncaptured")
        ext = frame.file_restore.get("external_warnings")
        restored_n = len(restored) if isinstance(restored, (list, tuple)) else 0
        deleted_n = len(deleted) if isinstance(deleted, (list, tuple)) else 0
        rows.append(app.styles.fg("dim", f"Workspace files undone: restored {restored_n}, deleted {deleted_n}"))
        if isinstance(conflicts, (list, tuple)) and conflicts:
            rows.append(
                app.styles.fg("warning", f"Skipped {len(conflicts)} externally modified file(s): {', '.join(safe(c) for c in conflicts[:5])}")
            )
        if isinstance(uncaptured, (list, tuple)) and uncaptured:
            rows.append(app.styles.fg("warning", f"Uncaptured file(s) not restored: {', '.join(safe(u) for u in uncaptured[:5])}"))
        if isinstance(ext, (list, tuple)) and ext:
            ext_names = ", ".join(safe(item.get("tool_name")) for item in ext if isinstance(item, Mapping))
            if ext_names:
                rows.append(app.styles.fg("warning", f"External side-effect boundary: {ext_names} ran after this cut; check manually."))
    elif frame.file_restore_error:
        rows.append(app.styles.fg("warning", f"Session rewound, but workspace file restore failed: {safe(frame.file_restore_error)}"))


def _handle_session_rewind_failed(app: CoreTuiApp, frame: SessionRewindFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to rewind session: {safe(frame.error or 'unknown error')}"))


def _handle_live_views_loaded(app: CoreTuiApp, frame: LiveViewsLoadedEvent, _rows: list[str]) -> None:
    app._live_views_inflight = False
    app._live_views = tuple(view for view in frame.views if view.live or view.placement == "statusline")
    app._live_views_error = None
    if app._live_views_outage_status:
        app._live_views_outage_status = False
        app.status_line = ""
    if app._run_active or app._active_tools or app._live_views:
        app._live_views_refresh_at = time.monotonic() + 1.0
    else:
        app._live_views_refresh_at = 0.0


def _handle_live_views_failed(app: CoreTuiApp, frame: LiveViewsFailedEvent, rows: list[str]) -> None:
    app._live_views_inflight = False
    changed = app._live_views_error != frame.error
    app._live_views_error = frame.error
    app._live_views = ()  # never present stale child state as current
    retrying = app._run_active or bool(app._active_tools)
    if changed:
        next_action = "retrying while activity continues" if retrying else "will retry on next session activity"
        rows.extend(prefixed_rows("Warning: live views:", f"{frame.error} · {next_action}", app.styles, slot="warning"))
    app._live_views_outage_status = True
    app.status_line = "Live views unavailable · " + ("retrying" if retrying else "retry on next activity")
    if retrying:
        app._live_views_refresh_at = time.monotonic() + 2.0
    else:
        app._live_views_refresh_at = 0.0


def _handle_model_choices_loaded(app: CoreTuiApp, frame: ModelChoicesLoadedEvent, rows: list[str]) -> None:
    if frame.picker is not app.active_overlay:
        return
    if frame.error is None and frame.models:
        current = model_segment(app.upgrade.model if app.upgrade is not None else None)
        frame.picker.populate(frame.models, current=current)
        return
    if frame.error is not None:
        rows.extend(prefixed_rows("Cannot load model catalog:", frame.error, app.styles, slot="error"))
    else:
        rows.append(app.styles.fg("warning", "No shipped models for configured providers. Use /model <provider/model> for a custom model."))
    app._overlays.clear_active()
    app._present_queued_confirmation()


def _handle_model_switch_done(app: CoreTuiApp, frame: ModelSwitchDoneEvent, rows: list[str]) -> None:
    if frame.ok:
        rows.append(app.styles.fg("success", f"[Model switched: revision {safe(frame.revision)} admitted]"))
        app._refresh_health_async()
        return
    if app.upgrade is None or not app.upgrade.fenced:
        app.status_line = ""
    label = "Config rewrite refused" if frame.stage == "config" else "Model switch failed"
    rows.append(app.styles.fg("error", f"{label}: {safe(frame.error or 'unknown error')}"))


def _handle_theme_saved(app: CoreTuiApp, frame: ThemeSavedEvent, rows: list[str]) -> None:
    if frame.ok:
        rows.append(app.styles.fg("success", f"[Theme saved: {safe(frame.theme)}]"))
        return
    rows.extend(prefixed_rows("Warning: theme save:", frame.error or "could not write voidcode.toml", app.styles, slot="warning"))
    app.status_line = f"Theme {safe(frame.theme)} active for session (save failed)"


def _artifact_viewer(app: CoreTuiApp, frame: ArtifactEvent) -> InteractiveArtifactViewer | None:
    viewer = app.active_overlay
    if isinstance(viewer, InteractiveArtifactViewer) and frame.viewer == viewer.identity:
        return viewer
    return None


def _handle_artifact_page(app: CoreTuiApp, frame: ArtifactPageEvent) -> None:
    viewer = _artifact_viewer(app, frame)
    if viewer is not None and viewer.accept_page(frame.request_id, frame.page) and viewer.page is not None:
        app._load_artifact_image(viewer)


def _handle_artifact_error(app: CoreTuiApp, frame: ArtifactErrorEvent) -> None:
    viewer = _artifact_viewer(app, frame)
    if viewer is not None:
        viewer.reject_page(frame.request_id, frame.error or "artifact page request failed")


def _handle_artifact_open(app: CoreTuiApp, frame: ArtifactOpenEvent) -> None:
    viewer = _artifact_viewer(app, frame)
    if viewer is not None:
        viewer.finish_open(frame.request_id, frame.message or "external open failed")


def _image_viewer(
    app: CoreTuiApp,
    frame: ArtifactImageProgressEvent | ArtifactImageEvent | ArtifactImageErrorEvent | ArtifactTransmittedEvent,
) -> InteractiveArtifactViewer | None:
    viewer = _artifact_viewer(app, frame)
    if viewer is None or frame.request_id != viewer.image_request_id or frame.sha256 != viewer.source.sha256:
        return None
    return viewer


def _handle_artifact_image_progress(app: CoreTuiApp, frame: ArtifactImageProgressEvent) -> None:
    viewer = _image_viewer(app, frame)
    if viewer is not None:
        viewer.update_image_progress(frame.request_id, frame.sha256, frame.received)


def _handle_artifact_image(app: CoreTuiApp, frame: ArtifactImageEvent) -> None:
    viewer = _image_viewer(app, frame)
    if viewer is not None:
        viewer.accept_image(frame.request_id, frame.sha256, frame.data)
        cached = app.terminal.cached_kitty_image(frame.sha256)
        if cached is not None:
            viewer.mark_image_cached(frame.sha256, cached)


def _handle_artifact_image_error(app: CoreTuiApp, frame: ArtifactImageErrorEvent) -> None:
    viewer = _image_viewer(app, frame)
    if viewer is not None:
        viewer.fail_image(frame.sha256, frame.error or "image load failed")


def _handle_artifact_transmitted(app: CoreTuiApp, frame: ArtifactTransmittedEvent) -> None:
    viewer = _image_viewer(app, frame)
    if viewer is not None and viewer.image_status == "transferring":
        app._artifact_ack_deadline = (viewer.identity, frame.sha256, time.monotonic() + 5.0)
