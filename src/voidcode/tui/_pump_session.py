"""Session, followup, rewind, model/theme, and artifact viewer handlers for the TUI event pump."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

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
    CancelledFollowupRecallEvent,
    ClipboardImageEvent,
    CopySnippetsFailedEvent,
    CopySnippetsLoadedEvent,
    FollowupFailedEvent,
    FollowupQueuedEvent,
    FollowupsLoadedEvent,
    FollowupsLoadFailedEvent,
    FollowupWithdrawFailedEvent,
    FollowupWithdrawnEvent,
    ModelChoicesLoadedEvent,
    ModelSwitchDoneEvent,
    PermissionRevokedEvent,
    PermissionsFailedEvent,
    PermissionsLoadedEvent,
    RewindFilePreviewEvent,
    RewindPointsFailedEvent,
    RewindPointsLoadedEvent,
    SessionCreatedEvent,
    SessionCreateFailedEvent,
    SessionRewindFailedEvent,
    SessionRewoundEvent,
    SessionsFailedEvent,
    SessionsLoadedEvent,
    ThemeSavedEvent,
    ThinkingBlocksFailedEvent,
    ThinkingBlocksLoadedEvent,
    TraceFailedEvent,
    TraceLoadedEvent,
    TranscriptExportedEvent,
    TranscriptExportFailedEvent,
)
from .formatting import model_segment, prefixed_rows, safe

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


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
    cancelled_ids = {item.continuation_id for item in app.state.cancelled_followups.get(app.state.session_id, ())}
    app.state.working.queued_followups = tuple(item for item in frame.followups if item.continuation_id not in cancelled_ids)


def _handle_followups_load_failed(app: CoreTuiApp, frame: FollowupsLoadFailedEvent, rows: list[str]) -> None:
    rows.extend(prefixed_rows("Warning: queued follow-ups:", frame.error, app.styles, slot="warning"))
    if not app.status_line:
        app.status_line = "Warning: could not load queued follow-ups"


def _handle_cancelled_followup_recalled(app: CoreTuiApp, frame: CancelledFollowupRecallEvent, rows: list[str]) -> None:
    app.state.working.followup_withdrawing = False
    if frame.error is not None:
        message = f"Could not recall cancelled follow-up: {safe(frame.error)} · original receipt retained"
        rows.append(app.styles.fg("warning", message))
        app.status_line = message
        return
    if app.composer.has_recoverable_draft or len(app.state.pending_images) or app.state.attachment_path is not None:
        app.status_line = "Current draft kept · cancelled follow-up still available to recall"
        return
    records = app.state.cancelled_followups.get(app.state.session_id, ())
    if not any(item.continuation_id == frame.followup.continuation_id and not item.recalled for item in records):
        return
    app.composer.set_text(frame.followup.prompt)
    for image in frame.images:
        app.state.pending_images.add(image)
    app.state.cancelled_followups[app.state.session_id] = tuple(
        replace(item, recalled=True) if item.continuation_id == frame.followup.continuation_id else item for item in records
    )
    app.status_line = "Cancelled follow-up recalled" + (f" with {len(frame.images)} image(s)" if frame.images else "") + " · Enter to send"


def _handle_followup_withdrawn(app: CoreTuiApp, frame: FollowupWithdrawnEvent, _rows: list[str]) -> None:
    app.state.working.followup_withdrawing = False
    receipt = frame.receipt
    app.state.working.queued_followups = tuple(item for item in app.state.working.queued_followups if item.continuation_id != receipt.continuation_id)
    if not app.composer.has_recoverable_draft and not len(app.state.pending_images) and app.state.attachment_path is None:
        app.composer.set_text(receipt.prompt)
        app.status_line = "Queued follow-up recalled to composer"
        return
    app._record_user_prompt_history(receipt.prompt)
    app.status_line = "Current draft kept · recalled follow-up is in Up-arrow prompt history"


def _handle_followup_withdraw_failed(app: CoreTuiApp, frame: FollowupWithdrawFailedEvent, rows: list[str]) -> None:
    app.state.working.followup_withdrawing = False
    rows.extend(prefixed_rows("Error: follow-up withdrawal:", frame.error, app.styles, slot="error"))
    app.status_line = "Could not withdraw follow-up"
    app._refresh_followups()


def _handle_sessions_loaded(app: CoreTuiApp, frame: SessionsLoadedEvent, _rows: list[str]) -> None:
    app.status_line = ""
    if frame.search_query is not None:
        app._sessions.present_sessions(
            list(frame.sessions),
            include_archived=frame.include_archived,
            search_query=frame.search_query,
            search_hits=frame.search_hits,
        )
    else:
        app._present_sessions(list(frame.sessions), include_archived=frame.include_archived)


def _handle_sessions_failed(app: CoreTuiApp, frame: SessionsFailedEvent, rows: list[str]) -> None:
    rows.append(app.styles.fg("error", f"Failed to list sessions: {safe(frame.error or 'unknown error')}"))


def _handle_permissions_loaded(app: CoreTuiApp, frame: PermissionsLoadedEvent) -> None:
    app.status_line = ""
    app._present_permissions(frame.policy)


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


def _handle_thinking_blocks_loaded(app: CoreTuiApp, frame: ThinkingBlocksLoadedEvent) -> None:
    app.clear_loading_status()
    app._sessions.present_thinking(frame.blocks)


def _handle_thinking_blocks_failed(app: CoreTuiApp, frame: ThinkingBlocksFailedEvent, rows: list[str]) -> None:
    app.clear_loading_status()
    rows.append(app.styles.fg("error", f"Failed to load reasoning trace: {safe(frame.error or 'unknown error')}"))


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
        if frame.draft:
            if frame.submit:
                app._commands.dispatch_user_prompt(frame.draft)
            else:
                app.composer.set_text(frame.draft)
                app.status_line = "New session ready — draft loaded in composer"
    else:
        rows.append(app.styles.fg("error", "Failed to create session: empty session id"))


def _handle_session_create_failed(app: CoreTuiApp, frame: SessionCreateFailedEvent, rows: list[str]) -> None:
    rows.append(app.styles.fg("error", f"Failed to create session: {safe(frame.error or 'unknown error')}"))


def _handle_rewind_points_loaded(app: CoreTuiApp, frame: RewindPointsLoadedEvent) -> None:
    app.clear_loading_status()
    app._sessions.present_rewind_picker(frame.points, turn_index=frame.turn_index, carry_summary=frame.carry_summary)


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
        if eff.source_active_children or eff.source_active_processes:
            rows.append(
                app.styles.fg(
                    "warning",
                    f"Source branch {src} still has active work: "
                    f"{len(eff.source_active_children)} subagent(s), {len(eff.source_active_processes)} process(es) — "
                    f"switch back to {src} to stop them if needed",
                )
            )
        if eff.state_actions:
            owners = ", ".join(dict.fromkeys(safe(a.owner) for a in eff.state_actions))
            rows.append(app.styles.fg("dim", f"Restored plugin states: {owners}"))
        if eff.irreversible_effects and frame.file_restore is None:
            names = ", ".join(dict.fromkeys(safe(e.tool_name) for e in eff.irreversible_effects))
            rows.append(app.styles.fg("warning", f"External side-effect boundary after cut: {names}"))
        if eff.external_reads and frame.file_restore is None:
            read_names = ", ".join(dict.fromkeys(safe(e.tool_name) for e in eff.external_reads))
            rows.append(app.styles.fg("dim", f"Read-only external lookups after cut: {read_names}"))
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


def _handle_model_choices_loaded(app: CoreTuiApp, frame: ModelChoicesLoadedEvent, rows: list[str]) -> None:
    if frame.picker is not app.active_overlay:
        return
    if frame.error is None and frame.models:
        current = model_segment(app.state.upgrade.model if app.state.upgrade is not None else None)
        frame.picker.populate(frame.models, current=current, partial=frame.warning is not None)
        if frame.warning:
            rows.extend(prefixed_rows("Model catalog incomplete:", frame.warning, app.styles, slot="warning"))
        return
    if frame.error is not None:
        rows.extend(prefixed_rows("Cannot load model catalog:", frame.error, app.styles, slot="error"))
    else:
        rows.append(
            app.styles.fg(
                "warning", "No models available. Use /login to sign in, then /model; use /model <provider/model> for a configured custom endpoint."
            )
        )
    app.state.overlays.clear_active()
    app._present_queued_confirmation()


def _handle_model_switch_done(app: CoreTuiApp, frame: ModelSwitchDoneEvent, rows: list[str]) -> None:
    app.state.workspace_config_in_flight = None
    if frame.ok:
        if app.state.suppressed_reload_revision == frame.revision:
            app.state.suppressed_reload_revision = None
        else:
            # The activation stream is session-scoped; its receipt may be
            # the only notification after navigation to another session.
            app._reload_tui_config()
            app.state.suppressed_reload_revision = frame.revision
        catalog.invalidate(app, frame.revision)
        short_rev = frame.revision[:8] if len(frame.revision) > 8 else frame.revision
        if frame.field == "model" and frame.value:
            note = " (not in local catalog)" if frame.not_in_catalog else ""
            message = f"[Model switched: {safe(frame.value)} (rev {safe(short_rev)}){note}]"
        elif frame.field == "reasoning_effort" and frame.value:
            message = f"[Effort set: {safe(frame.value)} (rev {safe(short_rev)})]"
        else:
            message = f"[Reloaded: revision {safe(short_rev)} admitted]"
        rows.append(app.styles.fg("success", message))
        app._streams.refresh_health_async()
        return
    app.state.suppressed_reload_revision = None
    if app.state.upgrade is None or not app.state.upgrade.fenced:
        app.status_line = ""
    label = ("Config rewrite refused" if frame.stage == "config" else "Model switch failed") if frame.field else "Reload failed"
    rows.append(app.styles.fg("error", f"{label}: {safe(frame.error or 'unknown error')}"))


def _handle_theme_saved(app: CoreTuiApp, frame: ThemeSavedEvent, rows: list[str]) -> None:
    app.state.workspace_config_in_flight = None
    if frame.ok:
        # A reload from another client (or a model) may have applied the old
        # theme while this save was pending. Refresh from the current disk
        # rather than blindly reapplying the receipt if a later write won.
        if app.styles.theme_name != frame.theme:
            app._reload_tui_config(saved_theme=frame.theme)
        rows.append(app.styles.fg("success", f"[Theme saved: {safe(frame.theme)}]"))
        return
    rows.extend(prefixed_rows("Warning: theme save:", frame.error or "could not write voidcode.toml", app.styles, slot="warning"))
    if app.status_line == f"Theme set: {frame.theme}":
        app.status_line = (
            f"Theme {safe(frame.theme)} active for session (save failed)"
            if app.styles.theme_name == frame.theme
            else f"Theme {safe(frame.theme)} save failed"
        )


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
