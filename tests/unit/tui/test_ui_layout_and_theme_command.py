"""Declarative UI node layout rendering and interactive /theme command behavior."""

from __future__ import annotations

import re
import time
from pathlib import Path

from rich.color import ColorSystem

from voidcode.config import load_config
from voidcode.sdk import ui
from voidcode.sdk.client import ClientCapabilities, ClientCapability, CommandCatalog
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import PluginViewDescriptor
from voidcode.tui.keys import Key
from voidcode.tui.rendering import live_view_rows
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.theme_picker import InteractiveThemePicker
from voidcode.tui.themes import resolve_theme
from voidcode.tui.ui_layout import InteractiveUiOverlay, render_ui_view
from voidcode.tui.views import OverlayActionSelected, OverlayCancelled, render_plugin_view

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(rows: list[str]) -> str:
    return "\n".join(ANSI_RE.sub("", r) for r in rows)


def test_declarative_ui_renders_all_nodes_responsively_and_safely() -> None:
    tree = ui.panel(
        ui.col(
            ui.row(
                ui.badge("active", highlight="info"),
                ui.spinner("Running checks"),
                ui.key_hint("alt+a", "monitor", action="subagents.monitor"),
                justify="between",
            ),
            ui.divider("Progress"),
            ui.progress(3, 6, label="Tasks", bar_width=10),
            ui.kv(("Owner", "subagents"), ("Mode", "strict")),
            ui.bullets("Item one", "Item two"),
            ui.table(("ColA", "ColB"), (("v1", "v2"),)),
            ui.code("def f():\n    return 1", language="python"),
            ui.diff("a = 1\n", "a = 2\n", path="x.py"),
            ui.when(60, ui.text("WIDE-BRANCH"), otherwise=ui.text("NARROW-BRANCH")),
            ui.text("evil\x1b[31mred\x1b]0;title\x07"),
            ui.spacer(1),
        ),
        title="Overview",
    )
    data = UiViewData(root=tree)
    styles = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight", themes_dir=Path("/nonexistent")))

    wide = _plain(render_ui_view(data, 80, styles, key_resolver=lambda act: "alt+m" if act == "subagents.monitor" else act))
    assert "Overview" in wide
    assert "[active]" in wide
    assert "[alt+m] monitor" in wide
    assert "50%" in wide
    assert "WIDE-BRANCH" in wide
    assert "NARROW-BRANCH" not in wide
    assert "\\x1b[31m" in wide

    narrow = _plain(render_ui_view(data, 40, styles))
    assert "NARROW-BRANCH" in narrow
    assert "WIDE-BRANCH" not in narrow

    no_color_rows = render_ui_view(data, 80, Styles(None))
    assert not any("\x1b" in row for row in no_color_rows)


def test_interactive_ui_overlay_scrolls_and_dispatches_actions() -> None:
    data = UiViewData(
        root=ui.col(*(ui.text(f"Line {i}") for i in range(30))),
        actions=(ui.ViewAction(label="Retry", action="job.retry"), ui.ViewAction(label="Close", action="job.close")),
    )
    overlay = InteractiveUiOverlay(data, revision_id="rev-1", title="Job")
    styles = Styles(None)
    rows = overlay.render_rows(60, styles, max_rows=12)
    assert len(rows) <= 12
    assert isinstance(overlay.handle_key(Key("down")), type(None))
    overlay.handle_key(Key("tab"))
    selected = overlay.handle_key(Key("enter"))
    assert selected == OverlayActionSelected(action="job.close", arguments={})
    assert overlay.handle_key(Key("esc")) == OverlayCancelled()


def test_live_view_rows_renders_ui_and_skips_statusline_placement() -> None:
    live_ui = ui.ui_view(
        owner="build",
        name="status",
        title="Build",
        root=ui.row(ui.badge("ok", highlight="success"), ui.progress(4, 5, label="Compile")),
        live=True,
    )
    status_only = PluginViewDescriptor(
        owner="vcs",
        name="branch",
        title="Branch",
        view_type="status",
        data={"label": "git", "value": "main"},
        live=True,
        placement="statusline",
    )
    rows = live_view_rows((live_ui, status_only), width=80, max_rows=6, styles=Styles(None))
    text = _plain(rows)
    assert "Build" in text
    assert "[ok]" in text
    assert "80%" in text
    assert "git: main" not in text

    direct = _plain(render_plugin_view(live_ui, 80, Styles(None)))
    assert "[ok]" in direct


class _FakeTerminal:
    width = 90
    content_width = 90
    height = 24
    eof = False
    color_system = ColorSystem.TRUECOLOR

    def __init__(self) -> None:
        self.committed: list[str] = []
        self.frames: list[list[str]] = []

    def commit_rows(self, rows: list[str]) -> None:
        self.committed.extend(rows)

    def paint_frame(self, frame) -> None:
        self.frames.append(list(frame.rows))


class _FakeClient:
    capabilities = ClientCapabilities(frozenset({ClientCapability.EMBEDDED}))

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())


def _settle(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("TUI background work did not settle")


def test_theme_command_live_preview_save_revert_and_error(tmp_path: Path) -> None:
    (tmp_path / "voidcode.toml").write_text('schema_version = 1\n\n[model]\nmodel = "openai/gpt-5.2"\n', encoding="utf-8")
    terminal = _FakeTerminal()
    app = CoreTuiApp(
        _FakeClient(),  # type: ignore[arg-type]
        session_id="s1",
        terminal=terminal,  # type: ignore[arg-type]
        workspace_dir=tmp_path,
        tui_config_dir=tmp_path,
        themes_dir=tmp_path / "no-themes",
    )
    assert app.styles.theme_name == "native"

    # Open /theme picker and preview a different theme via down/filter, then Esc reverts.
    assert app._dispatch_slash_command("/theme") is True
    assert isinstance(app.active_overlay, InteractiveThemePicker)
    picker = app.active_overlay
    for ch in "tokyo":
        app._handle_overlay_key(Key(ch, text=ch))
    assert picker.hovered_name == "tokyonight"
    assert app.styles.theme_name == "tokyonight"

    # Render frame to verify live preview card renders without error under tokyonight.
    app._render_frame()
    assert "Preview · tokyonight" in _plain(terminal.frames[-1])

    # First Esc clears filter; second Esc cancels and reverts to native.
    app._handle_overlay_key(Key("esc"))
    assert picker.filter == ""
    app._handle_overlay_key(Key("esc"))
    assert app.active_overlay is None
    assert app.styles.theme_name == "native"

    # Reopen, select void, press Enter -> applies and persists to voidcode.toml while preserving [model].
    assert app._dispatch_slash_command("/theme") is True
    for ch in "void":
        app._handle_overlay_key(Key(ch, text=ch))
    assert app.styles.theme_name == "void"
    app._handle_overlay_key(Key("enter"))
    _settle(app)
    assert app.active_overlay is None
    assert app.styles.theme_name == "void"
    saved = load_config(tmp_path)
    assert saved.tui.theme == "void"
    assert saved.model.model == "openai/gpt-5.2"
    assert "Theme saved: void" in _plain(terminal.committed)

    # Direct /theme <name> switches immediately and persists.
    assert app._dispatch_slash_command("/theme catppuccin-latte") is True
    _settle(app)
    assert app.styles.theme_name == "catppuccin-latte"
    assert load_config(tmp_path).tui.theme == "catppuccin-latte"

    # Unknown theme fails visibly and leaves current theme untouched.
    assert app._dispatch_slash_command("/theme bogus-theme") is True
    assert app.styles.theme_name == "catppuccin-latte"
    assert "Theme unavailable:" in _plain(terminal.committed)
