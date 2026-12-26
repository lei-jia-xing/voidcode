"""Gate, confirmation, ask, and overlay-action collaborator for ``CoreTuiApp``."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal

from voidcode.sdk._client_common import ClientError
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.views import PluginViewDescriptor
from voidcode.tui.gates import (
    ActivationCommitted,
    ApprovalRequested,
    AskRequested,
    ConfirmationRequested,
    GateChange,
    GateDecided,
    RunTerminated,
    reduce_gates,
)

from . import catalog, events
from .artifact_viewer import (
    ArtifactOpenRequested,
    ArtifactPageRequested,
    InteractiveArtifactViewer,
)
from .formatting import (
    safe as _safe,
)
from .formatting import (
    slash_display as _slash_display,
)
from .keys import Key
from .session_actions import positive_rewind_index
from .term_clipboard import copy_to_clipboard
from .views import (
    AskAnswered,
    AskCancelled,
    ConfirmationDecided,
    CopySnippetSelected,
    InteractiveApproval,
    InteractiveAsk,
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveCopyPicker,
    InteractiveForm,
    InteractiveMarkdown,
    InteractiveModelPicker,
    InteractivePalette,
    InteractiveThemePicker,
    InteractiveUiOverlay,
    OverlayActionSelected,
    OverlayCancelled,
    PaletteActionSelected,
    ThemeCancelled,
    ThemePreviewChanged,
    ThemeSelected,
    TuiOverlayAction,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


_COMMAND_DEDUP_SECONDS = 5.0


def _clean_command_error(error: str) -> str:
    """Strip redundant raw exception-class prefixes from surfaced command errors."""
    return error.removeprefix("ValueError: ")


def _prune_dedup_cache[K](cache: dict[K, float], now: float) -> None:
    expired = [key for key, seen_at in cache.items() if now - seen_at > _COMMAND_DEDUP_SECONDS]
    for key in expired:
        del cache[key]


class OverlayCoordinator:
    """Coordinate approvals, confirmations, interactive asks, overlay key handling, and async invocations."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app
        self._dedup_lock = threading.Lock()
        self._seen_command_errors: dict[tuple[str, str], float] = {}
        self._pending_overlay_commands: dict[str, float] = {}

    def claim_command_error(self, name: str, error: str) -> bool:
        """Return True on the first render of ``(name, error)`` within the dedup window."""
        now = time.monotonic()
        key = (name, _clean_command_error(error).strip())
        with self._dedup_lock:
            _prune_dedup_cache(self._seen_command_errors, now)
            if key in self._seen_command_errors:
                return False
            self._seen_command_errors[key] = now
            return True

    def mark_overlay_command(self, name: str) -> None:
        """Record that this client invoked ``name`` so its overlay replaces duplicate scrollback."""
        now = time.monotonic()
        with self._dedup_lock:
            _prune_dedup_cache(self._pending_overlay_commands, now)
            self._pending_overlay_commands[name] = now

    def clear_overlay_command(self, name: str) -> None:
        """Release a pending overlay marker when an invocation ends without an overlay."""
        with self._dedup_lock:
            self._pending_overlay_commands.pop(name, None)

    def consume_overlay_command(self, name: str) -> bool:
        """Consume a recent local dispatch marker for ``name`` when a live presentation arrives."""
        now = time.monotonic()
        with self._dedup_lock:
            seen_at = self._pending_overlay_commands.pop(name, None)
        return seen_at is not None and now - seen_at <= _COMMAND_DEDUP_SECONDS

    def apply_gate_change(self, change: GateChange) -> None:
        """Fold one typed gate change and apply its explicit overlay transition."""
        app = self._app
        before = app.state.gates
        after = reduce_gates(before, change)
        app.state.gates = after
        if isinstance(change, ApprovalRequested):
            if after.approval is not None and after.approval.request_id == change.gate.request_id:
                current = app.state.overlays.approval
                if current is None or current.request_id != change.gate.request_id:
                    app.state.overlays.show_approval(InteractiveApproval(change.gate))
                app.status_line = ""
            return
        if isinstance(change, ConfirmationRequested):
            gate = change.gate
            if gate.request_id in after.decided or not any(entry.request_id == gate.request_id for entry in after.confirmations):
                return
            disposition = app.state.overlays.request_confirmation(
                InteractiveConfirmation(gate.view, revision_id=gate.revision_id),
                decided=after.decided,
                live_input=app.state.live_input,
            )
            if disposition in ("shown", "suspended"):
                app.status_line = "Confirmation required"
            if disposition == "suspended":
                # A live view yields to its own cancel confirmation: the instance
                # (filter/selection/scroll) is retained, polling pauses, and only a
                # direct decision restores it — never a historical replay.
                app.state.live_refresh_at = 0.0
                app._follower.abort_live()
            return
        if isinstance(change, AskRequested):
            gate = change.gate
            if gate.request_id in after.decided or not any(entry.request_id == gate.request_id for entry in after.asks):
                return
            if app.state.overlays.request_ask(InteractiveAsk(gate.request, revision_id=gate.revision_id), decided=after.decided) == "shown":
                app.status_line = "Interactive ask required"
            return
        if isinstance(change, GateDecided):
            had_approval = app.state.overlays.approval is not None and app.state.overlays.approval.request_id == change.request_id
            if app.state.overlays.decide(change.request_id):
                self.present_queued_confirmation()
            elif had_approval and (active := app.state.overlays.active) is not None:
                if app.state.live_input is not None and app.state.live_input.source is active:
                    app.state.live_refresh_at = time.monotonic()
                elif isinstance(active, (InteractivePalette, InteractiveCopyPicker, InteractiveModelPicker)):
                    app.state.overlays.clear_active()
                    self.present_queued_confirmation()
            return
        if isinstance(change, ActivationCommitted):
            app.state.overlays.clear_approval()
            if app.state.overlays.retain_revision(change.to_revision_id):
                app.state.live_input = None
                app.state.live_refresh_at = 0.0
            if before.approval is not None or len(before.confirmations) != len(after.confirmations) or len(before.asks) != len(after.asks):
                self.present_queued_confirmation()
            return
        if isinstance(change, RunTerminated):
            if app.state.overlays.approval is not None and after.approval is None:
                app.state.overlays.clear_approval()
                self.present_queued_confirmation()
            return
        raise ValueError(f"unknown gate change: {type(change).__name__}")

    def present_queued_confirmation(self) -> None:
        """Present the oldest still-pending gate, then restore a suspended live view."""
        app = self._app
        presented = app.state.overlays.present(decided=app.state.gates.decided, catalog_revision=app.catalog_revision)
        if presented.kind == "confirmation":
            app.status_line = "Confirmation required"
        elif presented.kind == "ask":
            app.status_line = "Interactive ask required"
        elif presented.kind == "live":
            suspended = presented.suspended
            assert suspended is not None
            app.state.live_input = suspended.live_input
            app.state.live_refresh_at = time.monotonic()
            app.status_line = ""

    def handle_approval_key(self, key: Key) -> None:
        """Native approval gate: inspect, select explicitly, then confirm; Esc denies."""
        approval = self._app.state.overlays.approval
        assert approval is not None
        outcome = approval.handle_key(key)
        if outcome is None:
            return
        self.resolve_approval(
            outcome.decision,
            reason=outcome.reason,
            grant_session_policy=outcome.grant_session_policy,
            grant_policy_pattern=outcome.grant_policy_pattern,
        )

    def _notify_client_failure(
        self,
        exc: Exception,
        *,
        upgrade_label: str,
        failure_label: str,
        session_id: str,
        generation: int,
    ) -> None:
        app = self._app
        if isinstance(exc, ClientError) and exc.code == "upgrade_pending":
            # Still armed with the same request id: no auto-resend, the
            # user re-decides after the restart.
            app._streams.upgrade_pending_notice(upgrade_label, session_id=session_id, generation=generation)
            return
        app._streams.queue_notice(f"{failure_label}: {exc}", tone="error", session_id=session_id, generation=generation)

    def _submit_gate_resolution(
        self,
        request_id: str,
        *,
        status_line: str,
        thread_name: str,
        upgrade_label: str,
        failure_label: str,
        call: Callable[[str, str], object],
    ) -> None:
        """Run one pending gate resolution off the UI thread."""
        app = self._app
        if request_id in app.state.in_flight:
            return  # a held key while the decision is outstanding: not a second thread
        # The gate stays mounted until the server accepts or a durable decided
        # fact closes it: clearing early would strand the request, because
        # applied-cursor dedup never replays the old request fact.
        app.state.in_flight.add(request_id)
        session_id, generation = app.state.session_id, app._generation
        app.status_line = status_line

        def worker() -> None:
            try:
                call(session_id, request_id)
            except Exception as exc:
                self._notify_client_failure(
                    exc,
                    upgrade_label=upgrade_label,
                    failure_label=failure_label,
                    session_id=session_id,
                    generation=generation,
                )
                app.event_queue.put(
                    events.DecisionDoneEvent(request_id=request_id, session_id=session_id, generation=generation, submitted_status_line=status_line)
                )
                return
            app.event_queue.put(events.GateAcceptedEvent(request_id=request_id, session_id=session_id, generation=generation))

        app._work.submit(thread_name, worker)

    def resolve_approval(
        self,
        decision: Literal["allow", "deny"],
        *,
        reason: str | None = None,
        grant_session_policy: bool = False,
        grant_policy_pattern: str | None = None,
    ) -> None:
        app = self._app
        approval = app.state.overlays.approval
        if approval is None:
            return
        request_id = approval.request_id
        if not request_id:
            app.status_line = "No pending approval to resolve"
            return
        self._submit_gate_resolution(
            request_id,
            status_line=f"Submitting approval {decision}...",
            thread_name="CoreApproval",
            upgrade_label=f"approval {decision}",
            failure_label=f"Approval {decision} failed",
            call=lambda session_id, req_id: app.client.resume(
                session_id,
                ResumeSpec(
                    approval_request_id=req_id,
                    decision=decision,
                    reason=reason,
                    grant_session_policy=grant_session_policy,
                    grant_policy_pattern=grant_policy_pattern,
                ),
            ),
        )

    def handle_overlay_key(self, key: Key) -> None:
        app = self._app
        overlay = app.state.overlays.active
        assert overlay is not None
        outcome = overlay.handle_key(key)
        if outcome is None:
            return
        if isinstance(outcome, OverlayCancelled):
            app._follower.abort_interaction()
            app._streams.close_live_input()
            app.state.overlays.clear_active()
            app._artifact_ack_deadline = None
            app.status_line = ""
            self.present_queued_confirmation()
            return
        if isinstance(outcome, ArtifactPageRequested):
            if isinstance(overlay, InteractiveArtifactViewer):
                app._artifacts.load_page(overlay, outcome.offset)
            return
        if isinstance(outcome, ArtifactOpenRequested):
            if isinstance(overlay, InteractiveArtifactViewer):
                app._artifacts.open_external(overlay)
            return
        if isinstance(outcome, ConfirmationDecided) and isinstance(overlay, InteractiveConfirmation):
            if outcome.decision not in ("allow", "deny"):
                app.status_line = f"Unknown confirmation decision: {_safe(outcome.decision)}"
                return
            self.resolve_confirmation(outcome.decision)
            return
        if isinstance(outcome, AskAnswered) and isinstance(overlay, InteractiveAsk):
            self._resolve_ask(outcome.values)
            return
        if isinstance(outcome, AskCancelled) and isinstance(overlay, InteractiveAsk):
            self._cancel_ask()
            return
        if isinstance(outcome, ThemePreviewChanged) and isinstance(overlay, InteractiveThemePicker):
            try:
                app._apply_theme(outcome.name)
            except ValueError as exc:
                app.status_line = f"Preview unavailable: {_safe(exc)}"
            return
        if isinstance(outcome, ThemeSelected) and isinstance(overlay, InteractiveThemePicker):
            if app._commands.commit_theme(outcome.name):
                app.state.overlays.clear_active()
                self.present_queued_confirmation()
            return
        if isinstance(outcome, ThemeCancelled) and isinstance(overlay, InteractiveThemePicker):
            app.state.overlays.clear_active()
            try:
                app._apply_theme(outcome.restore)
            except ValueError:
                pass
            app.status_line = ""
            self.present_queued_confirmation()
            return
        if isinstance(outcome, CopySnippetSelected) and isinstance(overlay, InteractiveCopyPicker):
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            try:
                copy_to_clipboard(outcome.text)
            except (ValueError, OSError) as exc:
                app.terminal.commit_rows([app.styles.fg("warning", f"Copy unavailable ({_safe(outcome.label)}): {_safe(exc)}")])
                app.status_line = f"Copy failed: {_safe(exc)}"
            else:
                app.status_line = f"Copied {outcome.byte_len} bytes ({_safe(outcome.label)}) to clipboard"
            return
        if isinstance(outcome, PaletteActionSelected) and isinstance(overlay, InteractivePalette):
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            self._dispatch_palette_selection(outcome)
            return
        if isinstance(outcome, OverlayActionSelected) and isinstance(
            overlay, (InteractiveChoices, InteractiveForm, InteractiveMarkdown, InteractiveUiOverlay)
        ):
            self.handle_overlay_action(overlay, outcome)

    def _dispatch_palette_selection(self, selection: PaletteActionSelected) -> None:
        app = self._app
        if selection.category == "control" and selection.control_name is not None:
            app._dispatch_slash_command(f"/{selection.control_name}")
            return
        if selection.category == "view" and selection.view_target is not None:
            app._sessions.show_views(selection.view_target)
            return
        if selection.category == "command" and selection.command is not None:
            descriptor = selection.command
            if not app.catalog_revision:
                catalog.unavailable(app)
                return
            if descriptor.has_input:
                app._prepare_command_input_async(descriptor)
                return
            app._dispatch_catalog_command(descriptor, "")

    def handle_overlay_action(
        self,
        overlay: InteractiveChoices | InteractiveForm | InteractiveMarkdown | InteractiveUiOverlay,
        outcome: OverlayActionSelected,
    ) -> None:
        """Dispatch one command action selected in a choices/form/markdown overlay."""
        app = self._app
        action = outcome.action
        arguments = outcome.arguments
        if isinstance(overlay, InteractiveModelPicker):
            model = overlay.selected_id
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            if model is not None:
                app._commands.tui_switch_model("model", model, expected_revision=overlay.revision_id)
            return
        if isinstance(overlay, InteractiveChoices) and action in (TuiOverlayAction.MODEL_SETUP, TuiOverlayAction.SELECT_LOGIN):
            selected = overlay.selected_id
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            if selected is None:
                return
            if action == TuiOverlayAction.SELECT_LOGIN:
                app._commands.tui_login(selected)
            elif selected == "login":
                app._commands.tui_login("")
            elif selected == "model":
                app._commands.tui_model("")
            return
        if isinstance(overlay, InteractiveChoices) and action == TuiOverlayAction.SELECT_EFFORT:
            level = arguments.get("level")
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            if isinstance(level, str) and level:
                app._commands.tui_switch_model("reasoning_effort", level, expected_revision=overlay.revision_id)
            return
        if isinstance(overlay, InteractiveChoices) and action == TuiOverlayAction.SWITCH_SESSION:
            app.state.overlays.clear_active()
            target_id = str(arguments.get("session_id", ""))
            if target_id:
                app._sessions.request_switch(target_id)
            return
        if isinstance(overlay, InteractiveChoices) and action == TuiOverlayAction.REWIND_SESSION:
            app.state.overlays.clear_active()
            raw_seq = str(arguments.get("sequence", "")).strip()
            carry_summary = raw_seq.endswith(":summary")
            sequence = positive_rewind_index(raw_seq.removesuffix(":summary"))
            if sequence is not None:
                app._sessions.execute_rewind(before_sequence=sequence, carry_summary=carry_summary)
            else:
                app.terminal.commit_rows([app.styles.fg("error", f"Invalid rewind target: {_safe(raw_seq or 'empty')}")])
            return
        if isinstance(overlay, InteractiveUiOverlay) and action == TuiOverlayAction.REWIND_CONFIRM:
            app.state.overlays.clear_active()
            raw_seq = arguments.get("before_sequence")
            before_seq = int(raw_seq) if type(raw_seq) is int or (isinstance(raw_seq, str) and raw_seq.isdigit()) else None
            raw_mode = arguments.get("restore", "none")
            restore_mode: Literal["none", "safe", "force"]
            if raw_mode == "safe":
                restore_mode = "safe"
            elif raw_mode == "force":
                restore_mode = "force"
            else:
                restore_mode = "none"
            carry_summary = bool(arguments.get("carry_summary", False))
            app._sessions.execute_rewind_confirmed(before_sequence=before_seq, restore_mode=restore_mode, carry_summary=carry_summary)
            return
        if isinstance(overlay, InteractiveUiOverlay) and action == TuiOverlayAction.REVOKE_APPROVAL_POLICY:
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            rule_id = str(arguments.get("rule_id", ""))
            if rule_id:
                app._sessions.revoke_permission(rule_id)
            return
        if outcome.kind == "new_session":
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            raw_draft = arguments.get("draft")
            draft = raw_draft if isinstance(raw_draft, str) and raw_draft.strip() else None
            submit = bool(arguments.get("submit", False))
            app._sessions.create_session(draft=draft, submit=submit)
            return
        if outcome.kind == "seed_draft":
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            raw_draft = arguments.get("draft")
            if isinstance(raw_draft, str) and raw_draft.strip():
                app.composer.replace_draft_as_edit(raw_draft)
                app.status_line = "Draft loaded in composer"
            return
        if outcome.kind == "switch_session":
            app.state.overlays.clear_active()
            self.present_queued_confirmation()
            raw_session_id = arguments.get("session_id")
            if isinstance(raw_session_id, str) and raw_session_id.strip():
                app._sessions.request_switch(raw_session_id.strip())
            else:
                app.status_line = "Target session_id missing for switch_session"
            return
        revision = overlay.revision_id
        if outcome.prepare_input:
            descriptors = catalog.get(app, retry=True)
            if not app.catalog_revision:
                catalog.unavailable(app)
                return
            descriptor = next((item for item in descriptors if item.name == action), None)
            if revision != app.catalog_revision or descriptor is None or not descriptor.has_input:
                app.status_line = "Command input unavailable; refresh the catalog"
                return
            if app.state.live_input is not None:
                app.state.live_input = events.LiveInput(name=action, arguments=arguments, revision=revision, source=overlay)
            app.state.overlays.clear_active()
            app._prepare_command_input_async(descriptor, arguments=arguments)
            return
        # The overlay (with its typed inputs) stays mounted until the
        # server accepts: a late 503 must not lose the user's draft. The
        # in-flight marker stops a held Enter from spawning a second call.
        submit_key = f"invoke:{action}@{revision}"
        if submit_key in app.state.in_flight:
            return
        app.state.in_flight.add(submit_key)
        app.status_line = f"Dispatching /{_slash_display(action)}..."
        app._invoke_async(action, arguments, revision, submit_key=submit_key)

    def resolve_confirmation(self, decision: Literal["allow", "deny"]) -> None:
        """Submit the stored request id's decision; the overlay never lies about it."""
        app = self._app
        overlay = app.state.overlays.active
        if not isinstance(overlay, InteractiveConfirmation) or not overlay.request_id:
            app.status_line = "No pending confirmation to resolve"
            return
        # The revision of the envelope that displayed this confirmation.
        revision = overlay.revision_id
        self._submit_gate_resolution(
            overlay.request_id,
            status_line=f"Submitting confirmation {decision}...",
            thread_name="CoreConfirm",
            upgrade_label=f"confirmation {decision}",
            failure_label=f"Confirmation {decision} failed",
            call=lambda session_id, req_id: app.client.confirm(
                session_id,
                req_id,
                decision,
                expected_revision=revision,
            ),
        )

    def _resolve_ask(self, values: Mapping[str, object]) -> None:
        """Submit the stored request id's answers for an interactive ask."""
        app = self._app
        ask = app.state.overlays.active
        if not isinstance(ask, InteractiveAsk):
            return
        if not ask.request_id:
            app.status_line = "No pending ask to resolve"
            return
        revision = ask.revision_id
        self._submit_gate_resolution(
            ask.request_id,
            status_line="Submitting answers...",
            thread_name="CoreAskAnswer",
            upgrade_label="ask answer",
            failure_label="Ask answer failed",
            call=lambda session_id, req_id: app.client.answer_ask(
                session_id,
                req_id,
                values,
                expected_revision=revision,
            ),
        )

    def _cancel_ask(self) -> None:
        """Submit cancellation for an interactive ask."""
        app = self._app
        ask = app.state.overlays.active
        if not isinstance(ask, InteractiveAsk):
            return
        if not ask.request_id:
            app.status_line = "No pending ask to cancel"
            return
        revision = ask.revision_id
        self._submit_gate_resolution(
            ask.request_id,
            status_line="Cancelling ask...",
            thread_name="CoreAskCancel",
            upgrade_label="ask cancel",
            failure_label="Ask cancel failed",
            call=lambda session_id, req_id: app.client.cancel_ask(
                session_id,
                req_id,
                expected_revision=revision,
            ),
        )

    def invoke_async(
        self,
        name: str,
        arguments: Mapping[str, object],
        revision: str,
        *,
        submit_key: str | None = None,
        surface_result: bool = False,
        display_name: str | None = None,
    ) -> None:
        """Run one command off the UI thread under the revision the user saw.

        Only a core read-only receipt is surfaced directly. Plugin commands
        project their result through the durable ``core.command_completed``
        event, and run/resume project through run events; rendering those direct
        answers too would duplicate settled rows. ``surface_result`` comes from
        catalog metadata (owner plus effects), never a client command list.
        """
        app = self._app
        token = app._follower.begin_interaction()
        submitted_overlay = app.state.overlays.active
        shown = display_name if display_name else _slash_display(name)
        session_id, generation = app.state.session_id, app._generation

        def finish(status: str, result: CommandResult | None = None) -> None:
            """Hand this command's captured completion to the UI thread once."""
            app.event_queue.put(events.CommandDoneEvent(name=name, status=status, result=result, session_id=session_id, generation=generation))

        def worker() -> None:
            try:
                res = app.client.invoke_command(
                    session_id,
                    name,
                    arguments,
                    expected_revision=revision,
                )
            except Exception as exc:
                self.clear_overlay_command(name)
                if isinstance(exc, ClientError) and exc.code == "upgrade_pending":
                    app._streams.upgrade_pending_notice(f"/{shown}", session_id=session_id, generation=generation)
                else:
                    detail = _clean_command_error(str(exc))
                    if self.claim_command_error(name, detail):
                        app._streams.queue_notice(
                            f"/{shown} failed: {detail}",
                            tone="error",
                            session_id=session_id,
                            generation=generation,
                        )
                finish("error")
                if submit_key is not None:
                    app.event_queue.put(events.DecisionDoneEvent(request_id=submit_key, session_id=session_id, generation=generation))
                return
            status = res.status
            if not (status == "ok" and res.presentation is not None and res.presentation.view_type in ("markdown", "ui")):
                self.clear_overlay_command(name)
            if status == "pending_confirmation":
                confirmation = res.confirmation
                if confirmation is not None:
                    app.event_queue.put(
                        events.ConfirmationEvent(confirmation=confirmation, revision_id=revision, session_id=session_id, generation=generation)
                    )
            elif status == "error":
                detail = _clean_command_error(res.error or "error")
                if self.claim_command_error(name, detail):
                    app._streams.queue_notice(
                        f"/{shown} failed: {detail}",
                        tone="error",
                        session_id=session_id,
                        generation=generation,
                    )
            # An error notice already owns the failure text; a plugin/run result
            # is already projected by its durable event. Only the core read
            # receipt has no other display path.
            receipt = res if surface_result and status == "ok" else None
            finish(status, receipt)
            # Failed validation leaves the editor and draft mounted for correction.
            # Only an accepted action may close the overlay that submitted it.
            if submit_key is not None:
                if status == "error":
                    app.event_queue.put(events.DecisionDoneEvent(request_id=submit_key, session_id=session_id, generation=generation))
                else:
                    app.event_queue.put(
                        events.InvokeAcceptedEvent(
                            request_id=submit_key,
                            action=name,
                            revision_id=revision,
                            overlay=submitted_overlay,
                            session_id=session_id,
                            generation=generation,
                        )
                    )

            if res.status == "ok" and res.presentation is not None:
                presentation = res.presentation
                app.event_queue.put(
                    events.CommandPresentationEvent(
                        token=token,
                        view=PluginViewDescriptor(
                            owner="command",
                            name=name,
                            title=presentation.title,
                            view_type=presentation.view_type,
                            data=presentation.data,
                            placement="overlay",
                        ),
                        revision_id=revision,
                        refresh_after_ms=presentation.refresh_after_ms,
                        action=name,
                        arguments=dict(arguments),
                        session_id=session_id,
                        generation=generation,
                    )
                )

        self.mark_overlay_command(name)
        app._streams.mark_command_active()
        if app._work.submit("CoreInvoke", worker) is None:
            self.clear_overlay_command(name)
            app._streams.mark_command_finished()

    def cancel_active_run(self) -> None:
        app = self._app
        if not (app.state.working.run_active or app.state.working.commands_in_flight) or app.state.working.cancel_pending:
            return
        app.state.working.cancel_pending = True
        app.status_line = ""
        session_id, generation = app.state.session_id, app._generation

        def worker() -> None:
            try:
                res = app.client.cancel(session_id)
                if not res.cancellation_requested:
                    app.event_queue.put(events.CancelDoneEvent(session_id=session_id, generation=generation))
            except Exception as exc:
                app._streams.queue_notice(f"Cancel error: {exc}", tone="error", session_id=session_id, generation=generation)
                app.event_queue.put(events.CancelDoneEvent(session_id=session_id, generation=generation))

        app._work.submit("CoreCancel", worker)
