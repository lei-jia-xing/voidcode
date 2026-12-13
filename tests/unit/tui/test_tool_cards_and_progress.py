"""Tests for Stage C declarative tool display cards, TablePart rendering, and typed ToolProgress."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal, plain_rows
from tests.fixtures.tui_stubs import make_stream_event as _make_event
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.sdk import ui
from voidcode.sdk.codec import decode_tool_result, encode_tool_result
from voidcode.sdk.invocation import ToolProgress
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import (
    MAX_TOOL_DISPLAY_BYTES,
    CompositeOutput,
    TablePart,
    TextOutput,
    ToolCall,
    ToolFailure,
    ToolSuccess,
)
from voidcode.sdk.ui import UiViewData
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import render_active_tool, render_tool_result


def test_tool_result_display_card_codec_roundtrip_and_size_limit() -> None:
    card = UiViewData(
        root=ui.row(
            ui.badge("LSP", highlight="accent"),
            ui.text("0 errors, 2 warnings", highlight="warning"),
        )
    )
    ok = ToolSuccess("lsp_diag", TextOutput("model payload"), display=card)
    wire = encode_tool_result(ok)
    assert "display" in wire
    decoded = decode_tool_result(wire)
    assert isinstance(decoded, ToolSuccess)
    assert decoded.display == card

    fail = ToolFailure("lsp_diag", "syntax error", TextOutput("err"), display=card)
    decoded_fail = decode_tool_result(encode_tool_result(fail))
    assert isinstance(decoded_fail, ToolFailure)
    assert decoded_fail.display == card

    # Results without display omit the wire key completely.
    plain_wire = encode_tool_result(ToolSuccess("read", TextOutput("hi")))
    assert "display" not in plain_wire

    # Oversized display card is rejected at construction.
    huge = UiViewData(root=ui.text("x" * (MAX_TOOL_DISPLAY_BYTES + 100)))
    with pytest.raises(ValueError, match="exceeds"):
        ToolSuccess("big", TextOutput("ok"), display=huge)


def test_render_tool_result_uses_declarative_display_card_without_plugin_knowledge() -> None:
    card = UiViewData(
        root=ui.col(
            ui.row(ui.badge("CUSTOM", highlight="success"), ui.text("3 matches in 2 files")),
            ui.kv(("query", "render_ui_view"), ("elapsed", "12ms")),
        )
    )
    res = ToolSuccess("any_custom_plugin_tool", TextOutput("raw model text omitted from card"), display=card)
    rendered = "\n".join(render_tool_result(res, 80, Styles(None)))
    assert "CUSTOM" in rendered
    assert "3 matches in 2 files" in rendered
    assert "render_ui_view" in rendered
    assert "raw model text omitted from card" not in rendered


def test_composite_table_part_renders_formatted_columns_without_tabs() -> None:
    ref = ArtifactReference("a" * 64, 128, "application/json")
    output = CompositeOutput(
        parts=(
            TablePart(
                columns=("File", "Issues"),
                rows=(("src/app.py", "0"), ("src/cli.py", "2")),
                total_rows=5,
                reference=ref,
                presentation="Lint summary",
            ),
        )
    )
    rendered = "\n".join(render_tool_result(ToolSuccess("lint", output), 80, Styles(None)))
    assert "\t" not in rendered
    assert "Lint summary" in rendered
    assert "src/app.py" in rendered
    assert "src/cli.py" in rendered
    assert "[showing 2/5 rows; full table: artifact://" + "a" * 64 + "]" in rendered


def test_tool_progress_validation_and_live_progress_bar_rendering() -> None:
    progress = ToolProgress(phase="Indexing files", current=3, total=10, tone="info")
    payload = progress.as_payload()
    assert payload == {"phase": "Indexing files", "current": 3, "total": 10, "tone": "info"}

    with pytest.raises(ValueError, match="at least one"):
        ToolProgress()
    with pytest.raises(ValueError, match="exceed total"):
        ToolProgress(current=5, total=3)

    rows = render_active_tool(
        "ast_grep",
        2.4,
        ["src/voidcode/cli.py"],
        80,
        Styles(None),
        spinner="⠋",
        max_tail_rows=2,
        phase="Scanning AST",
        current=3,
        total=6,
        tone="info",
    )
    text = plain_rows(rows)
    assert "ast_grep" in text
    assert "Scanning AST" in text
    assert "━━━━━───── 3/6" in text
    assert "src/voidcode/cli.py" in text


def test_command_emits_typed_progress_and_tui_clears_on_completion(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plugin_dir = ws / ".voidcode" / "plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text(
        """
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult
from voidcode.sdk.invocation import ToolProgress
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import ToolEffect


class _SlowCommand:
    @property
    def definition(self):
        return CommandDefinition(name="demo.scan", description="Scan workspace", effects=frozenset({ToolEffect.READ}))

    def invoke(self, invocation: CommandInvocation, services):
        assert invocation.context.emit_tool_progress is not None
        invocation.context.emit_tool_progress(ToolProgress(phase="Step 1", current=1, total=2))
        invocation.context.emit_tool_progress(ToolProgress(phase="Step 2", current=2, total=2, text="done\\n"))
        return CommandResult(status="ok", output="scan finished")


def create_plugin(config):
    return Plugin(commands=(_SlowCommand(),))
""".lstrip(),
        encoding="utf-8",
    )
    (ws / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "plugins": {"demo": {"enabled": True, "path": str(plugin_dir)}}}),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    core = open_core(ws, state_dir=state)
    try:
        session = core.create_session()
        catalog = core.command_catalog()
        res = core.invoke_command(session.session_id, "demo.scan", {}, expected_revision=catalog.revision_id)
        assert res.status == "ok"

        events = core.store.events(session.session_id)
        progress_events = [ev for ev in events if ev.event_type == "core.tool_progress"]
        completed_events = [ev for ev in events if ev.event_type == "core.command_completed"]
        assert len(progress_events) == 2
        assert progress_events[0].payload["progress"]["label"] == "/demo.scan"
        assert progress_events[0].payload["progress"]["phase"] == "Step 1"
        assert progress_events[0].payload["progress"]["current"] == 1
        assert len(completed_events) == 1
        assert completed_events[0].payload["invocation_id"] == progress_events[0].payload["invocation_id"]

        # Verify TUI mounts command progress in active_tools and clears it on command_completed.
        terminal = StubTerminal(width=90, height=20, chrome_only=True)
        app = CoreTuiApp(StubClient(), session_id=session.session_id, terminal=terminal)
        rows: list[str] = []
        inv_id = str(progress_events[0].payload["invocation_id"])
        handle_stream_event(
            app,
            _make_event(
                1,
                "core.tool_progress",
                session_id=session.session_id,
                invocation_id=inv_id,
                progress=progress_events[0].payload["progress"],
            ),
            rows,
        )
        assert inv_id in app.state.working.active_tools
        app._render_frame()
        frame_text = plain_rows(terminal.frames[-1])
        assert "/demo.scan" in frame_text
        assert "Step 1" in frame_text
        assert "1/2" in frame_text

        handle_stream_event(
            app,
            _make_event(
                2,
                "core.command_completed",
                session_id=session.session_id,
                name="demo.scan",
                invocation_id=inv_id,
                result=res.as_payload(),
            ),
            rows,
        )
        assert inv_id not in app.state.working.active_tools
    finally:
        core.close()


def test_tool_call_progress_with_phase_updates_existing_tool_entry() -> None:
    terminal = StubTerminal(width=90, height=20, chrome_only=True)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    rows: list[str] = []
    from voidcode.sdk.codec import encode_tool_call

    handle_stream_event(
        app,
        _make_event(1, "core.tool_intent", invocation_id="inv-1", call=encode_tool_call(ToolCall("grep", {"pattern": "foo"}))),
        rows,
    )
    handle_stream_event(
        app,
        _make_event(2, "core.tool_progress", invocation_id="inv-1", progress={"phase": "Matching", "current": 4, "total": 8}),
        rows,
    )
    app._render_frame()
    frame_text = plain_rows(terminal.frames[-1])
    assert "grep" in frame_text
    assert "Matching" in frame_text
    assert "4/8" in frame_text
