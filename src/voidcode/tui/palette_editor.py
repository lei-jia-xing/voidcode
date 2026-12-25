"""Focused TUI helpers for ``/views``, ``/palette`` (M-x), and external ``$EDITOR`` editing."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.sdk import ui
from voidcode.sdk.command_help import command_label, command_usage
from voidcode.sdk.views import (
    MarkdownViewData,
    PluginViewDescriptor,
    UiViewData,
)

from . import catalog, events
from .formatting import safe as _safe
from .input_catalog import _TUI_CONTROLS
from .ui_layout import view_as_ui_data
from .views import (
    InteractiveMarkdown,
    InteractivePalette,
    InteractiveUiOverlay,
    PaletteEntry,
    render_plugin_view,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


def show_views(app: CoreTuiApp, target: str = "") -> None:
    """Fetch all admitted views for the session and open a declarative view inspector."""
    session_id, generation = app.state.session_id, app._generation
    app.set_loading_status("Loading plugin views...")
    client = app.client

    def worker() -> None:
        try:
            snap = client.views(session_id)
            app.event_queue.put(events.ViewsInspectLoadedEvent(views=snap.views, target=target, session_id=session_id, generation=generation))
        except Exception as exc:
            app.event_queue.put(events.ViewsInspectLoadedEvent(views=(), target=target, error=str(exc), session_id=session_id, generation=generation))

    app._work.submit("CoreViewsInspect", worker)


def present_views(app: CoreTuiApp, views: Sequence[PluginViewDescriptor], *, target: str = "") -> None:
    """Render one named view or an index of all session views inside a scrollable overlay."""
    revision = catalog.displayed_revision(app)
    if not views:
        app.terminal.commit_rows([app.styles.fg("dim", "No active plugin views for this session.")])
        return
    if target:
        matches = [v for v in views if f"{v.owner}.{v.name}" == target]
        if not matches:
            matches = [v for v in views if v.name == target]
        if not matches:
            avail = ", ".join(f"{v.owner}.{v.name}" for v in views)
            app.terminal.commit_rows([app.styles.fg("warning", f"View not found: {_safe(target)} (available: {_safe(avail)})")])
            return
        if len(matches) > 1:
            opts = ", ".join(f"{v.owner}.{v.name}" for v in matches)
            app.terminal.commit_rows([app.styles.fg("warning", f"Ambiguous view name {_safe(target)}; use one of: {_safe(opts)}")])
            return
        selected = matches[0]
        parsed = selected.parsed_data
        if isinstance(parsed, MarkdownViewData):
            app.state.overlays.show(InteractiveMarkdown(parsed, revision_id=revision, title=selected.title))
            return
        if (ui_data := view_as_ui_data(parsed)) is not None:
            app.state.overlays.show(InteractiveUiOverlay(ui_data, revision_id=revision, title=selected.title))
            return
        app.terminal.commit_rows(render_plugin_view(selected, app.terminal.content_width, app.styles))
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
    app.state.overlays.show(InteractiveUiOverlay(UiViewData(root=root), revision_id=revision, title="Plugin Views"))


def open_palette(app: CoreTuiApp) -> None:
    """Open the Telescope / Emacs M-x fuzzy command palette."""
    commands = catalog.get(app, retry=True)
    revision = app.catalog_revision
    entries: list[PaletteEntry] = []

    for control in _TUI_CONTROLS:
        if control.name == "palette":
            continue
        chord = (
            app._action_chords.get("theme.picker")
            if control.name == "theme"
            else app._action_chords.get("copy.picker")
            if control.name == "copy"
            else app._action_chords.get("composer.edit")
            if control.name == "edit"
            else app._action_chords.get("thinking.toggle")
            if control.name == "thinking"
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
        if desc.entry is None:
            label = desc.name
            usage = desc.name
        else:
            label = command_label(desc)
            usage = command_usage(desc)
        chord = app._action_chords.get(desc.name)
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

    for view in app.state.live_views:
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

    app.state.overlays.show(InteractivePalette(entries, revision_id=revision, title="Command Palette (M-x)"))


def edit_in_external_editor(app: CoreTuiApp, target: str = "") -> None:
    """Suspend the TUI cleanly and open the composer draft or a workspace file in ``$VISUAL``/``$EDITOR``."""
    editor_cmd = (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or shutil.which("nvim")
        or shutil.which("vim")
        or shutil.which("vi")
        or shutil.which("nano")
    )
    if not editor_cmd:
        app.terminal.commit_rows([app.styles.fg("error", "No external editor found; set $VISUAL or $EDITOR.")])
        return
    try:
        argv = shlex.split(editor_cmd)
    except ValueError as exc:
        app.terminal.commit_rows([app.styles.fg("error", f"Invalid $EDITOR value: {_safe(exc)}")])
        return
    if not argv:
        app.terminal.commit_rows([app.styles.fg("error", "External editor command is empty.")])
        return

    temp_dir: Path | None = None
    temp_path: Path | None = None
    keep_edited_file = False
    try:
        if target:
            candidate = Path(target).expanduser()
            if not candidate.is_absolute():
                base = Path(app._workspace_dir) if app._workspace_dir is not None else Path.cwd()
                candidate = base / candidate
            edit_file_path = candidate.resolve()
        else:
            # A private directory also keeps editor-created backups (or atomic
            # replacements with a different file mode) out of public temp paths.
            temp_dir = Path(tempfile.mkdtemp(prefix="voidcode-draft-"))
            fd, raw_path = tempfile.mkstemp(dir=temp_dir, prefix="draft-", suffix=".md")
            temp_path = Path(raw_path)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(app.composer.value)
            edit_file_path = temp_path

        with app._terminal_read_lock, app.terminal.suspend_for_child():
            completed = subprocess.run([*argv, str(edit_file_path)], check=False)
        if completed.returncode != 0:
            suffix = " · draft kept" if temp_path is not None else ""
            app.status_line = f"Editor exited with code {completed.returncode}{suffix}"
            return
        if temp_path is not None:
            try:
                updated = temp_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                keep_edited_file = True
                app.terminal.commit_rows(
                    [
                        app.styles.fg("error", "Editor result is not UTF-8 · original draft kept"),
                        app.styles.fg("dim", f"Edited file retained at {_safe(str(temp_path))}; save it as UTF-8 to recover."),
                    ]
                )
                return
            except FileNotFoundError:
                app.terminal.commit_rows([app.styles.fg("error", "Editor removed the draft file · original draft kept")])
                return
            except OSError as exc:
                keep_edited_file = True
                app.terminal.commit_rows(
                    [
                        app.styles.fg("error", f"Cannot read edited draft: {_safe(exc)} · original draft kept"),
                        app.styles.fg("dim", f"Recovery directory retained at {_safe(str(temp_dir))}."),
                    ]
                )
                return
            if app.composer.replace_draft_as_edit(updated):
                app._sync_input_completion()
                app.status_line = f"Draft updated from {_safe(argv[0])} ({len(updated)} chars) · undo available"
            else:
                app.status_line = "Draft unchanged"
        else:
            app.status_line = f"Closed {argv[0]} on {_safe(str(edit_file_path))}"
    except OSError as exc:
        app.terminal.commit_rows([app.styles.fg("error", f"Failed to launch editor {_safe(argv[0])}: {_safe(exc)}")])
    finally:
        if temp_dir is not None and not keep_edited_file:
            shutil.rmtree(temp_dir, ignore_errors=True)
