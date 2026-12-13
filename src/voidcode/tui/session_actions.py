"""Extracted CoreTuiApp behavior: session actions.

Methods are applied to the app through RuntimeActions mixins; the facade stays in
terminal_app.py and owns composition, not these responsibilities.
"""

from __future__ import annotations

import queue
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from voidcode.sdk import ui
from voidcode.sdk._client_common import SessionRow
from voidcode.sdk._client_protocol import ClientCapability
from voidcode.sdk._client_rewind_models import RewindPoint
from voidcode.sdk._client_run_models import ApprovalPolicyRule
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

from . import catalog, events, operations
from .artifact_viewer import (
    InteractiveArtifactViewer,
)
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
from .trace_view import build_trace_view
from .views import (
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveMarkdown,
    InteractivePalette,
    InteractiveUiOverlay,
    PaletteEntry,
    TuiOverlayAction,
    render_plugin_view,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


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


def _session_option_label(row: SessionRow, depth: int, *, current_session_id: str) -> str:
    prefix = "" if depth == 0 else f"{'  ' * (depth - 1)}└ "
    origin = ""
    if row.forked_from_session_id is not None:
        if row.forked_through_sequence is not None:
            origin = f" (from {row.forked_from_session_id[:8]}@seq{row.forked_through_sequence})"
        else:
            origin = f" (from {row.forked_from_session_id[:8]})"
    current = " [current]" if row.session_id == current_session_id else ""
    archived = " [archived]" if row.archived_at is not None else ""
    return f"{prefix}{row.session_id[:8]}{origin} · turn {row.turn} · {row.summary or row.status}{archived}{current}"


class SessionActions:
    def _switch_session(self: CoreTuiApp, session_id: str) -> None:
        """Rebind the follower to another session.

        Each session keeps its own committed cursor, so A -> B -> A replays
        nothing that was already settled in A; in-flight results from the
        previous session are dropped by the generation/session guard.
        """
        if isinstance(self.state.overlays.active, InteractiveArtifactViewer):
            self.terminal.commit_rows(
                [self.styles.fg("warning", f"Artifact viewer closed on session switch: {self.state.overlays.active.source.uri}")]
            )
        self._artifact_ack_deadline = None
        self._follower.new_epoch()
        self._completion.reset_session()
        while True:
            try:
                self.event_queue.get_nowait()
            except queue.Empty:
                break
        self._close_live_input()
        restored_history = self._session_controller.reset_for_switch(session_id, current_history=self.composer.history)
        self.composer.load_history(restored_history)
        self._maybe_welcome()
        self._start_event_stream()

    def _show_sessions(self: CoreTuiApp, *, include_archived: bool = False) -> None:
        """List sessions off the UI thread; stale results never replace a newer binding."""
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading sessions...")
        client = self.client

        self._work.submit(
            "CoreSessions",
            lambda: self.event_queue.put(
                operations.list_sessions(client, session_id=session_id, generation=generation, include_archived=include_archived)
            ),
        )

    def _change_session_archive(self: CoreTuiApp, target: str, *, archived: bool) -> None:
        session_id, generation, client = self.state.session_id, self._generation, self.client
        self._work.submit(
            "CoreSessionArchive",
            lambda: self.event_queue.put(
                operations.change_session_archive(client, target, archived=archived, session_id=session_id, generation=generation)
            ),
        )

    def _show_prune_plan(self: CoreTuiApp, target: str) -> None:
        session_id, generation, client = self.state.session_id, self._generation, self.client

        def load() -> None:
            for notice in operations.inspect_session_prune(client, target, session_id=session_id, generation=generation):
                self.event_queue.put(notice)

        self._work.submit("CoreSessionPrunePlan", load)

    def _show_state_gc_plan(self: CoreTuiApp, raw_days: str) -> None:
        try:
            days = int(raw_days) if raw_days else None
            if days is not None and days < 0:
                raise ValueError
        except ValueError:
            self.terminal.commit_rows([self.styles.fg("error", "Spool age must be a nonnegative number of days.")])
            return
        session_id, generation, client = self.state.session_id, self._generation, self.client
        self._work.submit(
            "CoreStateGcPlan",
            lambda: self.event_queue.put(operations.inspect_state_gc(client, spool_age_days=days, session_id=session_id, generation=generation)),
        )

    def _show_permissions(self: CoreTuiApp) -> None:
        """Load current session approval rules off the UI thread and show status panel."""
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading permissions...")
        client = self.client

        self._work.submit(
            "CorePermissions",
            lambda: self.event_queue.put(operations.load_permissions(client, session_id=session_id, generation=generation)),
        )

    def _show_views(self: CoreTuiApp, target: str = "") -> None:
        """Fetch all admitted views for the session and open a declarative view inspector."""
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading plugin views...")
        client = self.client

        def worker() -> None:
            try:
                snap = client.views(session_id)
                self.event_queue.put(events.ViewsInspectLoadedEvent(views=snap.views, target=target, session_id=session_id, generation=generation))
            except Exception as exc:
                self.event_queue.put(
                    events.ViewsInspectLoadedEvent(views=(), target=target, error=str(exc), session_id=session_id, generation=generation)
                )

        self._work.submit("CoreViewsInspect", worker)

    def _present_views(self: CoreTuiApp, views: Sequence[PluginViewDescriptor], *, target: str = "") -> None:
        """Render one named view or an index of all session views inside a scrollable overlay."""
        from voidcode.sdk.views import FieldsViewData, JsonViewData, NoticeViewData, StatusViewData, TableViewData

        revision = catalog.displayed_revision(self)
        if not views:
            self.terminal.commit_rows([self.styles.fg("dim", "No active plugin views for this session.")])
            return
        if target:
            matches = [v for v in views if f"{v.owner}.{v.name}" == target]
            if not matches:
                matches = [v for v in views if v.name == target]
            if not matches:
                avail = ", ".join(f"{v.owner}.{v.name}" for v in views)
                self.terminal.commit_rows([self.styles.fg("warning", f"View not found: {_safe(target)} (available: {_safe(avail)})")])
                return
            if len(matches) > 1:
                opts = ", ".join(f"{v.owner}.{v.name}" for v in matches)
                self.terminal.commit_rows([self.styles.fg("warning", f"Ambiguous view name {_safe(target)}; use one of: {_safe(opts)}")])
                return
            selected = matches[0]
            parsed = selected.parsed_data
            if isinstance(parsed, MarkdownViewData):
                self.state.overlays.show(InteractiveMarkdown(parsed, revision_id=revision, title=selected.title))
                return
            if isinstance(parsed, UiViewData):
                self.state.overlays.show(InteractiveUiOverlay(parsed, revision_id=revision, title=selected.title))
                return
            if isinstance(parsed, TableViewData):
                self.state.overlays.show(
                    InteractiveUiOverlay(
                        UiViewData(root=ui.table(parsed.columns, parsed.rows)),
                        revision_id=revision,
                        title=selected.title,
                    )
                )
                return
            if isinstance(parsed, FieldsViewData):
                self.state.overlays.show(
                    InteractiveUiOverlay(
                        UiViewData(root=ui.kv(*((r.label, r.value) for r in parsed.rows))),
                        revision_id=revision,
                        title=selected.title,
                    )
                )
                return
            if isinstance(parsed, StatusViewData):
                self.state.overlays.show(
                    InteractiveUiOverlay(
                        UiViewData(root=ui.kv((parsed.label, parsed.value))),
                        revision_id=revision,
                        title=selected.title,
                    )
                )
                return
            if isinstance(parsed, NoticeViewData):
                self.state.overlays.show(
                    InteractiveUiOverlay(
                        UiViewData(root=ui.text(parsed.message)),
                        revision_id=revision,
                        title=selected.title,
                    )
                )
                return
            if isinstance(parsed, JsonViewData):
                self.state.overlays.show(
                    InteractiveUiOverlay(
                        UiViewData(root=ui.code(parsed.preview, language="json")),
                        revision_id=revision,
                        title=selected.title,
                    )
                )
                return
            self.terminal.commit_rows(render_plugin_view(selected, self.terminal.width, self.styles))
            return

        rows_data: list[tuple[str, str, str, str]] = []
        for view in views:
            mode = "statusline" if view.is_statusline else "live" if view.is_live_strip else view.placement
            rows_data.append((f"{view.owner}.{view.name}", view.title, view.view_type, mode))
        root = ui.col(
            ui.text(f"{len(views)} active view(s) — run /views <owner.name> to inspect one in detail.", highlight="dim"),
            ui.table(("View", "Title", "Type", "Placement"), tuple(rows_data)),
            gap=1,
        )
        self.state.overlays.show(InteractiveUiOverlay(UiViewData(root=root), revision_id=revision, title="Plugin Views"))

    def _open_palette(self: CoreTuiApp) -> None:
        """Open the Telescope / Emacs M-x fuzzy command palette."""
        from voidcode.sdk.command_help import command_usage

        from .input_catalog import _TUI_CONTROLS

        commands = catalog.get(self, retry=True)
        revision = self.catalog_revision
        entries: list[PaletteEntry] = []

        for control in _TUI_CONTROLS:
            if control.name == "palette":
                continue
            chord = (
                self._action_chords.get("theme.picker")
                if control.name == "theme"
                else self._action_chords.get("copy.picker")
                if control.name == "copy"
                else self._action_chords.get("composer.edit")
                if control.name == "edit"
                else None
            )
            entries.append(
                PaletteEntry(
                    id=f"control:{control.name}",
                    label=f"/{control.name}",
                    detail=control.summary,
                    category="control",
                    shortcut=chord,
                    preview=f"Usage: /{control.usage}\n{control.summary}",
                    control_name=control.name,
                )
            )

        for desc in commands:
            label = command_label(desc)
            usage = command_usage(desc)
            chord = self._action_chords.get(desc.name)
            first_line = desc.description.partition("\n")[0]
            preview = f"Usage: {usage}\nOwner: {desc.owner}\n{desc.description}"
            entries.append(
                PaletteEntry(
                    id=f"cmd:{desc.name}",
                    label=label,
                    detail=first_line,
                    category="command",
                    shortcut=chord,
                    preview=preview,
                    command=desc,
                )
            )

        for view in self.state.live_views:
            qid = f"{view.owner}.{view.name}"
            entries.append(
                PaletteEntry(
                    id=f"view:{qid}",
                    label=f"view:{qid}",
                    detail=view.title,
                    category="view",
                    preview=f"Inspect active plugin view {qid} ({view.view_type}, placement={view.placement})",
                    view_target=qid,
                )
            )

        self.state.overlays.show(InteractivePalette(entries, revision_id=revision, title="Command Palette (M-x)"))

    def _edit_in_external_editor(self: CoreTuiApp, target: str = "") -> None:
        """Suspend the TUI cleanly and open the composer draft or a workspace file in ``$VISUAL``/``$EDITOR``."""
        import os
        import shlex
        import shutil
        import subprocess
        import tempfile

        editor_cmd = (
            os.environ.get("VISUAL")
            or os.environ.get("EDITOR")
            or shutil.which("nvim")
            or shutil.which("vim")
            or shutil.which("vi")
            or shutil.which("nano")
        )
        if not editor_cmd:
            self.terminal.commit_rows([self.styles.fg("error", "No external editor found; set $VISUAL or $EDITOR.")])
            return
        try:
            argv = shlex.split(editor_cmd)
        except ValueError as exc:
            self.terminal.commit_rows([self.styles.fg("error", f"Invalid $EDITOR value: {_safe(exc)}")])
            return
        if not argv:
            self.terminal.commit_rows([self.styles.fg("error", "External editor command is empty.")])
            return

        edit_file_path: Path | None = None
        temp_path: Path | None = None
        if target:
            candidate = Path(target).expanduser()
            if not candidate.is_absolute():
                base = Path(self._workspace_dir) if self._workspace_dir is not None else Path.cwd()
                candidate = base / candidate
            edit_file_path = candidate.resolve()
        else:
            fd, raw_path = tempfile.mkstemp(prefix="voidcode-draft-", suffix=".md")
            temp_path = Path(raw_path)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(self.composer.value)
            edit_file_path = temp_path

        try:
            with self._terminal_read_lock, self.terminal.suspend_for_child():
                completed = subprocess.run([*argv, str(edit_file_path)], check=False)
            if completed.returncode != 0:
                self.status_line = f"Editor exited with code {completed.returncode}"
                return
            if temp_path is not None:
                updated = temp_path.read_text(encoding="utf-8")
                self.composer.set_text(updated)
                self._sync_input_completion()
                self.status_line = f"Draft updated from {argv[0]} ({len(updated)} chars)"
            else:
                self.status_line = f"Closed {argv[0]} on {_safe(str(edit_file_path))}"
        except OSError as exc:
            self.terminal.commit_rows([self.styles.fg("error", f"Failed to launch editor {_safe(argv[0])}: {_safe(exc)}")])
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _show_hotkeys(self: CoreTuiApp) -> None:
        """Open the interactive keyboard shortcut palette overlay."""
        commands = catalog.get(self)
        view_data = build_hotkeys_view(
            client_bindings=self._client_key_bindings,
            shortcut_bindings=self._shortcut_bindings,
            shortcut_conflicts=self._shortcut_conflicts,
            unknown_overrides=_unknown_key_overrides(self._tui_keys, commands),
        )
        self.state.overlays.show(InteractiveUiOverlay(view_data, revision_id=catalog.displayed_revision(self), title="Keyboard Shortcuts (/hotkeys)"))

    def _show_trace(self: CoreTuiApp) -> None:
        """Load session span trace off the UI thread and present read-only /trace overlay."""
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading trace...")
        client = self.client

        self._work.submit(
            "CoreTrace",
            lambda: self.event_queue.put(operations.load_trace(client, session_id=session_id, generation=generation)),
        )

    def _present_trace(self: CoreTuiApp, report: SessionTraceReport) -> None:
        catalog.get(self)
        view_data = build_trace_view(report)
        short_sid = _safe(report.session_id[:8]) if report.session_id else "session"
        self.state.overlays.show(
            InteractiveUiOverlay(
                view_data,
                revision_id=catalog.displayed_revision(self),
                title=f"Session Trace (/trace · {short_sid})",
            )
        )

    def _show_copy_picker(self: CoreTuiApp) -> None:
        """Load session copyable snippets off the UI thread and open the copy picker."""
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading copyable outputs...")
        client = self.client

        self._work.submit(
            "CoreCopy",
            lambda: self.event_queue.put(operations.load_copy_snippets(client, session_id=session_id, generation=generation)),
        )

    def _present_copy_picker(self: CoreTuiApp, snippets: Sequence[CopyableSnippet]) -> None:
        if not snippets:
            self.terminal.commit_rows([self.styles.fg("dim", "No copyable code blocks, diffs, or replies in this session yet.")])
            return
        self.state.overlays.show(InteractiveCopyPicker(snippets))

    def _export_transcript(self: CoreTuiApp, arg: str) -> None:
        """Parse /export args and export committed transcript off the UI thread."""
        try:
            fmt, target_path = parse_export_args(arg)
        except ValueError as exc:
            self.terminal.commit_rows([self.styles.fg("error", f"Export error: {_safe(exc)}")])
            return
        base_dir = (
            Path(self._workspace_dir)
            if self._workspace_dir is not None and self.client.capabilities.supports(ClientCapability.EMBEDDED)
            else Path.cwd()
        )
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status(f"Exporting {fmt} transcript...")
        client = self.client

        self._work.submit(
            "CoreExport",
            lambda: self.event_queue.put(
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

    def _revoke_permission(self: CoreTuiApp, rule_id: str) -> None:
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Revoking approval rule...")
        client = self.client

        self._work.submit(
            "CoreRevokePermission",
            lambda: self.event_queue.put(operations.revoke_permission(client, rule_id=rule_id, session_id=session_id, generation=generation)),
        )

    def _present_permissions(self: CoreTuiApp, rules: Sequence[ApprovalPolicyRule]) -> None:
        commands = catalog.get(self)
        revision = catalog.displayed_revision(self) or (self.state.upgrade.revision_id if self.state.upgrade is not None else "")
        model_label = _model_segment(self.state.upgrade.model if self.state.upgrade is not None else None)
        caps = ", ".join(sorted(cap.value for cap in self.client.capabilities.supported)) or "standard"
        owner_effects: dict[str, set[str]] = {}
        owner_counts: dict[str, int] = {}
        for plugin in self.state.catalog_plugins:
            owner_counts.setdefault(plugin.id, 0)
            owner_effects.setdefault(plugin.id, set())
        for descriptor in commands:
            owner_counts[descriptor.owner] = owner_counts.get(descriptor.owner, 0) + 1
            owner_effects.setdefault(descriptor.owner, set()).update(effect.value for effect in descriptor.effects)

        capability_rows = tuple(
            (
                owner,
                str(owner_counts[owner]),
                ", ".join(sorted(owner_effects[owner])) or ("tools/hooks" if owner_counts[owner] == 0 else "read"),
            )
            for owner in sorted(owner_counts, key=lambda name: "" if name == "core" else name)
        )
        nodes: list[ui.UiNode] = [
            ui.row(
                ui.badge("strict" if not rules else f"{len(rules)} allowed", highlight="info" if not rules else "warning"),
                ui.text(f"Capabilities: {caps}", highlight="dim"),
                justify="between",
            ),
            ui.kv(
                ("Session", self.state.session_id[:12] or "unknown"),
                ("Revision", revision[:12] if revision else "unknown"),
                ("Model", model_label),
            ),
            ui.divider("Admitted Capabilities"),
            ui.table(("Owner", "Commands", "Effects"), capability_rows)
            if capability_rows
            else ui.text("No catalog commands admitted yet.", highlight="dim"),
            ui.divider("Session Approval Rules"),
        ]
        if rules:
            rule_rows = tuple((rule.rule_id[:8], rule.tool_name, rule.pattern or "*") for rule in rules)
            nodes.append(ui.table(("Rule", "Tool", "Scope"), rule_rows))
        else:
            nodes.append(ui.text("No session approval policies granted; mutating tools require confirmation.", highlight="dim"))
        actions = tuple(
            ViewAction(
                label=f"Revoke {rule.tool_name} ({rule.pattern or '*'})",
                action=TuiOverlayAction.REVOKE_APPROVAL_POLICY,
                arguments={"rule_id": rule.rule_id},
            )
            for rule in rules
        )
        view_data = UiViewData(root=ui.col(*nodes), actions=actions)
        self.state.overlays.show(InteractiveUiOverlay(view_data, revision_id=revision, title="Permissions & Capabilities"))

    def _present_sessions(self: CoreTuiApp, sessions: list[SessionRow], *, include_archived: bool = False) -> None:
        if not sessions:
            self.terminal.commit_rows([self.styles.fg("warning", "No sessions." if include_archived else "No active sessions.")])
            return
        ordered = _order_session_tree(sessions)
        options = tuple(
            ChoiceOption(
                id=row.session_id,
                label=_session_option_label(row, depth, current_session_id=self.state.session_id),
            )
            for row, depth in ordered
        )
        data = ChoicesViewData(options=options, action=TuiOverlayAction.SWITCH_SESSION, argument_name="session_id")
        overlay = InteractiveChoices(data, revision_id=catalog.displayed_revision(self), title="Sessions" if include_archived else "Active Sessions")
        for idx, (row, _depth) in enumerate(ordered):
            if row.session_id == self.state.session_id:
                overlay.selected_index = idx
                break
        self.state.overlays.show(overlay)

    def _create_session(self: CoreTuiApp) -> None:
        """Create a session off the UI thread, then switch only if still on the same binding."""
        session_id, generation = self.state.session_id, self._generation
        self.status_line = "Creating session..."
        client = self.client

        self._work.submit(
            "CoreCreateSession",
            lambda: self.event_queue.put(operations.create_session(client, session_id=session_id, generation=generation)),
        )

    def _show_rewind(self: CoreTuiApp, arg: str = "") -> None:
        """Load rewind points or fork back directly for ``/rewind [turn|last]``."""
        if self.state.working.run_active:
            self.terminal.commit_rows([self.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Ctrl+C).")])
            return
        trimmed = arg.strip()
        if trimmed.lower() == "last":
            self._execute_rewind(before_sequence=None)
            return
        turn_index: int | None = None
        if trimmed:
            if not trimmed.isdigit() or int(trimmed) < 1:
                self.terminal.commit_rows([self.styles.fg("warning", "Usage: /rewind [turn_index|last]")])
                return
            turn_index = int(trimmed)
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Loading rewind points...")
        client = self.client
        self._work.submit(
            "CoreRewindPoints",
            lambda: self.event_queue.put(operations.load_rewind_points(client, session_id=session_id, generation=generation, turn_index=turn_index)),
        )

    def _present_rewind_picker(self: CoreTuiApp, points: Sequence[RewindPoint], *, turn_index: int | None = None) -> None:
        if not points:
            self.terminal.commit_rows([self.styles.fg("dim", "No user messages to rewind in this session yet.")])
            return
        if turn_index is not None:
            matched = next((point for point in points if point.turn_index == turn_index), None)
            if matched is None:
                self.terminal.commit_rows([self.styles.fg("warning", f"Turn {turn_index} not found; session has {len(points)} user prompt(s).")])
                return
            self._execute_rewind(before_sequence=matched.sequence)
            return
        options: list[ChoiceOption] = []
        for point in reversed(points):
            first_line = " ".join(point.prompt.splitlines()).strip()
            if len(first_line) > 56:
                first_line = f"{first_line[:53]}..."
            img_suffix = f" (+{len(point.images)} image{'s' if len(point.images) != 1 else ''})" if point.images else ""
            options.append(
                ChoiceOption(
                    id=str(point.sequence),
                    label=f"Turn {point.turn_index} (seq {point.sequence}) · {first_line or '(empty)'}{img_suffix}",
                )
            )
        data = ChoicesViewData(options=tuple(options), action=TuiOverlayAction.REWIND_SESSION, argument_name="sequence")
        self.state.overlays.show(InteractiveChoices(data, revision_id=catalog.displayed_revision(self), title="Rewind Session — Fork Before Prompt"))

    def _execute_rewind(self: CoreTuiApp, *, before_sequence: int | None) -> None:
        if self.state.working.run_active:
            self.terminal.commit_rows([self.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Ctrl+C).")])
            return
        session_id, generation = self.state.session_id, self._generation
        descriptors = catalog.get(self)
        has_snapshots = any(item.name == "snapshots.preview" for item in descriptors)
        revision = catalog.displayed_revision(self)
        self.set_loading_status("Rewinding session...")
        client = self.client
        self._work.submit(
            "CoreRewind",
            lambda: self.event_queue.put(
                operations.prepare_rewind(
                    client,
                    session_id=session_id,
                    generation=generation,
                    before_sequence=before_sequence,
                    check_snapshots=has_snapshots,
                    expected_revision=revision,
                )
            ),
        )

    def _present_rewind_file_preview(self: CoreTuiApp, event: events.RewindFilePreviewEvent) -> None:
        effect_nodes: list[ui.UiNode] = []
        if event.plan is not None:
            eff = event.plan.effects
            if eff.forked_children:
                items = [f"{c.logical_child_id[:8]} -> cut seq {c.through_sequence} ({c.status})" for c in eff.forked_children[:6]]
                if len(eff.forked_children) > 6:
                    items.append(f"... +{len(eff.forked_children) - 6} more")
                effect_nodes.append(ui.badge(f"Cascade fork {len(eff.forked_children)} subagent(s)", highlight="info"))
                effect_nodes.append(ui.bullets(*items))
            if eff.pruned_children:
                pruned = [f"{cid[:8]} (spawned after seq {event.through_sequence})" for cid in eff.pruned_children[:6]]
                if len(eff.pruned_children) > 6:
                    pruned.append(f"... +{len(eff.pruned_children) - 6} more")
                effect_nodes.append(ui.text(f"Exclude {len(eff.pruned_children)} post-cut child session(s):", highlight="warning"))
                effect_nodes.append(ui.bullets(*pruned))
            if eff.cancelled_children or eff.cancelled_processes:
                effect_nodes.append(
                    ui.text(
                        f"Auto-cancel active work before fork: {len(eff.cancelled_children)} subagent(s), {len(eff.cancelled_processes)} process(es)",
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
                    arguments={"before_sequence": event.before_sequence, "restore": "safe"},
                )
            )
        if type(conflicts) is int and conflicts > 0:
            actions.append(
                ViewAction(
                    label=f"Rewind & force-overwrite {conflicts} conflict(s)",
                    action=TuiOverlayAction.REWIND_CONFIRM,
                    arguments={"before_sequence": event.before_sequence, "restore": "force"},
                )
            )
        keep_label = "Rewind conversation only (keep workspace files)" if actions else "Confirm rewind & apply managed side-effect rollback"
        actions.append(
            ViewAction(
                label=keep_label,
                action=TuiOverlayAction.REWIND_CONFIRM,
                arguments={"before_sequence": event.before_sequence, "restore": "none"},
            )
        )
        overlay_title = (
            f"Rewind Turn (seq {event.before_sequence}) — Effects & Workspace Files"
            if effect_nodes and snapshot_root is not None
            else f"Rewind Turn (seq {event.before_sequence}) — Managed Effects"
            if effect_nodes
            else f"Rewind Turn (seq {event.before_sequence}) — Workspace Files"
        )
        self.state.overlays.show(
            InteractiveUiOverlay(
                UiViewData(root=base_root, actions=tuple(actions)),
                revision_id=catalog.displayed_revision(self),
                title=overlay_title,
            )
        )

    def _execute_rewind_confirmed(self: CoreTuiApp, *, before_sequence: int | None, restore_mode: Literal["none", "safe", "force"]) -> None:
        if self.state.working.run_active:
            self.terminal.commit_rows([self.styles.fg("warning", "Cannot rewind while a run is active; stop the run first (Ctrl+C).")])
            return
        session_id, generation = self.state.session_id, self._generation
        self.set_loading_status("Rewinding session & workspace..." if restore_mode != "none" else "Rewinding session...")
        client = self.client
        self._work.submit(
            "CoreRewindConfirmed",
            lambda: self.event_queue.put(
                operations.rewind_with_file_restore(
                    client,
                    session_id=session_id,
                    generation=generation,
                    before_sequence=before_sequence,
                    restore_mode=restore_mode,
                )
            ),
        )

    def _mount_interactive_view(self: CoreTuiApp, view: PluginViewDescriptor, revision: str, *, from_input: bool = False) -> bool:
        """Mount an interactive or overlay-placed view returned by a command or /views."""
        data = view.parsed_data
        allow_readonly = from_input or view.placement == "overlay"
        if isinstance(data, MarkdownViewData):
            if not data.actions and not allow_readonly:
                return False
            self.state.overlays.show(InteractiveMarkdown(data, revision_id=revision, title=view.title))
        elif isinstance(data, UiViewData):
            if not data.actions and not allow_readonly:
                return False
            self.state.overlays.show(InteractiveUiOverlay(data, revision_id=revision, title=view.title))
        elif isinstance(data, ChoicesViewData):
            self.state.overlays.show(InteractiveChoices(data, revision_id=revision, title=view.title))
        elif isinstance(data, FormViewData):
            form = InteractiveForm(data, action_schema=self._action_schema(data.action), revision_id=revision, title=view.title)
            self._maybe_load_form_data(form)
            self.state.overlays.show(form)
        elif isinstance(data, ConfirmationViewData):
            self.state.overlays.show(InteractiveConfirmation(data, revision_id=revision))
        else:
            return False
        return True

    def _maybe_load_form_data(self: CoreTuiApp, form: InteractiveForm) -> None:
        """Run the declared load_action off the UI thread, exactly when it is read-only."""
        if not form.load_action:
            return
        load_action = str(form.load_action)
        commands = catalog.get(self, retry=True)
        if not self.catalog_revision:
            catalog.unavailable(self)
            form.load_error = f"Catalog unavailable: {_safe(self.state.catalog_error or 'unknown error')} (retry)"
            return
        catalog_snapshot = CommandCatalog(revision_id=self.catalog_revision, commands=commands)
        if not is_read_only_load(form.view, catalog_snapshot):
            form.load_error = f"load_action '{load_action}' must declare exactly the read effect"
            return

        session_id, generation = self.state.session_id, self._generation
        target = form

        def worker() -> None:
            data: Mapping[str, object] | None = None
            error: str | None = None
            try:
                res = self.client.invoke_command(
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
            self.event_queue.put(events.FormLoadEvent(form=target, data=data, error=error, session_id=session_id, generation=generation))

        self._work.submit("CoreFormLoad", worker)

    def _prepare_command_input_async(self: CoreTuiApp, descriptor: CommandDescriptor, *, arguments: Mapping[str, object] | None = None) -> None:
        """Read optional plugin input off the UI thread without invoking its action."""
        token = self._follower.begin_interaction()
        session_id, generation, revision = self.state.session_id, self._generation, self.catalog_revision
        owned_arguments = dict(arguments or {})
        # Hidden actions (Alt+A monitor) show their human description, never a
        # raw /dotted id a user could mistake for a slash command.
        shown = command_label(descriptor)
        self.set_loading_status(f"Loading {shown}...")

        self._work.submit(
            "CoreCommandInput",
            lambda: self.event_queue.put(
                operations.command_input(
                    self.client,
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

    def _refresh_live_input_async(self: CoreTuiApp) -> None:
        """Re-read the open live view's source once; stale replies never render."""
        live = self.state.live_input
        if live is None:
            return
        token = self._follower.begin_live()
        session_id, generation = self.state.session_id, self._generation

        self._work.submit(
            "CoreLiveInput",
            lambda: self.event_queue.put(
                operations.live_input(
                    self.client,
                    action=live.name,
                    revision=live.revision,
                    arguments=dict(live.arguments),
                    token=token,
                    session_id=session_id,
                    generation=generation,
                )
            ),
        )

    def _arm_live_input(
        self: CoreTuiApp,
        *,
        name: str,
        arguments: Mapping[str, object],
        revision: str,
        refresh_after_ms: int | None,
        source: events.InteractiveOverlay | None,
    ) -> None:
        """Enable polling only from explicit refresh metadata on the open view."""
        if refresh_after_ms is None:
            self.state.live_input = None
            self.state.live_refresh_at = 0.0
            return
        self.state.live_input = events.LiveInput(name=name, arguments=arguments, revision=revision, source=source, refresh_after_ms=refresh_after_ms)
        self.state.live_refresh_at = time.monotonic() + refresh_after_ms / 1000.0

    def _mount_live_view(
        self: CoreTuiApp, view: PluginViewDescriptor, revision: str, *, name: str, arguments: Mapping[str, object], refresh_after_ms: int | None
    ) -> bool:
        """Mount one live view and arm its refresh; empty choices stay open."""
        if not self._mount_interactive_view(view, revision):
            return False
        self.state.overlays.clear_suspended()
        self._arm_live_input(name=name, arguments=arguments, revision=revision, refresh_after_ms=refresh_after_ms, source=self.state.overlays.active)
        return True
