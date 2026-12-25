"""Typed event pump and router for the inline TUI.

Workers construct ``tui.events`` frames; this module owns the one drain loop
and session/generation guards while specialized handler modules in
``_pump_runtime`` and ``_pump_session`` apply effects to ``CoreTuiApp``.
"""

from __future__ import annotations

import queue
from typing import TYPE_CHECKING

from ._pump_runtime import (  # noqa: F401
    _handle_cancel_done,
    _handle_command_done,
    _handle_command_input_ready,
    _handle_command_presentation,
    _handle_confirmation,
    _handle_decision_done,
    _handle_form_load,
    _handle_gate_accepted,
    _handle_health,
    _handle_input,
    _handle_input_eof,
    _handle_invoke_accepted,
    _handle_kitty,
    _handle_live_input_ready,
    _handle_live_views_failed,
    _handle_live_views_loaded,
    _handle_notice,
    _handle_reconciled,
    _handle_run_rejected,
    _handle_run_status,
    _handle_run_waiting,
    _handle_server_restart,
    _handle_stream_error,
    _handle_stream_event,
    _handle_stream_head,
    _report_stream_event_error,
)
from ._pump_session import (  # noqa: F401
    _artifact_viewer,
    _handle_artifact_error,
    _handle_artifact_image,
    _handle_artifact_image_error,
    _handle_artifact_image_progress,
    _handle_artifact_open,
    _handle_artifact_page,
    _handle_artifact_transmitted,
    _handle_cancelled_followup_recalled,
    _handle_clipboard_image,
    _handle_copy_snippets_failed,
    _handle_copy_snippets_loaded,
    _handle_followup_failed,
    _handle_followup_queued,
    _handle_followup_withdraw_failed,
    _handle_followup_withdrawn,
    _handle_followups_load_failed,
    _handle_followups_loaded,
    _handle_model_choices_loaded,
    _handle_model_switch_done,
    _handle_permission_revoked,
    _handle_permissions_failed,
    _handle_permissions_loaded,
    _handle_rewind_file_preview,
    _handle_rewind_points_failed,
    _handle_rewind_points_loaded,
    _handle_session_create_failed,
    _handle_session_created,
    _handle_session_rewind_failed,
    _handle_session_rewound,
    _handle_sessions_failed,
    _handle_sessions_loaded,
    _handle_theme_saved,
    _handle_thinking_blocks_failed,
    _handle_thinking_blocks_loaded,
    _handle_trace_failed,
    _handle_trace_loaded,
    _handle_transcript_export_failed,
    _handle_transcript_exported,
    _image_viewer,
)
from .events import (
    ArtifactErrorEvent,
    ArtifactImageErrorEvent,
    ArtifactImageEvent,
    ArtifactImageProgressEvent,
    ArtifactOpenEvent,
    ArtifactPageEvent,
    ArtifactTransmittedEvent,
    CancelDoneEvent,
    CancelledFollowupRecallEvent,
    ClipboardImageEvent,
    CommandDoneEvent,
    CommandInputReadyEvent,
    CommandPresentationEvent,
    CompletionEvent,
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
    PermissionRevokedEvent,
    PermissionsFailedEvent,
    PermissionsLoadedEvent,
    ReconciledEvent,
    ResourcePreviewEvent,
    ResultOutputLoadedEvent,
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
    SessionTargetCheckedEvent,
    StreamErrorEvent,
    StreamEventEvent,
    StreamHeadEvent,
    ThemeSavedEvent,
    ThinkingBlocksFailedEvent,
    ThinkingBlocksLoadedEvent,
    TraceFailedEvent,
    TraceLoadedEvent,
    TranscriptExportedEvent,
    TranscriptExportFailedEvent,
    ViewsInspectLoadedEvent,
    WakeEvent,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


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
        if frame.session_id is not None and frame.session_id != app.state.session_id:
            continue  # a result for another session can never commit rows here
        if not app.state.working.stream_ready and isinstance(frame, (StreamHeadEvent, StreamEventEvent, ServerRestartEvent, StreamErrorEvent)):
            # A frame on a not-ready stream means a (re)connection was just
            # established: run the one reconciliation path. The worker rearms
            # the flag on every reconnect, so announced restarts and silent
            # drops share this code path — no per-frame re-trigger.
            app.state.working.stream_ready = True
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
            case CompletionEvent():
                app._completion.apply(
                    frame,
                    rows_to_commit,
                    catalog_revision=app.catalog_revision,
                    session_id=app.state.session_id,
                    generation=app._generation,
                )
            case ResourcePreviewEvent():
                app._completion.apply_preview(frame, session_id=app.state.session_id, generation=app._generation)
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
            case CancelledFollowupRecallEvent():
                _handle_cancelled_followup_recalled(app, frame, rows_to_commit)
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
            case SessionTargetCheckedEvent():
                app._sessions.finish_switch(frame, rows_to_commit)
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
            case ViewsInspectLoadedEvent():
                app.clear_loading_status()
                if frame.error:
                    rows_to_commit.append(app.styles.fg("error", f"Views unavailable: {frame.error}"))
                else:
                    app._present_views(frame.views, target=frame.target)
            case TraceLoadedEvent():
                _handle_trace_loaded(app, frame)
            case TraceFailedEvent():
                _handle_trace_failed(app, frame, rows_to_commit)
            case CopySnippetsLoadedEvent():
                _handle_copy_snippets_loaded(app, frame)
            case CopySnippetsFailedEvent():
                _handle_copy_snippets_failed(app, frame, rows_to_commit)
            case ThinkingBlocksLoadedEvent():
                _handle_thinking_blocks_loaded(app, frame)
            case ThinkingBlocksFailedEvent():
                _handle_thinking_blocks_failed(app, frame, rows_to_commit)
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
            case ResultOutputLoadedEvent():
                if app.active_overlay is None:
                    app._artifacts.open_viewer(frame.sources, frame.title, focused=True)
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
