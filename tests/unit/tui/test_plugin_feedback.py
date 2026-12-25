"""Tests for Stage B plugin→TUI feedback channels, live strips, keymaps, and hot reload."""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from rich.color import ColorSystem

from tests.fixtures.tui_stubs import StubClient, StubTerminal, settle_app
from tests.fixtures.tui_stubs import make_stream_event as _make_event
from voidcode.config import parse_config
from voidcode.sdk import ui
from voidcode.sdk._client_common import StreamEvent
from voidcode.sdk._client_frames import EventFrame
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandDescriptor,
    CommandPresentation,
    CommandResult,
    PluginCatalogEntry,
)
from voidcode.sdk.views import (
    ComponentStyle,
    ConfirmationUIType,
    MarkdownViewData,
    NoticeViewData,
    PluginViewDescriptor,
    StatusViewData,
    UiViewData,
    ViewAction,
    ViewData,
    ViewPlacement,
    ViewsSnapshot,
)
from voidcode.tui import events
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.controllers import build_hotkeys_view
from voidcode.tui.formatting import (
    command_result_rows,
    resolve_keymaps,
    unknown_key_overrides,
)
from voidcode.tui.keys import Key
from voidcode.tui.rendering import live_view_rows
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.themes import resolve_theme
from voidcode.tui.ui_layout import InteractiveUiOverlay, render_ui_view
from voidcode.tui.view_overlays import scroll_offset_for_key


def _app(client: StubClient | None = None, *, workspace_dir: Path | None = None) -> CoreTuiApp:
    return CoreTuiApp(
        client or StubClient(),
        session_id="s1",
        terminal=StubTerminal(width=90, chrome_only=True),
        workspace_dir=workspace_dir,
    )


def _event(sequence: int, event_type: str, **payload: object) -> StreamEvent:
    return _make_event(sequence, event_type, session_id="s1", run_id="run-1", revision_id="rev-1", source="core", actor="system", **payload)


def _view(
    owner: str,
    name: str,
    title: str,
    view_type: ConfirmationUIType,
    data: ViewData,
    *,
    placement: ViewPlacement = "auto",
    live: bool = False,
    live_action: ViewAction | None = None,
) -> PluginViewDescriptor:
    return PluginViewDescriptor(
        owner=owner,
        name=name,
        title=title,
        view_type=view_type,
        data=asdict(data),
        placement=placement,
        live=live,
        live_action=live_action,
    )


def test_plugin_notice_ephemeral_and_durable_rendering() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(
        app,
        _event(1, "core.plugin_notice", owner="plan", level="info", message="Draft saved", ephemeral=True),
        rows,
    )
    assert rows == []
    assert app.status_line == "[plan] Draft saved"

    handle_stream_event(
        app,
        _event(
            2,
            "core.plugin_notice",
            owner="plan",
            level="success",
            message="Plan approved and executed",
            ephemeral=False,
            detail_uri="local://plans/01-demo.md",
        ),
        rows,
    )
    assert len(rows) == 1
    assert "[plan]" in rows[0]
    assert "Plan approved and executed" in rows[0]
    assert "local://plans/01-demo.md" in rows[0]


def test_hook_invoked_renders_failed_and_noted_only() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "core.hook_invoked", owner="lint", kind="post_tool", outcome="silent"), rows)
    assert rows == []

    handle_stream_event(app, _event(2, "core.hook_invoked", owner="lint", kind="post_tool", outcome="noted", note="formatted 2 files"), rows)
    handle_stream_event(app, _event(3, "core.hook_invoked", owner="lint", kind="pre_tool", outcome="failed", failure="exit 1"), rows)

    assert any("[hook:lint]" in row and "formatted 2 files" in row for row in rows)
    assert any("[hook:lint]" in row and "pre_tool failed: exit 1" in row for row in rows)


def test_plugin_event_refreshes_live_views_and_idle_polling_stops_for_statusline_only() -> None:
    status_view = _view("plan", "mode", "Mode", "status", StatusViewData(label="Plan", value="draft"), placement="statusline")
    strip_view = _view(
        "subagents",
        "status",
        "Subagents",
        "notice",
        NoticeViewData(message="2 running", level="info"),
        placement="live",
        live_action=ViewAction(label="monitor", action="subagents.monitor", prepare_input=True),
    )

    class _ViewClient(StubClient):
        def __init__(self) -> None:
            super().__init__()
            self.views_calls = 0
            self.current_views: tuple[PluginViewDescriptor, ...] = (status_view,)

        def views(self, session_id: str) -> ViewsSnapshot:
            self.views_calls += 1
            return ViewsSnapshot(revision_id=self.revision_id, views=self.current_views)

    client = _ViewClient()
    app = _app(client)
    settle_app(app)
    client.views_calls = 0

    # A plugin.* stream event triggers an async live-view refresh.
    stream_ev = _event(1, "plugin.plan.updated", mode="draft")
    app.event_queue.put(events.StreamEventEvent(frame=EventFrame(session_id="s1", event=stream_ev), session_id="s1", generation=0))
    settle_app(app)

    assert client.views_calls >= 1
    assert app.state.live_views == (status_view,)
    # Statusline-only views must NOT arm 1 Hz idle polling.
    assert app._live_views_armed() is False
    assert app.state.live_views_refresh_at == 0.0

    # Coalescing: a refresh requested while inflight marks dirty and drains once loaded.
    client.views_calls = 0
    app.state.live_views_inflight = True
    app._refresh_live_views()
    assert app.state.live_views_dirty is True
    app.event_queue.put(events.LiveViewsLoadedEvent(views=(status_view,), revision_id="rev-1", session_id="s1", generation=0))
    settle_app(app)
    assert client.views_calls == 1
    assert app.state.live_views_dirty is False

    # Switching to a live strip view arms polling.
    client.current_views = (status_view, strip_view)
    app.event_queue.put(events.LiveViewsLoadedEvent(views=client.current_views, revision_id="rev-1", session_id="s1", generation=0))
    app._drain_events()
    assert app._live_views_armed() is True
    assert app.state.live_views_refresh_at > 0.0


def test_statusline_uses_parsed_view_style_and_notice_level() -> None:
    styles = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight"))
    status_view = _view(
        "plan",
        "mode",
        "Plan",
        "status",
        StatusViewData(label="Plan", value="draft", style=ComponentStyle(highlight="warning")),
        placement="statusline",
    )
    notice_view = _view(
        "guard",
        "alert",
        "Guard",
        "notice",
        NoticeViewData(message="blocked", level="error"),
        placement="statusline",
    )
    chrome = resolve_chrome(parse_config({"tui": {"statusline": {"segments": ["plugin:plan.mode", "plugin:guard.alert"]}}}).tui)
    snap = StatuslineSnapshot(
        chrome=chrome,
        upgrade=None,
        client=StubClient(),
        session_id="s1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=None,
        cumulative_input_tokens=0,
        cumulative_output_tokens=0,
        run_active=False,
        gate_open=False,
        shell_input=False,
        live_views=(status_view, notice_view),
        custom_configured=True,
    )
    row = render_statusline_row(snap, width=100, styles=styles)
    assert "Plan: draft" in row
    assert "blocked" in row


def test_live_view_rows_renders_notice_markdown_and_dynamic_chord_hint() -> None:
    styles = Styles(None)
    notice_view = _view(
        "ci",
        "build",
        "Build",
        "notice",
        NoticeViewData(message="Tests failing", level="error"),
        placement="live",
        live_action=ViewAction(label="open log", action="ci.open"),
    )
    md_view = _view(
        "notes",
        "pin",
        "Pin",
        "markdown",
        MarkdownViewData(content="# Focus\nRefactor picker"),
        placement="live",
    )
    rows = live_view_rows(
        (notice_view, md_view),
        width=90,
        max_rows=10,
        styles=styles,
        key_resolver=lambda action: "Alt+M" if action == "live_view.open" else action,
    )
    joined = "\n".join(rows)
    assert "Tests failing" in joined
    assert "Alt+M" in joined and "open log" in joined
    assert "Focus" in joined


def test_live_view_open_action_invokes_declared_live_action() -> None:
    strip_view = _view(
        "subagents",
        "status",
        "Subagents",
        "notice",
        NoticeViewData(message="1 running", level="info"),
        placement="live",
        live_action=ViewAction(label="monitor", action="subagents.monitor", prepare_input=True),
    )
    monitor_cmd = CommandDescriptor(name="subagents.monitor", description="Inspect subagents", owner="subagents")
    prepared: list[tuple[str, dict[str, Any]]] = []

    class _CatalogClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(revision_id="rev-1", commands=(monitor_cmd,), plugins=(PluginCatalogEntry(id="subagents"),))

    app = _app(_CatalogClient())
    app.state.live_views = (strip_view,)
    app._prepare_command_input_async = lambda desc, *, arguments=None: prepared.append((desc.name, dict(arguments or {})))  # type: ignore[method-assign]

    app._handle_composer_key(Key("alt+l"))
    assert prepared == [("subagents.monitor", {})]


def test_ui_overlay_spinner_and_vim_scrolling() -> None:
    styles = Styles(None)
    view = UiViewData(root=ui.spinner("Running checks"))
    overlay = InteractiveUiOverlay(view, title="Live", revision_id="rev-1")
    rows_a = overlay.render_rows(60, styles, spinner_char="⠋")
    rows_b = overlay.render_rows(60, styles, spinner_char="⠙")
    assert any("⠋ Running checks" in row for row in rows_a)
    assert any("⠙ Running checks" in row for row in rows_b)

    assert scroll_offset_for_key("j", 0, 10) == 1
    assert scroll_offset_for_key("k", 3, 10) == 2
    assert scroll_offset_for_key("G", 0, 10) == 10
    assert scroll_offset_for_key("g", 7, 10) == 0


def test_hotkeys_omits_dead_ctrl_l_and_reports_unknown_overrides() -> None:
    cmd = CommandDescriptor(name="plan", description="Toggle plan mode", owner="plan")
    overrides: dict[str, str] = {"alt+z": "nonexistent.cmd"}
    bindings, conflicts, client_bindings, _ = resolve_keymaps((cmd,), overrides=overrides)
    unknown = unknown_key_overrides(overrides, (cmd,))
    assert unknown == {"alt+z": "nonexistent.cmd"}

    view = build_hotkeys_view(
        client_bindings=client_bindings,
        shortcut_bindings=bindings,
        shortcut_conflicts=conflicts,
        unknown_overrides=unknown,
    )
    rendered = "\n".join(render_ui_view(view, 90, Styles(None)))
    assert not re.search(r"\bCtrl\+L\b", rendered, re.IGNORECASE)
    assert "nonexistent.cmd" in rendered


def test_permissions_includes_commandless_catalog_plugins() -> None:
    class _PluginClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(
                revision_id="rev-1",
                commands=(CommandDescriptor(name="plan", description="Plan", owner="plan"),),
                plugins=(
                    PluginCatalogEntry(id="files"),
                    PluginCatalogEntry(id="exec"),
                    PluginCatalogEntry(id="plan"),
                ),
            )

    app = _app(_PluginClient())
    app._present_permissions(app.client.approval_policy_status("s1"))
    assert app.active_overlay is not None
    rendered = "\n".join(app.active_overlay.render_rows(80, Styles(None)))
    assert "files" in rendered
    assert "exec" in rendered
    assert "plan" in rendered


def test_activation_committed_hot_reloads_tui_config(tmp_path: Path) -> None:
    cfg = tmp_path / "voidcode.toml"
    cfg.write_text('[tui]\ntheme = "tokyonight"\n[tui.keys]\n"alt+m" = "live_view.open"\n', encoding="utf-8")

    app = _app(workspace_dir=tmp_path)
    rows: list[str] = []
    handle_stream_event(app, _event(1, "core.activation_committed", to_revision_id="rev-2"), rows)

    assert app.styles.theme_name == "tokyonight"
    assert app._action_chords.get("live_view.open") == "alt+m"


def test_command_result_rows_renders_passive_markdown_history_for_actionable_presentations() -> None:
    styles = Styles(None)
    result = CommandResult(
        status="ok",
        output="Plan view",
        presentation=CommandPresentation(
            title="Plan",
            view_type="markdown",
            data=asdict(
                MarkdownViewData(
                    content="# Step 1\nDo the work",
                    actions=(ViewAction(label="Approve", action="plan.approve"),),
                )
            ),
        ),
    )
    rows = command_result_rows("plan", result, styles, width=80)
    joined = "\n".join(rows)
    assert "Step 1" in joined
    assert "Do the work" in joined
    assert "Tab action" not in joined
