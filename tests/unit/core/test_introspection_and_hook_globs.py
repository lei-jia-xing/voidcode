"""Tests for Stage D1 runtime/session introspection, glob hook matching, and TUI /views."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from tests.fixtures.tui_stubs import StubClient, StubTerminal, settle_app
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.sdk import ui
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ToolCall
from voidcode.sdk.views import (
    MarkdownViewData,
    PluginViewDescriptor,
    StatusViewData,
    TableViewData,
    UiViewData,
    ViewsSnapshot,
)
from voidcode.tui import events
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveMarkdown, InteractiveUiOverlay


def test_info_runtime_and_info_session_introspect_live_state(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plugin_dir = ws / ".voidcode" / "plugins" / "probe"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text(
        """
from voidcode.sdk.hooks import FactObserver, PreToolHook
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command
from voidcode.sdk.commands import CommandInvocation, CommandResult
from voidcode.sdk.plugin import Plugin, PluginQuery
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.views import StatusViewData, ViewContent, view


@command(name='probe.lock', description='Enable read-only overlay', args=JsonArguments({}), effects=frozenset({ToolEffect.SESSION}))
def _overlay_cmd(args, *, invocation: CommandInvocation, services):
    services.set_overlay("read-only")
    local_dir = services.session_local_dir(create=True)
    (local_dir / "scratch.md").write_text("# scratch\\n", encoding="utf-8")
    return CommandResult(status="ok", output="locked")


@view(name="summary")
def _sample_view(session_id, services):
    return ViewContent("Probe Summary", StatusViewData("Probe", "ready"))


def _pre_hook(intent, context, services):
    return None


def _observer(fact, context, services):
    return None


def _query(args, caller):
    return {"ok": True}


def create_plugin(config):
    return Plugin(
        commands=(_overlay_cmd,),
        views=(_sample_view,),
        queries=(PluginQuery(name="probe.ping", handler=_query),),
        pre_tool=PreToolHook(_pre_hook, match=("mcp_*", "*edit*")),
        observer=FactObserver(_observer, kinds=("invocation_finished",)),
    )
""".lstrip(),
        encoding="utf-8",
    )
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "plugins": {
                    "files": {"enabled": True},
                    "probe": {"enabled": True, "path": str(plugin_dir)},
                },
            }
        ),
        encoding="utf-8",
    )

    core = open_core(ws, state_dir=tmp_path / "state")
    try:
        session = core.create_session("introspect-1")
        lock = core.invoke_command(session.session_id, "probe.lock", {}, expected_revision=core.revision_id)
        assert lock.status == "ok", lock.error

        runtime = core._snapshot.plugin_runtime  # noqa: SLF001
        assert runtime.pre_tool_hooks_for("mcp_search", None) == (("probe", ("mcp_*", "*edit*"), False),)
        assert runtime.pre_tool_hooks_for("range_edit", None) == (("probe", ("mcp_*", "*edit*"), False),)
        assert runtime.pre_tool_hooks_for("read", None) == ()

        # Read info://runtime and info://session through the real read tool!
        ctx = ToolContext(
            workspace=ws,
            session_id=session.session_id,
            run_id="r1",
            invocation_id="inv-rt",
            revision_id=core.revision_id,
            actor="model",
        )
        read_rt = runtime.invoke(ToolCall("read", {"path": "info://runtime"}), context=ctx, readonly=True)
        assert read_rt.result.status == "ok"
        rt_text = read_rt.result.output.text  # type: ignore[union-attr]
        assert "probe.summary" in rt_text
        assert "goal.details" in rt_text
        assert "goal.goal.details" not in rt_text
        assert "probe.ping" in rt_text
        assert "probe: pre_tool" in rt_text
        assert "probe: invocation_finished" in rt_text

        read_sess = runtime.invoke(ToolCall("read", {"path": "info://session"}), context=ctx, readonly=True)
        assert read_sess.result.status == "ok"
        sess_text = read_sess.result.output.text  # type: ignore[union-attr]
        assert "session_id: introspect-1" in sess_text
        assert "read_only: true" in sess_text
        assert "- probe: read-only" in sess_text
        assert "local://scratch.md" in sess_text
    finally:
        core.close()


def test_tui_views_inspector_and_readonly_overlay_refresh() -> None:
    auto_view = PluginViewDescriptor(
        owner="plan",
        name="roadmap",
        title="Roadmap",
        view_type="markdown",
        data=asdict(MarkdownViewData(content="# Phase 1\nBuild inspector")),
        placement="auto",
    )
    qualified_view = PluginViewDescriptor(
        owner="plan",
        name="plan.qualified",
        title="Qualified",
        view_type="markdown",
        data=asdict(MarkdownViewData(content="Canonical selector")),
    )
    table_view = PluginViewDescriptor(
        owner="metrics",
        name="counts",
        title="Counts",
        view_type="table",
        data=asdict(TableViewData(columns=("Key", "Val"), rows=(("hits", "42"),))),
        placement="overlay",
    )
    status_view = PluginViewDescriptor(
        owner="plan",
        name="mode",
        title="Mode",
        view_type="status",
        data=asdict(StatusViewData(label="Plan", value="draft")),
        placement="statusline",
    )

    class _ViewsClient(StubClient):
        def views(self, session_id: str) -> ViewsSnapshot:
            return ViewsSnapshot(revision_id=self.revision_id, views=(auto_view, qualified_view, table_view, status_view))

    app = CoreTuiApp(_ViewsClient(), session_id="s1", terminal=StubTerminal(width=90, chrome_only=True))
    app._show_views("")
    settle_app(app)
    assert isinstance(app.active_overlay, InteractiveUiOverlay)
    rendered = "\n".join(app.active_overlay.render_rows(90, Styles(None)))
    assert "plan.roadmap" in rendered
    assert "plan.qualified" in rendered
    assert "plan.plan.qualified" not in rendered
    assert "metrics.counts" in rendered
    assert "plan.mode" in rendered

    # Inspecting one view by qualified name mounts it directly.
    app.state.overlays.clear_active()
    app._show_views("plan.roadmap")
    settle_app(app)
    assert isinstance(app.active_overlay, InteractiveMarkdown)
    assert "Build inspector" in "\n".join(app.active_overlay.render_rows(90, Styles(None)))

    app.state.overlays.clear_active()
    app._show_views("plan.qualified")
    settle_app(app)
    assert isinstance(app.active_overlay, InteractiveMarkdown)
    assert "Canonical selector" in "\n".join(app.active_overlay.render_rows(90, Styles(None)))

    # The same exact canonical selectors are used when the palette discovers live views.
    from voidcode.tui.palette_editor import open_palette
    from voidcode.tui.picker import InteractivePalette

    app.state.overlays.clear_active()
    app.state.live_views = (auto_view, qualified_view)
    open_palette(app)
    assert isinstance(app.active_overlay, InteractivePalette)
    assert {entry.view_target for entry in app.active_overlay.entries if entry.category == "view"} == {"plan.roadmap", "plan.qualified"}

    # CommandPresentationEvent preserves refresh_after_ms and mounts read-only overlay.
    app.state.overlays.clear_active()
    app._input_catalog = app._input_catalog  # revision set below
    from voidcode.tui import catalog as tui_catalog

    tui_catalog.cache(app, (), "rev-1")
    live_ui = PluginViewDescriptor(
        owner="command",
        name="monitor",
        title="Monitor",
        view_type="ui",
        data=asdict(UiViewData(root=ui.text("Live stats"))),
        placement="overlay",
    )
    app.event_queue.put(
        events.CommandPresentationEvent(
            token=events.AbortToken(),
            view=live_ui,
            revision_id="rev-1",
            refresh_after_ms=1000,
            action="monitor",
            arguments={},
            session_id="s1",
            generation=0,
        )
    )
    app._drain_events()
    assert isinstance(app.active_overlay, InteractiveUiOverlay)
    assert app.state.live_input is not None
    assert app.state.live_input.refresh_after_ms == 1000
