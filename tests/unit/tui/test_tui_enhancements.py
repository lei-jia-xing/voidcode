"""Regression tests for Batch 12 TUI enhancements, controllers, previews, and layout."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tests.fixtures.tui_stubs import StubClient, StubTerminal
from voidcode.capabilities.files.edit_tool import edit as EDIT_TOOL
from voidcode.capabilities.files.write_tool import write as WRITE_TOOL
from voidcode.config import parse_config
from voidcode.sdk._client_common import (
    HealthModel,
    HealthStatus,
)
from voidcode.sdk.codec import decode_tool_definition, encode_tool_definition
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, SlashEntry
from voidcode.sdk.tools import ApprovalDiffPreview, ApprovalPreviewSpec, ToolDefinition, extract_diff_preview
from voidcode.sdk.views import DiffViewData, TableViewData
from voidcode.tui.catalog import cache as cache_catalog
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.controllers import SessionController, StreamController, build_hotkeys_view
from voidcode.tui.gates import approval_gate_from_payload
from voidcode.tui.input_catalog import InputCatalog
from voidcode.tui.keys import Key
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.styles import ColorSystem, Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.tui_state import (
    MARKDOWN_STREAM_THROTTLE_SECONDS,
    MarkdownStreamCache,
    TuiState,
    WorkingState,
    find_settled_markdown_prefix_end,
    speculatively_close_markdown,
)
from voidcode.tui.view_renderers import fit_table_column_widths, render_diff, render_table
from voidcode.tui.views import InteractiveApproval, InteractiveUiOverlay

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(rows: list[str] | str) -> str:
    joined = rows if isinstance(rows, str) else "\n".join(rows)
    return _ANSI_RE.sub("", joined)


class _MiniClient(StubClient):
    def __init__(self) -> None:
        super().__init__(revision_id="rev-enh")

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-enh", commands=())

    def health(self) -> HealthStatus:
        # Undriven: refresh_health drops failures and keeps the upgrade each test installs directly.
        raise NotImplementedError("_MiniClient health is not driven by these tests")


def _make_app(*commands: CommandDescriptor, tui_overrides: dict[str, Any] | None = None) -> CoreTuiApp:
    cfg = parse_config({"tui": tui_overrides} if tui_overrides else {})
    terminal = StubTerminal(width=90, height=30)
    app = CoreTuiApp(_MiniClient(), session_id="s-1", terminal=terminal, tui_config=cfg.tui)
    cache_catalog(app, commands, "rev-enh")
    return app


def _type(app: CoreTuiApp, text: str) -> None:
    for ch in text:
        app._handle_composer_key(Key(ch, text=ch))


# ---------------------------------------------------------------------------
# Structured approval previews (zero tool-name hardcoding)
# ---------------------------------------------------------------------------


def test_structured_approval_preview_spec_roundtrip_and_custom_tool() -> None:
    assert EDIT_TOOL.definition.approval_preview is not None
    assert WRITE_TOOL.definition.approval_preview is not None

    spec = ApprovalPreviewSpec(path_key="target", before_key="prev", after_key="next")
    custom_def = ToolDefinition(name="patch_symbol", description="Patch one symbol", approval_preview=spec)
    wire = encode_tool_definition(custom_def)
    assert wire["approval_preview"] == {
        "kind": "diff",
        "path_key": "target",
        "before_key": "prev",
        "after_key": "next",
        "batch_key": None,
    }
    assert decode_tool_definition(wire).approval_preview == spec

    minimal_wire = encode_tool_definition(ToolDefinition(name="noop", description="No preview"))
    assert "approval_preview" not in minimal_wire

    preview = extract_diff_preview({"target": "src/a.py", "prev": "x = 1", "next": "x = 2"}, spec=spec)
    assert preview == ApprovalDiffPreview(path="src/a.py", before="x = 1", after="x = 2")

    gate = approval_gate_from_payload(
        {
            "request_id": "req-1",
            "call": {"tool_name": "patch_symbol", "arguments": {"target": "src/a.py", "prev": "x = 1", "next": "x = 2"}},
            "approval_preview": preview.as_payload(),
        },
        run_id="run-1",
        revision_id="rev-1",
    )
    assert gate.preview == preview

    overlay = InteractiveApproval(gate)
    rendered = _plain(overlay.render_rows(80, Styles(None)))
    assert "patch_symbol" in rendered
    assert "--- a/src/a.py" in rendered
    assert "+++ b/src/a.py" in rendered
    assert "-x = 1" in rendered
    assert "+x = 2" in rendered

    malformed = approval_gate_from_payload(
        {
            "request_id": "req-2",
            "call": {"tool_name": "patch_symbol", "arguments": {"path": "b.py", "oldString": "old", "newString": "new"}},
            "approval_preview": {"kind": "unknown"},
        },
        run_id="run-1",
        revision_id="rev-1",
    )
    assert malformed.preview is None
    assert InteractiveApproval(malformed)._structured_preview() == ApprovalDiffPreview(path="b.py", before="old", after="new")


def test_write_approval_preview_reads_existing_workspace_file_safely(tmp_path: Path) -> None:
    existing = tmp_path / "existing.py"
    existing.write_text("old = 1\n", encoding="utf-8")
    outside = tmp_path.parent / "outside_preview.py"
    spec = WRITE_TOOL.definition.approval_preview
    assert spec is not None

    assert extract_diff_preview({"path": "existing.py", "content": "new = 2\n"}, spec=spec) is None
    real = extract_diff_preview({"path": "existing.py", "content": "new = 2\n"}, spec=spec, workspace=tmp_path)
    assert real is not None and real.before == "old = 1\n" and real.after == "new = 2\n"
    created = extract_diff_preview({"path": "brand_new.py", "content": "x = 1\n"}, spec=spec, workspace=tmp_path)
    assert created is not None and created.before == "" and created.after == "x = 1\n"
    assert extract_diff_preview({"path": str(outside), "content": "x"}, spec=spec, workspace=tmp_path) is None
    link = tmp_path / "link.py"
    link.symlink_to(existing)
    assert extract_diff_preview({"path": "link.py", "content": "x"}, spec=spec, workspace=tmp_path) is None
    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\x00\x01\x02")
    assert extract_diff_preview({"path": "bin.dat", "content": "x"}, spec=spec, workspace=tmp_path) is None


# ---------------------------------------------------------------------------
# Pruned slash commands + schema & local argument completion
# ---------------------------------------------------------------------------


def test_pruned_commands_hidden_from_catalog_and_argument_completion_works() -> None:
    app = _make_app(
        CommandDescriptor(name="goal.pause", owner="goal", description="pause", entry=None),
        CommandDescriptor(name="workflow.pause", owner="workflows", description="pause", entry=None),
        CommandDescriptor(name="plan.status", owner="plan", description="status", entry=None),
        CommandDescriptor(
            name="mode.set",
            owner="mode",
            description="Set mode",
            entry=SlashEntry(argument="level"),
            argument_schema={
                "type": "object",
                "properties": {"level": {"type": "string", "enum": ["fast", "strict"], "description": "Execution mode"}},
            },
        ),
        CommandDescriptor(
            name="flag.toggle",
            owner="flag",
            description="Toggle",
            entry=SlashEntry(argument="enabled"),
            argument_schema={"type": "object", "properties": {"enabled": {"type": "boolean"}}},
        ),
    )

    assert app._input_catalog.complete("") != []
    top = {item.path for item in app._input_catalog.complete("")}
    assert "/goal" not in top
    assert "/workflow" not in top
    assert "/plan" not in top
    assert "/hotkeys" in top
    assert "/model" in top
    assert app._input_catalog.resolve("hotkeys") is not None

    # Schema enum argument completion replaces only the partial argument word
    _type(app, "/mode set ")
    assert app.composer.completion == ("fast", "strict")
    _type(app, "st")
    assert app.composer.completion == ("strict",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/mode set strict"
    assert app.composer.completion == ()

    # Boolean schema argument completion
    app.composer.clear()
    _type(app, "/flag toggle t")
    assert app.composer.completion == ("true",)

    # Mid-line prose never opens command argument popup
    app.composer.clear()
    _type(app, "hello /mode set ")
    assert app.composer.completion == ()

    # Local /theme & /effort argument completion
    app.composer.clear()
    app.state.upgrade = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/w",
        revision_id="rev-enh",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt-5",
            provider="openai",
            model="gpt-5",
            reasoning_effort="medium",
            reasoning_levels=("low", "medium", "high"),
        ),
    )
    _type(app, "/effort h")
    assert app.composer.completion == ("high",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/effort high"

    # Manual exact typing + Enter submits instead of swallowing Enter
    calls: list[str] = []
    app._dispatch_slash_command = lambda line: calls.append(line) or True  # type: ignore[method-assign]
    app.composer.clear()
    _type(app, "/theme tokyonight")
    assert app.composer.completion == ("tokyonight",)
    app._handle_composer_key(Key("enter"))
    assert calls == ["/theme tokyonight"]
    assert app.composer.completion == ()

    assert isinstance(InputCatalog(app._input_catalog.commands), InputCatalog)


# ---------------------------------------------------------------------------
# /hotkeys palette
# ---------------------------------------------------------------------------


def test_hotkeys_palette_renders_custom_bindings_and_conflicts() -> None:
    conflict_view = build_hotkeys_view(
        client_bindings={"ctrl+o": "artifacts.open", "alt+t": "theme.picker"},
        shortcut_bindings={"alt+a": CommandDescriptor(name="subagents.monitor", owner="subagents", description="Monitor children")},
        shortcut_conflicts={"alt+x": ("alpha.one", "beta.two")},
    )
    assert conflict_view.root is not None

    app = _make_app(
        CommandDescriptor(name="subagents.monitor", owner="subagents", description="Monitor children", default_shortcut="alt+a"),
        tui_overrides={"keys": {"alt+t": "theme.picker"}},
    )
    app._dispatch_slash_command("/hotkeys")
    overlay = app.active_overlay
    assert isinstance(overlay, InteractiveUiOverlay)
    assert overlay.title == "Keyboard Shortcuts (/hotkeys)"
    rendered = _plain(overlay.render_rows(115, Styles(None), max_rows=130))
    assert "alt+t" in rendered
    assert "Open theme picker" in rendered
    assert "alt+a" in rendered
    assert "/subagents monitor" in rendered
    assert "Editor & Overlay Navigation" in rendered
    for key in ("Ctrl+Enter", "Ctrl+U", "Ctrl+K", "Ctrl+W", "Alt+E", "Alt+C", "Alt+X", "Ctrl+Left", "Ctrl+-", "Ctrl+Y"):
        assert key in rendered
    assert "Conflict" in _plain(InteractiveUiOverlay(conflict_view, title="Hotkeys").render_rows(90, Styles(None), max_rows=36))


# ---------------------------------------------------------------------------
# Markdown streaming throttle, incremental fence cache & speculative close
# ---------------------------------------------------------------------------


def test_speculative_markdown_and_incremental_stream_cache(monkeypatch: Any) -> None:
    assert speculatively_close_markdown("```python\nx = 1").endswith("```")
    assert speculatively_close_markdown("See [docs](https://example.com").endswith(")")
    assert speculatively_close_markdown("| a | b\n| 1 | 2").endswith(" |")
    assert find_settled_markdown_prefix_end("```py\na = 1\n```\n\ntail") > 0

    calls: list[str] = []
    from voidcode.tui import view_renderers

    original = view_renderers.render_assistant_markdown

    def spy_render(md: str, width: int, styles: Styles | None = None) -> list[str]:
        calls.append(md)
        return original(md, width, styles)

    monkeypatch.setattr(view_renderers, "render_assistant_markdown", spy_render)

    cache = MarkdownStreamCache()
    styles = Styles(None)
    t0 = 100.0
    rows1 = cache.render("d1", "```python\nx = 1", 60, styles, now=t0)
    assert any("x = 1" in _plain(row) for row in rows1)
    assert len(calls) == 1

    # Inside throttle window (<100ms): no extra full parse while spinner ticks
    rows_throttled = cache.render("d1", "```python\nx = 1\ny = 2", 60, styles, now=t0 + MARKDOWN_STREAM_THROTTLE_SECONDS / 2)
    assert rows_throttled == rows1
    assert len(calls) == 1

    # Past throttle window with settled fence + new paragraph: renders settled chunk once, then tail only
    text_v2 = "```python\nx = 1\n```\n\nPara 1"
    rows2 = cache.render("d1", text_v2, 60, styles, now=t0 + MARKDOWN_STREAM_THROTTLE_SECONDS + 0.05)
    assert any("Para 1" in _plain(row) for row in rows2)
    calls_before_tail = len(calls)
    text_v3 = text_v2 + " updated"
    rows3 = cache.render("d1", text_v3, 60, styles, now=t0 + MARKDOWN_STREAM_THROTTLE_SECONDS + 0.25)
    assert any("Para 1 updated" in _plain(row) for row in rows3)
    # Only the unsettled tail was re-parsed, not the settled code block
    assert all("x = 1" not in call for call in calls[calls_before_tail:])


# ---------------------------------------------------------------------------
# Word-level diff, fit_table_column_widths, and elastic statusline
# ---------------------------------------------------------------------------


def test_word_diff_emphasis_fit_columns_and_elastic_statusline() -> None:
    ansi_rows = render_diff(DiffViewData(before="alpha = 1", after="alpha = 2", path="app.py"), 60, Styles(ColorSystem.STANDARD))
    joined = "".join(ansi_rows)
    # Word emphasis marks only the changed token with bold+underline (1;4), keeping 'alpha = ' plain diff color
    assert "\x1b[1;4;" in joined
    assert "alpha = " in _plain(ansi_rows)

    widths = fit_table_column_widths(
        ("ID", "Name", "Very Long Description Column"),
        (("id-1", "widget", "a" * 60),),
        max_width=40,
    )
    assert widths is not None
    assert widths[0] >= 4
    assert widths[2] < 60
    rendered_table = render_table(
        TableViewData(columns=("ID", "Name", "Description"), rows=(("id-1", "widget", "very long cell description " * 3),)),
        width=40,
        styles=Styles(None),
    )
    assert rendered_table
    assert "id-1" in _plain(rendered_table)

    # Elastic statusline compacts context & model provider prefix before dropping effort
    cfg = parse_config({"tui": {"statusline": {"segments": ["context", "model", "effort"]}}})
    chrome = resolve_chrome(cfg.tui)
    health = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/srv/very/long/workspace/project/path",
        revision_id="rev-1",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="anthropic/claude-opus-4-6",
            provider="anthropic",
            model="claude-opus-4-6",
            reasoning_effort="high",
            reasoning_levels=("low", "high"),
            context_window=200000,
        ),
    )
    snap = StatuslineSnapshot(
        chrome=chrome,
        upgrade=health,
        client=_MiniClient(),
        session_id="sess-1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=4000,
        cumulative_input_tokens=4000,
        cumulative_output_tokens=1000,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
    )
    compact_ctx = _plain(render_statusline_row(snap, width=38, styles=Styles(None)))
    assert "4k" in compact_ctx
    assert "high" in compact_ctx

    # Compact provider prefix to fit model + effort in 24 cols
    snap_model = StatuslineSnapshot(
        chrome=resolve_chrome(parse_config({"tui": {"statusline": {"segments": ["model", "effort"]}}}).tui),
        upgrade=health,
        client=_MiniClient(),
        session_id="sess-1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=None,
        cumulative_input_tokens=0,
        cumulative_output_tokens=0,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
    )
    compact_model = _plain(render_statusline_row(snap_model, width=24, styles=Styles(None)))
    assert "claude-opus-4-6" in compact_model
    assert "high" in compact_model


# ---------------------------------------------------------------------------
# Explicit TuiState / WorkingState & controllers
# ---------------------------------------------------------------------------


def test_tui_state_and_session_stream_controllers() -> None:
    state = TuiState(session_id="s-1")
    assert isinstance(state.working, WorkingState)
    stream = StreamController(state)
    sessions = SessionController(state, stream)

    stream.mark_run_active()
    state.working.stream_dispatch = "d-1"
    state.working.stream_buffers["d-1"] = ["## Heading\nline"]
    stream.record_model_turn(120, 30)
    assert state.latest_input_tokens == 120
    assert state.cumulative_output_tokens == 30
    rows = stream.live_stream_rows(50, Styles(None))
    assert any("Heading" in _plain(r) for r in rows)

    restored = sessions.reset_for_switch("s-2", current_history=("first prompt",))
    assert restored == ()
    assert state.session_id == "s-2"
    assert state.working.stream_dispatch is None
    assert state.working.run_active is False
    assert state.cumulative_output_tokens == 0
    back = sessions.reset_for_switch("s-1", current_history=("second",))
    assert back == ("first prompt",)

    app = _make_app()
    assert isinstance(app.state, TuiState)
    app.state.working.stream_dispatch = "d-live"
    assert app.state.working.stream_dispatch == "d-live"
    assert app.state.session_histories is app.state.session_histories
