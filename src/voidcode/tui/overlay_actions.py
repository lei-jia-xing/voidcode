"""Extracted CoreTuiApp behavior: overlay actions.

Methods are applied to the app through RuntimeActions mixins; the facade stays in
terminal_app.py and owns composition, not these responsibilities.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal

from voidcode.sdk._client_common import CoreClientError
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.views import (
    PluginViewDescriptor,
)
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


class OverlayActions:
    def _apply_gate_change(self: CoreTuiApp, change: GateChange) -> None:
        """Fold one typed gate change and apply its explicit overlay transition."""
        before = self.state.gates
        after = reduce_gates(before, change)
        self.state.gates = after
        if isinstance(change, ApprovalRequested):
            if after.approval is not None and after.approval.request_id == change.gate.request_id:
                current = self.state.overlays.approval
                if current is None or current.request_id != change.gate.request_id:
                    self.state.overlays.show_approval(InteractiveApproval(change.gate))
                self.status_line = f"Tool approval required: {change.gate.tool_name}"
            return
        if isinstance(change, ConfirmationRequested):
            gate = change.gate
            if gate.request_id in after.decided or not any(entry.request_id == gate.request_id for entry in after.confirmations):
                return
            disposition = self.state.overlays.request_confirmation(
                InteractiveConfirmation(gate.view, revision_id=gate.revision_id),
                decided=after.decided,
                live_input=self.state.live_input,
            )
            if disposition in ("shown", "suspended"):
                self.status_line = "Confirmation required"
            if disposition == "suspended":
                # A live view yields to its own cancel confirmation: the instance
                # (filter/selection/scroll) is retained, polling pauses, and only a
                # direct decision restores it — never a historical replay.
                self.state.live_refresh_at = 0.0
                self._follower.abort_live()
            return
        if isinstance(change, AskRequested):
            gate = change.gate
            if gate.request_id in after.decided or not any(entry.request_id == gate.request_id for entry in after.asks):
                return
            if self.state.overlays.request_ask(InteractiveAsk(gate.request, revision_id=gate.revision_id), decided=after.decided) == "shown":
                self.status_line = "Interactive ask required"
            return
        if isinstance(change, GateDecided):
            if self.state.overlays.decide(change.request_id):
                self._present_queued_confirmation()
            return
        if isinstance(change, ActivationCommitted):
            self.state.overlays.clear_approval()
            if self.state.overlays.retain_revision(change.to_revision_id):
                self.state.live_input = None
                self.state.live_refresh_at = 0.0
            if before.approval is not None or len(before.confirmations) != len(after.confirmations) or len(before.asks) != len(after.asks):
                self._present_queued_confirmation()
            return
        if isinstance(change, RunTerminated):
            if self.state.overlays.approval is not None and after.approval is None:
                self.state.overlays.clear_approval()
                self._present_queued_confirmation()
            return
        raise ValueError(f"unknown gate change: {type(change).__name__}")

    def _present_queued_confirmation(self: CoreTuiApp) -> None:
        """Present the oldest still-pending gate, then restore a suspended live view."""
        presented = self.state.overlays.present(decided=self.state.gates.decided, catalog_revision=self.catalog_revision)
        if presented.kind == "confirmation":
            self.status_line = "Confirmation required"
        elif presented.kind == "ask":
            self.status_line = "Interactive ask required"
        elif presented.kind == "live":
            suspended = presented.suspended
            assert suspended is not None
            self.state.live_input = suspended.live_input
            self.state.live_refresh_at = time.monotonic()
            self.status_line = ""

    def _handle_approval_key(self: CoreTuiApp, key: Key) -> None:
        """Native approval gate: scroll the preview, a=allow, d/Esc=deny; both hit /resume."""
        approval = self.state.overlays.approval
        assert approval is not None
        outcome = approval.handle_key(key)
        if outcome is None:
            return
        self._resolve_approval(outcome.decision, reason=outcome.reason, grant_session_policy=outcome.grant_session_policy)

    def _notify_client_failure(
        self: CoreTuiApp,
        exc: Exception,
        *,
        upgrade_label: str,
        failure_label: str,
        session_id: str,
        generation: int,
    ) -> None:
        if isinstance(exc, CoreClientError) and exc.code == "upgrade_pending":
            # Still armed with the same request id: no auto-resend, the
            # user re-decides after the restart.
            self._upgrade_pending_notice(upgrade_label, session_id=session_id, generation=generation)
            return
        self._queue_notice(f"{failure_label}: {exc}", tone="error", session_id=session_id, generation=generation)

    def _submit_gate_resolution(
        self: CoreTuiApp,
        request_id: str,
        *,
        status_line: str,
        thread_name: str,
        upgrade_label: str,
        failure_label: str,
        call: Callable[[str, str], object],
    ) -> None:
        """Run one pending gate resolution off the UI thread."""
        if request_id in self.state.in_flight:
            return  # a held key while the decision is outstanding: not a second thread
        # The gate stays mounted until the server accepts or a durable decided
        # fact closes it: clearing early would strand the request, because
        # applied-cursor dedup never replays the old request fact.
        self.state.in_flight.add(request_id)
        session_id, generation = self.state.session_id, self._generation
        self.status_line = status_line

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
                self.event_queue.put(events.DecisionDoneEvent(request_id=request_id, session_id=session_id, generation=generation))
                return
            self.event_queue.put(events.GateAcceptedEvent(request_id=request_id, session_id=session_id, generation=generation))

        self._work.submit(thread_name, worker)

    def _resolve_approval(
        self: CoreTuiApp,
        decision: Literal["allow", "deny"],
        *,
        reason: str | None = None,
        grant_session_policy: bool = False,
    ) -> None:
        approval = self.state.overlays.approval
        if approval is None:
            return
        request_id = approval.request_id
        if not request_id:
            self.status_line = "No pending approval to resolve"
            return
        self._submit_gate_resolution(
            request_id,
            status_line=f"Submitting approval {decision}...",
            thread_name="CoreApproval",
            upgrade_label=f"approval {decision}",
            failure_label=f"Approval {decision} failed",
            call=lambda session_id, req_id: self.client.resume(
                session_id,
                ResumeSpec(
                    approval_request_id=req_id,
                    decision=decision,
                    reason=reason,
                    grant_session_policy=grant_session_policy,
                ),
            ),
        )

    def _handle_overlay_key(self: CoreTuiApp, key: Key) -> None:
        overlay = self.state.overlays.active
        assert overlay is not None
        outcome = overlay.handle_key(key)
        if outcome is None:
            return
        if isinstance(outcome, OverlayCancelled):
            self._follower.abort_interaction()
            self._close_live_input()
            self.state.overlays.clear_active()
            self._artifact_ack_deadline = None
            self.status_line = ""
            self._present_queued_confirmation()
            return
        if isinstance(outcome, ArtifactPageRequested):
            if isinstance(overlay, InteractiveArtifactViewer):
                self._load_artifact_page(overlay, outcome.offset)
            return
        if isinstance(outcome, ArtifactOpenRequested):
            if isinstance(overlay, InteractiveArtifactViewer):
                self._open_artifact(overlay)
            return
        if isinstance(outcome, ConfirmationDecided) and isinstance(overlay, InteractiveConfirmation):
            if outcome.decision not in ("allow", "deny"):
                self.status_line = f"Unknown confirmation decision: {_safe(outcome.decision)}"
                return
            self._resolve_confirmation(outcome.decision)
            return
        if isinstance(outcome, AskAnswered) and isinstance(overlay, InteractiveAsk):
            self._resolve_ask(outcome.values)
            return
        if isinstance(outcome, AskCancelled) and isinstance(overlay, InteractiveAsk):
            self._cancel_ask()
            return
        if isinstance(outcome, ThemePreviewChanged) and isinstance(overlay, InteractiveThemePicker):
            try:
                self._apply_theme(outcome.name)
            except ValueError as exc:
                self.status_line = f"Preview unavailable: {_safe(exc)}"
            return
        if isinstance(outcome, ThemeSelected) and isinstance(overlay, InteractiveThemePicker):
            self.state.overlays.clear_active()
            self._present_queued_confirmation()
            self._commit_theme(outcome.name)
            return
        if isinstance(outcome, ThemeCancelled) and isinstance(overlay, InteractiveThemePicker):
            self.state.overlays.clear_active()
            try:
                self._apply_theme(outcome.restore)
            except ValueError:
                pass
            self.status_line = ""
            self._present_queued_confirmation()
            return
        if isinstance(outcome, CopySnippetSelected) and isinstance(overlay, InteractiveCopyPicker):
            self.state.overlays.clear_active()
            self._present_queued_confirmation()
            try:
                copy_to_clipboard(outcome.text)
            except (ValueError, OSError) as exc:
                self.terminal.commit_rows([self.styles.fg("warning", f"Copy unavailable ({_safe(outcome.label)}): {_safe(exc)}")])
                self.status_line = f"Copy failed: {_safe(exc)}"
            else:
                self.status_line = f"Copied {outcome.byte_len} bytes ({_safe(outcome.label)}) to clipboard"
            return
        if isinstance(outcome, PaletteActionSelected) and isinstance(overlay, InteractivePalette):
            self.state.overlays.clear_active()
            self._present_queued_confirmation()
            self._dispatch_palette_selection(outcome)
            return
        if isinstance(outcome, OverlayActionSelected) and isinstance(
            overlay, (InteractiveChoices, InteractiveForm, InteractiveMarkdown, InteractiveUiOverlay)
        ):
            self._handle_overlay_action(overlay, outcome)

    def _dispatch_palette_selection(self: CoreTuiApp, selection: PaletteActionSelected) -> None:
        if selection.category == "control" and selection.control_name is not None:
            self._dispatch_slash_command(f"/{selection.control_name}")
            return
        if selection.category == "view" and selection.view_target is not None:
            self._show_views(selection.view_target)
            return
        if selection.category == "command" and selection.command is not None:
            descriptor = selection.command
            if not self.catalog_revision:
                catalog.unavailable(self)
                return
            if descriptor.has_input:
                self._prepare_command_input_async(descriptor)
                return
            self._dispatch_catalog_command(descriptor, "")

    def _handle_overlay_action(
        self: CoreTuiApp,
        overlay: InteractiveChoices | InteractiveForm | InteractiveMarkdown | InteractiveUiOverlay,
        outcome: OverlayActionSelected,
    ) -> None:
        """Dispatch one command action selected in a choices/form/markdown overlay."""
        action = outcome.action
        arguments = outcome.arguments
        if isinstance(overlay, InteractiveModelPicker):
            model = overlay.selected_id
            self.state.overlays.clear_active()
            self._present_queued_confirmation()
            if model is not None:
                self._tui_switch_model("model", model, expected_revision=overlay.revision_id)
            return
        if isinstance(overlay, InteractiveChoices) and action == TuiOverlayAction.SWITCH_SESSION:
            self.state.overlays.clear_active()
            target_id = str(arguments.get("session_id", ""))
            if target_id and target_id != self.state.session_id:
                self._switch_session(target_id)
            return
        if isinstance(overlay, InteractiveChoices) and action == TuiOverlayAction.REWIND_SESSION:
            self.state.overlays.clear_active()
            raw_seq = str(arguments.get("sequence", "")).strip()
            if raw_seq.isdigit() and int(raw_seq) >= 1:
                self._execute_rewind(before_sequence=int(raw_seq))
            else:
                self.terminal.commit_rows([self.styles.fg("error", f"Invalid rewind target: {_safe(raw_seq or 'empty')}")])
            return
        if isinstance(overlay, InteractiveUiOverlay) and action == TuiOverlayAction.REWIND_CONFIRM:
            self.state.overlays.clear_active()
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
            self._execute_rewind_confirmed(before_sequence=before_seq, restore_mode=restore_mode)
            return
        if isinstance(overlay, InteractiveUiOverlay) and action == TuiOverlayAction.REVOKE_APPROVAL_POLICY:
            self.state.overlays.clear_active()
            self._present_queued_confirmation()
            rule_id = str(arguments.get("rule_id", ""))
            if rule_id:
                self._revoke_permission(rule_id)
            return
        revision = overlay.revision_id
        if outcome.prepare_input:
            descriptors = catalog.get(self, retry=True)
            if not self.catalog_revision:
                catalog.unavailable(self)
                return
            descriptor = next((item for item in descriptors if item.name == action), None)
            if revision != self.catalog_revision or descriptor is None or not descriptor.has_input:
                self.status_line = "Command input unavailable; refresh the catalog"
                return
            if self.state.live_input is not None:
                self.state.live_input = events.LiveInput(name=action, arguments=arguments, revision=revision, source=overlay)
            self.state.overlays.clear_active()
            self._prepare_command_input_async(descriptor, arguments=arguments)
            return
        # The overlay (with its typed inputs) stays mounted until the
        # server accepts: a late 503 must not lose the user's draft. The
        # in-flight marker stops a held Enter from spawning a second call.
        submit_key = f"invoke:{action}@{revision}"
        if submit_key in self.state.in_flight:
            return
        self.state.in_flight.add(submit_key)
        self.status_line = f"Dispatching /{_slash_display(action)}..."
        self._invoke_async(action, arguments, revision, submit_key=submit_key)

    def _resolve_confirmation(self: CoreTuiApp, decision: Literal["allow", "deny"]) -> None:
        """Submit the stored request id's decision; the overlay never lies about it."""
        overlay = self.state.overlays.active
        if not isinstance(overlay, InteractiveConfirmation) or not overlay.request_id:
            self.status_line = "No pending confirmation to resolve"
            return
        # The revision of the envelope that displayed this confirmation.
        revision = overlay.revision_id
        self._submit_gate_resolution(
            overlay.request_id,
            status_line=f"Submitting confirmation {decision}...",
            thread_name="CoreConfirm",
            upgrade_label=f"confirmation {decision}",
            failure_label=f"Confirmation {decision} failed",
            call=lambda session_id, req_id: self.client.confirm(
                session_id,
                req_id,
                decision,
                expected_revision=revision,
            ),
        )

    def _resolve_ask(self: CoreTuiApp, values: Mapping[str, object]) -> None:
        """Submit the stored request id's answers for an interactive ask."""
        ask = self.state.overlays.active
        if not isinstance(ask, InteractiveAsk):
            return
        if not ask.request_id:
            self.status_line = "No pending ask to resolve"
            return
        revision = ask.revision_id
        self._submit_gate_resolution(
            ask.request_id,
            status_line="Submitting answers...",
            thread_name="CoreAskAnswer",
            upgrade_label="ask answer",
            failure_label="Ask answer failed",
            call=lambda session_id, req_id: self.client.answer_ask(
                session_id,
                req_id,
                values,
                expected_revision=revision,
            ),
        )

    def _cancel_ask(self: CoreTuiApp) -> None:
        """Submit cancellation for an interactive ask."""
        ask = self.state.overlays.active
        if not isinstance(ask, InteractiveAsk):
            return
        if not ask.request_id:
            self.status_line = "No pending ask to cancel"
            return
        revision = ask.revision_id
        self._submit_gate_resolution(
            ask.request_id,
            status_line="Cancelling ask...",
            thread_name="CoreAskCancel",
            upgrade_label="ask cancel",
            failure_label="Ask cancel failed",
            call=lambda session_id, req_id: self.client.cancel_ask(
                session_id,
                req_id,
                expected_revision=revision,
            ),
        )

    def _invoke_async(
        self: CoreTuiApp,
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
        token = self._follower.begin_interaction()
        submitted_overlay = self.state.overlays.active
        shown = display_name if display_name else _slash_display(name)
        session_id, generation = self.state.session_id, self._generation

        def finish(status: str, result: CommandResult | None = None) -> None:
            """Hand this command's captured completion to the UI thread once."""
            self.event_queue.put(events.CommandDoneEvent(name=name, status=status, result=result, session_id=session_id, generation=generation))

        def worker() -> None:
            try:
                res = self.client.invoke_command(
                    session_id,
                    name,
                    arguments,
                    expected_revision=revision,
                )
            except Exception as exc:
                self._notify_client_failure(
                    exc,
                    upgrade_label=f"/{shown}",
                    failure_label=f"/{shown} failed",
                    session_id=session_id,
                    generation=generation,
                )
                finish("error")
                if submit_key is not None:
                    self.event_queue.put(events.DecisionDoneEvent(request_id=submit_key, session_id=session_id, generation=generation))
                return
            status = res.status
            if status == "pending_confirmation":
                confirmation = res.confirmation
                if confirmation is not None:
                    self.event_queue.put(
                        events.ConfirmationEvent(confirmation=confirmation, revision_id=revision, session_id=session_id, generation=generation)
                    )
            elif status == "error":
                self._queue_notice(
                    f"/{shown} failed: {res.error or 'error'}",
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
                    self.event_queue.put(events.DecisionDoneEvent(request_id=submit_key, session_id=session_id, generation=generation))
                else:
                    self.event_queue.put(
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
                self.event_queue.put(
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

        self._mark_command_active()
        if self._work.submit("CoreInvoke", worker) is None:
            self._mark_command_finished()

    def _cancel_active_run(self: CoreTuiApp) -> None:
        if not (self.state.working.run_active or self.state.working.commands_in_flight) or self.state.working.cancel_pending:
            return
        self.state.working.cancel_pending = True
        self.status_line = ""
        session_id, generation = self.state.session_id, self._generation

        def worker() -> None:
            try:
                res = self.client.cancel(session_id)
                if not res.cancellation_requested:
                    self.event_queue.put(events.CancelDoneEvent(session_id=session_id, generation=generation))
            except Exception as exc:
                self._queue_notice(f"Cancel error: {exc}", tone="error", session_id=session_id, generation=generation)
                self.event_queue.put(events.CancelDoneEvent(session_id=session_id, generation=generation))

        self._work.submit("CoreCancel", worker)
