"""Session switching, inspectors, rewind, and live-input collaborator for ``CoreTuiApp``."""

from __future__ import annotations

import queue
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from voidcode.sdk import ui
from voidcode.sdk._client_common import SessionRow, SessionSearchHit
from voidcode.sdk._client_protocol import ClientCapability
from voidcode.sdk._client_rewind_models import RewindPoint
from voidcode.sdk._client_run_models import ApprovalPolicyListReceipt
from voidcode.sdk.command_help import command_label
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.views import (
    ChoiceOption,
    ChoicesViewData,
    ConfirmationViewData,
    FormViewData,
    MarkdownViewData,
    PluginViewDescriptor,
    UiViewData,
    ViewAction,
    is_read_only_load,
    parse_view_data,
)

from . import catalog, events, operations, palette_editor
from .artifact_viewer import InteractiveArtifactViewer
from .controllers import build_hotkeys_view
from .formatting import (
    model_segment as _model_segment,
)
from .formatting import (
    safe as _safe,
)
from .formatting import (
    unknown_key_overrides as _unknown_key_overrides,
)
from .output_reuse import CopyableSnippet, InteractiveCopyPicker, parse_export_args
from .term_text import escape_terminal_controls
from .trace_view import build_trace_view
from .tui_state import SessionDraft
from .views import (
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveMarkdown,
    InteractiveUiOverlay,
    TuiOverlayAction,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


def positive_rewind_index(value: str) -> int | None:
    if not value.isdecimal():
        return None
    try:
        index = int(value)
    except ValueError:  # Python limits the number of digits accepted by int().
        return None
    return index if index > 0 else None


def _order_session_tree(sessions: Sequence[SessionRow]) -> tuple[tuple[SessionRow, int], ...]:
    """Order sessions depth-first under their ``forked_from_session_id`` parent when present."""
    by_id = {row.session_id: row for row in sessions}
    children: dict[str, list[SessionRow]] = {}
    roots: list[SessionRow] = []
    for row in sessions:
        parent_id = row.forked_from_session_id
        if parent_id is not None and parent_id != row.session_id and parent_id in by_id:
            children.setdefault(parent_id, []).append(row)
        else:
            roots.append(row)

    ordered: list[tuple[SessionRow, int]] = []
    visited: set[str] = set()

    def _visit(node: SessionRow, depth: int) -> None:
        if node.session_id in visited:
            return
        visited.add(node.session_id)
        ordered.append((node, depth))
        for child in children.get(node.session_id, ()):
            _visit(child, depth + 1)

    for root in roots:
        _visit(root, 0)
    for row in sessions:
        _visit(row, 0)
    return tuple(ordered)


def _child_origin(row: SessionRow) -> str:
    return f" (child of {row.parent_session_id[:8]})" if row.parent_session_id is not None else ""


def _session_option_label(row: SessionRow, depth: int, *, current_session_id: str) -> str:
    prefix = "" if depth == 0 else f"{'  ' * (depth - 1)}└ "
    origin = ""
    if row.forked_from_session_id is not None:
        if row.forked_through_sequence is not None:
            origin = f" (from {row.forked_from_session_id[:8]}@seq{row.forked_through_sequence})"
        else:
            origin = f" (from {row.forked_from_session_id[:8]})"
    origin += _child_origin(row)
    current = " [current]" if row.session_id == current_session_id else ""
    archived = " [archived]" if row.archived_at is not None else ""
    return f"{prefix}{row.session_id[:8]}{origin} · turn {row.turn} · {row.summary or row.status}{archived}{current}"


class SessionCoordinator:
    """Coordinate session management, rewind flows, inspections, and interactive view mounting."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app
        self._switch_request = 0

    def request_switch(self, target: str, *, resolve_ref: bool = False) -> None:
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        self._switch_request += 1
        request = self._switch_request
        if target == session_id and not resolve_ref:
            return

        def check() -> None:
            try:
                row = app.client.resolve_session(target, include_archived=False) if resolve_ref else app.client.get_session(target)
                resolved = row.session_id
                error = None
            except Exception as exc:
                resolved = target
                error = str(exc)
            app.event_queue.put(
                events.SessionTargetCheckedEvent(target=resolved, request=request, error=error, session_id=session_id, generation=generation)
            )

        app._work.submit("CoreSessionTarget", check)

    def finish_switch(self, frame: events.SessionTargetCheckedEvent, rows: list[str]) -> None:
        if frame.request != self._switch_request:
            return
        app = self._app
        if frame.error is not None:
            rows.append(app.styles.fg("error", f"Cannot switch sessions: {_safe(frame.error)}. Use /session to choose an available session."))
        elif frame.target != app.state.session_id:
            app._switch_session(frame.target)

    def switch_session(self, session_id: str) -> None:
        """Rebind the follower to another session.

        Each session keeps its own committed cursor, so A -> B -> A replays
        nothing that was already settled in A; in-flight results from the
        previous session are dropped by the generation/session guard.
        """
        app = self._app
        if isinstance(app.state.overlays.active, InteractiveArtifactViewer):
            app.terminal.commit_rows([app.styles.fg("warning", f"Artifact viewer closed on session switch: {app.state.overlays.active.source.uri}")])
        app._artifact_ack_deadline = None
        current_session = app.state.session_id
        if current_session:
            draft = SessionDraft(app.composer.session_draft(), app.state.pending_images.items, app.state.attachment_path)
            if draft.composer is not None or draft.images or draft.attachment_path is not None:
                app.state.session_drafts[current_session] = draft
            else:
                app.state.session_drafts.pop(current_session, None)
        app._follower.new_epoch()
        app._completion.reset_session()
        # Workspace configuration mutations survive session navigation; don't
        # drop its sole terminal receipt when discarding stale session events.
        configuration_done: events.ModelSwitchDoneEvent | events.ThemeSavedEvent | None = None
        while True:
            try:
                frame = app.event_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(frame, (events.ModelSwitchDoneEvent, events.ThemeSavedEvent)):
                configuration_done = frame
        if configuration_done is not None:
            app.event_queue.put(configuration_done)
        app._streams.close_live_input()
        restored_history = app._session_controller.reset_for_switch(session_id, current_history=app.composer.history)
        app.composer.load_history(restored_history)
        restored = app.state.session_drafts.pop(session_id, None)
        app.composer.restore_session_draft(restored.composer if restored is not None else None)
        if restored is not None:
            for image in restored.images:
                app.state.pending_images.add(image)
            app.state.attachment_path = restored.attachment_path
        app._maybe_welcome()
        app._start_event_stream()

    def show_sessions(self, *, include_archived: bool = False) -> None:
        """List sessions off the UI thread; stale results never replace a newer binding."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading sessions...")
        client = app.client

        app._work.submit(
            "CoreSessions",
            lambda: app.event_queue.put(
                operations.list_sessions(client, session_id=session_id, generation=generation, include_archived=include_archived)
            ),
        )

    def search_sessions(self, query: str, *, include_archived: bool = False) -> None:
        """Run full-text FTS5 session search off the UI thread."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status(f"Searching sessions for {query!r}...")
        client = app.client

        app._work.submit(
            "CoreSessionSearch",
            lambda: app.event_queue.put(
                operations.search_sessions(client, query, session_id=session_id, generation=generation, include_archived=include_archived)
            ),
        )

    def change_session_archive(self, target: str | None, *, archived: bool) -> None:
        app = self._app
        session_id, generation, client = app.state.session_id, app._generation, app.client
        app._work.submit(
            "CoreSessionArchive",
            lambda: app.event_queue.put(
                operations.change_session_archive(client, target, archived=archived, session_id=session_id, generation=generation)
            ),
        )

    def show_prune_plan(self, target: str | None) -> None:
        app = self._app
        session_id, generation, client = app.state.session_id, app._generation, app.client

        def load() -> None:
            for notice in operations.inspect_session_prune(client, target, session_id=session_id, generation=generation):
                app.event_queue.put(notice)

        app._work.submit("CoreSessionPrunePlan", load)

    def show_permissions(self) -> None:
        """Load current session approval rules off the UI thread and show status panel."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading permissions...")
        client = app.client

        app._work.submit(
            "CorePermissions",
            lambda: app.event_queue.put(operations.load_permissions(client, session_id=session_id, generation=generation)),
        )

    def show_views(self, target: str = "") -> None:
        palette_editor.show_views(self._app, target)

    def present_views(self, views: Sequence[PluginViewDescriptor], *, target: str = "") -> None:
        palette_editor.present_views(self._app, views, target=target)

    def open_palette(self) -> None:
        palette_editor.open_palette(self._app)

    def edit_in_external_editor(self, target: str = "") -> None:
        palette_editor.edit_in_external_editor(self._app, target)

    def show_hotkeys(self) -> None:
        """Open the interactive keyboard shortcut palette overlay."""
        app = self._app
        commands = catalog.get(app)
        view_data = build_hotkeys_view(
            client_bindings=app._client_key_bindings,
            shortcut_bindings=app._shortcut_bindings,
            shortcut_conflicts=app._shortcut_conflicts,
            unknown_overrides=_unknown_key_overrides(app._tui_keys, commands),
        )
        app.state.overlays.show(InteractiveUiOverlay(view_data, revision_id=catalog.displayed_revision(app), title="Keyboard Shortcuts (/hotkeys)"))

    def show_trace(self) -> None:
        """Load session span trace off the UI thread and present read-only /trace overlay."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading trace...")
        client = app.client

        app._work.submit(
            "CoreTrace",
            lambda: app.event_queue.put(operations.load_trace(client, session_id=session_id, generation=generation)),
        )

    def present_trace(self, report: SessionTraceReport) -> None:
        app = self._app
        catalog.get(app)
        view_data = build_trace_view(report)
        short_sid = _safe(report.session_id[:8]) if report.session_id else "session"
        app.state.overlays.show(
            InteractiveUiOverlay(
                view_data,
                revision_id=catalog.displayed_revision(app),
                title=f"Session Trace (/trace · {short_sid})",
            )
        )

    def show_copy_picker(self) -> None:
        """Load session copyable snippets off the UI thread and open the copy picker."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading copyable outputs...")
        client = app.client

        app._work.submit(
            "CoreCopy",
            lambda: app.event_queue.put(operations.load_copy_snippets(client, session_id=session_id, generation=generation)),
        )

    def present_copy_picker(self, snippets: Sequence[CopyableSnippet]) -> None:
        app = self._app
        if not snippets:
            app.terminal.commit_rows([app.styles.fg("dim", "No copyable code blocks, diffs, or replies in this session yet.")])
            return
        app.state.overlays.show(InteractiveCopyPicker(snippets))

    def _set_thinking_expanded(self, expanded: bool) -> None:
        app = self._app
        app.state.thinking_expanded = expanded
        if expanded:
            app.terminal.commit_rows([app.styles.fg("dim", "Reasoning expanded (live and future turns; /thinking to browse earlier blocks).")])
        else:
            app.terminal.commit_rows([app.styles.fg("dim", "Reasoning collapsed (live and future turns; /thinking to browse earlier blocks).")])

    def toggle_thinking(self) -> None:
        self._set_thinking_expanded(not self._app.state.thinking_expanded)

    def handle_thinking_command(self, arg: str) -> None:
        lowered = arg.casefold()
        if not lowered:
            self.show_thinking()
        elif lowered == "on":
            self._set_thinking_expanded(True)
        elif lowered == "off":
            self._set_thinking_expanded(False)
        elif lowered == "toggle":
            self.toggle_thinking()
        else:
            self._app.terminal.commit_rows([self._app.styles.fg("error", "Usage: /thinking [on|off|toggle] (use /effort for reasoning level)")])

    def show_thinking(self) -> None:
        """Load committed reasoning blocks off the UI thread and open the scrollable viewer."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading reasoning trace...")
        client = app.client
        app._work.submit(
            "CoreThinking",
            lambda: app.event_queue.put(operations.load_thinking_blocks(client, session_id=session_id, generation=generation)),
        )

    def present_thinking(self, blocks: Sequence[events.ThinkingBlock]) -> None:
        app = self._app
        if not blocks:
            app.terminal.commit_rows([app.styles.fg("dim", "No reasoning blocks recorded in this session yet.")])
            return
        sections = [
            f"## Turn event #{block.sequence} ({len(block.reasoning)} chars)\n\n"
            f"{escape_terminal_controls(block.reasoning, preserve_newlines=True, preserve_tabs=True)}"
            for block in reversed(blocks)
        ]
        state_note = "expanded" if app.state.thinking_expanded else "collapsed"
        content = f"_Inline mode: {state_note}. Close this view, then run /thinking on|off to change it._\n\n" + "\n\n---\n\n".join(sections)
        app.state.overlays.show(
            InteractiveMarkdown(
                MarkdownViewData(content=content),
                revision_id=catalog.displayed_revision(app),
                title=f"Reasoning trace (/thinking · {len(blocks)} block(s))",
            )
        )

    def export_transcript(self, arg: str) -> None:
        """Parse /export args and export committed transcript off the UI thread."""
        app = self._app
        try:
            fmt, target_path = parse_export_args(arg)
        except ValueError as exc:
            app.terminal.commit_rows([app.styles.fg("error", f"Export error: {_safe(exc)}")])
            return
        base_dir = (
            Path(app._workspace_dir) if app._workspace_dir is not None and app.client.capabilities.supports(ClientCapability.EMBEDDED) else Path.cwd()
        )
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status(f"Exporting {fmt} transcript...")
        client = app.client

        app._work.submit(
            "CoreExport",
            lambda: app.event_queue.put(
                operations.export_transcript(
                    client,
                    session_id=session_id,
                    fmt=fmt,
                    target_path=target_path,
                    base_dir=base_dir,
                    generation=generation,
                )
            ),
        )

    def revoke_permission(self, rule_id: str) -> None:
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Revoking approval rule...")
        client = app.client

        app._work.submit(
            "CoreRevokePermission",
            lambda: app.event_queue.put(operations.revoke_permission(client, rule_id=rule_id, session_id=session_id, generation=generation)),
        )

    def present_permissions(self, policy: ApprovalPolicyListReceipt) -> None:
        rules = policy.policies
        app = self._app
        commands = catalog.get(app)
        revision = catalog.displayed_revision(app) or (app.state.upgrade.revision_id if app.state.upgrade is not None else "")
        model_label = _model_segment(app.state.upgrade.model if app.state.upgrade is not None else None)
        caps = ", ".join(sorted(cap.value for cap in app.client.capabilities.supported)) or "standard"
        owner_effects: dict[str, set[str]] = {}
        owner_counts: dict[str, int] = {}
        for plugin in app.state.catalog_plugins:
            owner_counts.setdefault(plugin.id, 0)
            owner_effects.setdefault(plugin.id, set())
        for descriptor in commands:
            owner_counts[descriptor.owner] = owner_counts.get(descriptor.owner, 0) + 1
            owner_effects.setdefault(descriptor.owner, set()).update(effect.value for effect in descriptor.effects)

        capability_rows = tuple(
            (
                owner,
                str(owner_counts[owner]),
                ", ".join(sorted(owner_effects[owner])) or "—",
            )
            for owner in sorted(owner_counts, key=lambda name: "" if name == "core" else name)
        )
        nodes: list[ui.UiNode] = [
            ui.row(
                ui.badge(f"Default approval: {policy.approval_mode or 'unknown'}", highlight="warning" if policy.approval_mode == "yolo" else "info"),
                ui.text(f"Capabilities: {caps}", highlight="dim"),
                justify="between",
            ),
            ui.kv(
                ("Read-only restriction", "active" if policy.read_only is True else "inactive" if policy.read_only is False else "unknown"),
                ("Session", app.state.session_id[:12] or "unknown"),
                ("Revision", revision[:12] if revision else "unknown"),
                ("Model", model_label),
            ),
            ui.text("Individual calls can be allowed, require approval, or be denied by tool policy. Read-only restrictions still apply."),
            ui.divider(f"Session Approval Rules ({len(rules)})"),
        ]
        if rules:
            rule_rows = tuple((rule.rule_id[:8], rule.tool_name, rule.pattern or "*") for rule in rules)
            nodes.append(ui.table(("Rule", "Tool", "Scope"), rule_rows))
        else:
            nodes.append(ui.text("No session-specific approval rules.", highlight="dim"))
        nodes.extend(
            (
                ui.divider("Admitted Commands"),
                ui.table(("Owner", "Commands", "Command effects"), capability_rows)
                if capability_rows
                else ui.text("No catalog commands admitted yet.", highlight="dim"),
            )
        )
        actions = tuple(
            ViewAction(
                label=f"Revoke {rule.tool_name} ({rule.pattern or '*'})",
                action=TuiOverlayAction.REVOKE_APPROVAL_POLICY,
                arguments={"rule_id": rule.rule_id},
            )
            for rule in rules
        )
        view_data = UiViewData(root=ui.col(*nodes), actions=actions)
        app.state.overlays.show(InteractiveUiOverlay(view_data, revision_id=revision, title="Permissions & Capabilities"))

    def present_sessions(
        self,
        sessions: list[SessionRow],
        *,
        include_archived: bool = False,
        search_query: str | None = None,
        search_hits: Sequence[SessionSearchHit] = (),
    ) -> None:
        app = self._app
        if search_query is not None:
            if not search_hits:
                app.terminal.commit_rows([app.styles.fg("warning", f"No sessions matching {_safe(search_query)!r}.")])
                return
            options = tuple(
                ChoiceOption(
                    id=hit.session.session_id,
                    label=(
                        f"{hit.session.session_id[:8]}{_child_origin(hit.session)} · turn {hit.session.turn} · "
                        f"[{hit.match_role}@seq{hit.match_sequence}] {hit.snippet[:90]}"
                        + (" [current]" if hit.session.session_id == app.state.session_id else "")
                    ),
                )
                for hit in search_hits
            )
            data = ChoicesViewData(options=options, action=TuiOverlayAction.SWITCH_SESSION, argument_name="session_id")
            overlay = InteractiveChoices(
                data,
                revision_id=catalog.displayed_revision(app),
                title=f"Session Search: {_safe(search_query)}",
            )
            app.state.overlays.show(overlay)
            return
        if not sessions:
            app.terminal.commit_rows([app.styles.fg("warning", "No sessions." if include_archived else "No active sessions.")])
            return
        ordered = _order_session_tree(sessions)
        options = tuple(
            ChoiceOption(
                id=row.session_id,
                label=_session_option_label(row, depth, current_session_id=app.state.session_id),
            )
            for row, depth in ordered
        )
        data = ChoicesViewData(options=options, action=TuiOverlayAction.SWITCH_SESSION, argument_name="session_id")
        overlay = InteractiveChoices(data, revision_id=catalog.displayed_revision(app), title="Sessions" if include_archived else "Active Sessions")
        for idx, (row, _depth) in enumerate(ordered):
            if row.session_id == app.state.session_id:
                overlay.selected_index = idx
                break
        app.state.overlays.show(overlay)

    def create_session(self, *, draft: str | None = None, submit: bool = False) -> None:
        """Create a session off the UI thread, then switch only if still on the same binding."""
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app.status_line = "Creating session..."
        client = app.client

        app._work.submit(
            "CoreCreateSession",
            lambda: app.event_queue.put(operations.create_session(client, session_id=session_id, generation=generation, draft=draft, submit=submit)),
        )

    def show_rewind(self, arg: str = "") -> None:
        """Load rewind points or fork back directly for ``/rewind [turn|last] [--summary]``."""
        app = self._app
        if app.state.working.run_active:
            app.terminal.commit_rows([app.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Esc).")])
            return
        tokens = arg.strip().split()
        carry_summary = False
        remaining: list[str] = []
        for token in tokens:
            if token in ("--summary", "--carry-summary"):
                carry_summary = True
            else:
                remaining.append(token)
        trimmed = " ".join(remaining)
        if trimmed.lower() == "last":
            self.execute_rewind(before_sequence=None, carry_summary=carry_summary)
            return
        turn_index: int | None = None
        if trimmed:
            turn_index = positive_rewind_index(trimmed)
            if turn_index is None:
                app.terminal.commit_rows([app.styles.fg("warning", "Usage: /rewind [turn_index|last] [--summary]")])
                return
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Loading rewind points...")
        client = app.client
        app._work.submit(
            "CoreRewindPoints",
            lambda: app.event_queue.put(
                operations.load_rewind_points(
                    client,
                    session_id=session_id,
                    generation=generation,
                    turn_index=turn_index,
                    carry_summary=carry_summary,
                )
            ),
        )

    def present_rewind_picker(
        self,
        points: Sequence[RewindPoint],
        *,
        turn_index: int | None = None,
        carry_summary: bool = False,
    ) -> None:
        app = self._app
        if not points:
            app.terminal.commit_rows([app.styles.fg("dim", "No user messages to rewind in this session yet.")])
            return
        if turn_index is not None:
            matched = next((point for point in points if point.turn_index == turn_index), None)
            if matched is None:
                app.terminal.commit_rows([app.styles.fg("warning", f"Turn {turn_index} not found; session has {len(points)} user prompt(s).")])
                return
            self.execute_rewind(before_sequence=matched.sequence, carry_summary=carry_summary)
            return
        options: list[ChoiceOption] = []
        for point in reversed(points):
            first_line = " ".join(point.prompt.splitlines()).strip()
            if len(first_line) > 56:
                first_line = f"{first_line[:53]}..."
            img_suffix = f" (+{len(point.images)} image{'s' if len(point.images) != 1 else ''})" if point.images else ""
            seq_val = f"{point.sequence}:summary" if carry_summary else str(point.sequence)
            options.append(
                ChoiceOption(
                    id=seq_val,
                    label=f"Turn {point.turn_index} (seq {point.sequence}) · {first_line or '(empty)'}{img_suffix}",
                )
            )
        data = ChoicesViewData(options=tuple(options), action=TuiOverlayAction.REWIND_SESSION, argument_name="sequence")
        title = "Rewind Session (+ Carry Summary)" if carry_summary else "Rewind Session — Fork Before Prompt"
        app.state.overlays.show(InteractiveChoices(data, revision_id=catalog.displayed_revision(app), title=title))

    def execute_rewind(self, *, before_sequence: int | None, carry_summary: bool = False) -> None:
        app = self._app
        if app.state.working.run_active:
            app.terminal.commit_rows([app.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Esc).")])
            return
        session_id, generation = app.state.session_id, app._generation
        descriptors = catalog.get(app)
        has_snapshots = any(item.name == "snapshots.preview" for item in descriptors)
        revision = catalog.displayed_revision(app)
        app.set_loading_status("Rewinding session...")
        client = app.client
        app._work.submit(
            "CoreRewind",
            lambda: app.event_queue.put(
                operations.prepare_rewind(
                    client,
                    session_id=session_id,
                    generation=generation,
                    before_sequence=before_sequence,
                    check_snapshots=has_snapshots,
                    expected_revision=revision,
                    carry_summary=carry_summary,
                )
            ),
        )

    def present_rewind_file_preview(self, event: events.RewindFilePreviewEvent) -> None:
        app = self._app
        effect_nodes: list[ui.UiNode] = []
        if event.plan is not None:
            eff = event.plan.effects
            if eff.source_active_children or eff.source_active_processes:
                effect_nodes.append(
                    ui.text(
                        f"Source branch still has active work (unaffected by rewind): "
                        f"{len(eff.source_active_children)} subagent(s), {len(eff.source_active_processes)} process(es) — "
                        "switch back to the source branch to stop them if needed.",
                        highlight="warning",
                    )
                )
            adjusted = [a for a in eff.state_actions if a.action != "restored"]
            if adjusted:
                effect_nodes.append(
                    ui.text(
                        "Adjusted plugin state: " + ", ".join(f"{a.owner} ({a.action})" for a in adjusted),
                        highlight="dim",
                    )
                )
            if eff.irreversible_effects:
                ext = ", ".join(f"{e.tool_name} ({'/'.join(e.effects)} x{e.count})" for e in eff.irreversible_effects[:6])
                effect_nodes.append(ui.badge("Irreversible External Side Effects", highlight="warning"))
                effect_nodes.append(ui.text(f"Recorded actions after cut cannot be auto-undone: {ext}", highlight="warning"))
            if eff.external_reads:
                reads = ", ".join(f"{e.tool_name} (x{e.count})" for e in eff.external_reads[:6])
                effect_nodes.append(ui.text(f"Read-only external lookups (unaffected by rewind): {reads}", highlight="dim"))

        snapshot_root: ui.UiNode | None = None
        if event.presentation is not None:
            parsed = parse_view_data(event.presentation.view_type, event.presentation.data)
            if isinstance(parsed, UiViewData):
                snapshot_root = parsed.root

        if effect_nodes and snapshot_root is not None:
            base_root: ui.UiNode = ui.col(*effect_nodes, snapshot_root)
        elif snapshot_root is not None:
            base_root = snapshot_root
        elif effect_nodes:
            base_root = ui.col(*effect_nodes)
        else:
            base_root = ui.text(f"Workspace changes detected after sequence {event.through_sequence}.")

        restorable = event.preview_data.get("restorable_count", 0)
        conflicts = event.preview_data.get("conflict_count", 0)
        actions: list[ViewAction] = []
        if type(restorable) is int and restorable > 0:
            actions.append(
                ViewAction(
                    label=f"Rewind conversation & restore {restorable} file(s)",
                    action=TuiOverlayAction.REWIND_CONFIRM,
                    arguments={"before_sequence": event.before_sequence, "restore": "safe", "carry_summary": event.carry_summary},
                )
            )
        if type(conflicts) is int and conflicts > 0:
            actions.append(
                ViewAction(
                    label=f"Rewind & force-overwrite {conflicts} conflict(s)",
                    action=TuiOverlayAction.REWIND_CONFIRM,
                    arguments={"before_sequence": event.before_sequence, "restore": "force", "carry_summary": event.carry_summary},
                )
            )
        keep_label = "Rewind conversation only (keep workspace files)" if actions else "Confirm rewind & apply managed side-effect rollback"
        actions.append(
            ViewAction(
                label=keep_label,
                action=TuiOverlayAction.REWIND_CONFIRM,
                arguments={"before_sequence": event.before_sequence, "restore": "none", "carry_summary": event.carry_summary},
            )
        )
        overlay_title = (
            f"Rewind Turn (seq {event.before_sequence}) — Effects & Workspace Files"
            if effect_nodes and snapshot_root is not None
            else f"Rewind Turn (seq {event.before_sequence}) — Managed Effects"
            if effect_nodes
            else f"Rewind Turn (seq {event.before_sequence}) — Workspace Files"
        )
        app.state.overlays.show(
            InteractiveUiOverlay(
                UiViewData(root=base_root, actions=tuple(actions)),
                revision_id=catalog.displayed_revision(app),
                title=overlay_title,
            )
        )

    def execute_rewind_confirmed(
        self,
        *,
        before_sequence: int | None,
        restore_mode: Literal["none", "safe", "force"],
        carry_summary: bool = False,
    ) -> None:
        app = self._app
        if app.state.working.run_active:
            app.terminal.commit_rows([app.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Esc).")])
            return
        session_id, generation = app.state.session_id, app._generation
        app.set_loading_status("Rewinding session & workspace..." if restore_mode != "none" else "Rewinding session...")
        client = app.client
        app._work.submit(
            "CoreRewindConfirmed",
            lambda: app.event_queue.put(
                operations.rewind_with_file_restore(
                    client,
                    session_id=session_id,
                    generation=generation,
                    before_sequence=before_sequence,
                    restore_mode=restore_mode,
                    carry_summary=carry_summary,
                )
            ),
        )

    def mount_interactive_view(self, view: PluginViewDescriptor, revision: str, *, from_input: bool = False) -> bool:
        """Mount an interactive or overlay-placed view returned by a command or /views."""
        app = self._app
        data = view.parsed_data
        allow_readonly = from_input or view.placement == "overlay"
        if isinstance(data, MarkdownViewData):
            if not data.actions and not allow_readonly:
                return False
            app.state.overlays.show(InteractiveMarkdown(data, revision_id=revision, title=view.title))
        elif isinstance(data, UiViewData):
            if not data.actions and not allow_readonly:
                return False
            app.state.overlays.show(InteractiveUiOverlay(data, revision_id=revision, title=view.title))
        elif isinstance(data, ChoicesViewData):
            app.state.overlays.show(InteractiveChoices(data, revision_id=revision, title=view.title))
        elif isinstance(data, FormViewData):
            form = InteractiveForm(data, action_schema=app._commands.action_schema(data.action), revision_id=revision, title=view.title)
            self.maybe_load_form_data(form)
            app.state.overlays.show(form)
        elif isinstance(data, ConfirmationViewData):
            app.state.overlays.show(InteractiveConfirmation(data, revision_id=revision))
        else:
            return False
        return True

    def maybe_load_form_data(self, form: InteractiveForm) -> None:
        """Run the declared load_action off the UI thread, exactly when it is read-only."""
        app = self._app
        if not form.load_action:
            return
        load_action = str(form.load_action)
        commands = catalog.get(app, retry=True)
        if not app.catalog_revision:
            catalog.unavailable(app)
            form.load_error = f"Catalog unavailable: {_safe(app.state.catalog_error or 'unknown error')} (retry)"
            return
        catalog_snapshot = CommandCatalog(revision_id=app.catalog_revision, commands=commands)
        if not is_read_only_load(form.view, catalog_snapshot):
            form.load_error = f"load_action '{load_action}' must declare exactly the read effect"
            return

        session_id, generation = app.state.session_id, app._generation
        target = form

        def worker() -> None:
            data: Mapping[str, object] | None = None
            error: str | None = None
            try:
                res = app.client.invoke_command(
                    session_id,
                    load_action,
                    expected_revision=target.revision_id,
                )
                if isinstance(res.data, Mapping):
                    data = res.data
                elif res.error:
                    error = str(res.error)
            except Exception as exc:
                error = str(exc)
            app.event_queue.put(events.FormLoadEvent(form=target, data=data, error=error, session_id=session_id, generation=generation))

        app._work.submit("CoreFormLoad", worker)

    def prepare_command_input_async(self, descriptor: CommandDescriptor, *, arguments: Mapping[str, object] | None = None) -> None:
        """Read optional plugin input off the UI thread without invoking its action."""
        app = self._app
        token = app._follower.begin_interaction()
        session_id, generation, revision = app.state.session_id, app._generation, app.catalog_revision
        owned_arguments = dict(arguments or {})
        # Hidden actions (Alt+A monitor) show their human description, never a
        # raw /dotted id a user could mistake for a slash command.
        shown = command_label(descriptor)
        app.set_loading_status(f"Loading {shown}...")

        app._work.submit(
            "CoreCommandInput",
            lambda: app.event_queue.put(
                operations.command_input(
                    app.client,
                    owner=descriptor.owner,
                    name=descriptor.name,
                    revision=revision,
                    arguments=owned_arguments,
                    token=token,
                    session_id=session_id,
                    generation=generation,
                )
            ),
        )

    def refresh_live_input_async(self) -> None:
        """Re-read the open live view's source once; stale replies never render."""
        app = self._app
        live = app.state.live_input
        if live is None:
            return
        token = app._follower.begin_live()
        session_id, generation = app.state.session_id, app._generation

        app._work.submit(
            "CoreLiveInput",
            lambda: app.event_queue.put(
                operations.live_input(
                    app.client,
                    action=live.name,
                    revision=live.revision,
                    arguments=dict(live.arguments),
                    token=token,
                    session_id=session_id,
                    generation=generation,
                )
            ),
        )

    def arm_live_input(
        self,
        *,
        name: str,
        arguments: Mapping[str, object],
        revision: str,
        refresh_after_ms: int | None,
        source: events.InteractiveOverlay | None,
    ) -> None:
        """Enable polling only from explicit refresh metadata on the open view."""
        app = self._app
        if refresh_after_ms is None:
            app.state.live_input = None
            app.state.live_refresh_at = 0.0
            return
        app.state.live_input = events.LiveInput(name=name, arguments=arguments, revision=revision, source=source, refresh_after_ms=refresh_after_ms)
        app.state.live_refresh_at = time.monotonic() + refresh_after_ms / 1000.0

    def mount_live_view(
        self, view: PluginViewDescriptor, revision: str, *, name: str, arguments: Mapping[str, object], refresh_after_ms: int | None
    ) -> bool:
        """Mount one live view and arm its refresh; empty choices stay open."""
        app = self._app
        if not self.mount_interactive_view(view, revision):
            return False
        app.state.overlays.clear_suspended()
        self.arm_live_input(name=name, arguments=arguments, revision=revision, refresh_after_ms=refresh_after_ms, source=app.state.overlays.active)
        return True
