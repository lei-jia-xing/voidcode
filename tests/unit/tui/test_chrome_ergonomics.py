"""Domain tests for TUI chrome, statusline fitting, overlays, palette, help, and Ctrl+C ergonomics."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal, make_stream_event, plain_rows, strip_ansi
from voidcode.config import parse_config
from voidcode.sdk._client_common import HealthModel, HealthStatus
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, CommandResult, PrefixEntry
from voidcode.sdk.tools import ToolCall
from voidcode.tui import catalog, operations
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.events import ModelSwitchDoneEvent
from voidcode.tui.formatting import format_help_rows, shorten_workspace_tail
from voidcode.tui.gates import ApprovalGate, ApprovalRequested
from voidcode.tui.keys import Key
from voidcode.tui.picker import InteractivePalette, PaletteEntry
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.styles import Styles
from voidcode.tui.term import visible_width
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.view_outcomes import ApprovalDecided, OverlayCancelled
from voidcode.tui.view_overlays import InteractiveModelPicker


def _health(workspace: str = "/tmp/vc-tui-probe-2zxmmyq_/ws", model: HealthModel | None = None) -> HealthStatus:
    return HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace=workspace,
        revision_id="rev-1",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=model,
    )


def _model(provider: str = "openrouter", model: str = "openai/gpt-6-luna", context_window: int | None = None) -> HealthModel:
    return HealthModel(
        raw=f"{provider}/{model}",
        provider=provider,
        model=model,
        reasoning_effort=None,
        reasoning_levels=(),
        context_window=context_window,
    )


def test_startup_statusline_suppresses_no_model_until_health_settles() -> None:
    terminal = StubTerminal(width=90)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.status_line = ""
    app._render_frame()
    initial = plain_rows(terminal.frames[-1])
    assert "no model" not in initial

    # Segment mode also omits model segment while upgrade is None.
    cfg = parse_config({"tui": {"statusline": {"segments": ["model", "effort"]}}})
    snap = StatuslineSnapshot(
        chrome=resolve_chrome(cfg.tui),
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
        custom_configured=True,
    )
    assert "no model" not in plain_rows(render_statusline_row(snap, width=80, styles=Styles(None)))

    # Settled health with no model still reports "no model" honestly.
    app.state.upgrade = _health(model=None)
    app._render_frame()
    assert "no model" in plain_rows(terminal.frames[-1])


def test_model_picker_preserves_visible_filter_across_loading() -> None:
    picker = InteractiveModelPicker(revision_id="rev-1")
    loading_text = plain_rows(picker.render_rows(80, Styles(None), max_rows=14))
    assert "Loading model catalog…" in loading_text
    assert "Esc cancel" in loading_text
    assert "Choose an option" not in loading_text
    assert "No options." not in loading_text

    assert picker.handle_key(Key("paste", "modeX")) is None
    picker.handle_key(Key("backspace"))
    assert picker.handle_key(Key("enter")) is None
    assert "Filter: mode" in plain_rows(picker.render_rows(80, Styles(None)))
    assert picker.handle_key(Key("esc")) == OverlayCancelled()

    picker.populate(("provider/unrelated", "provider/model"), current="provider/unrelated")
    loaded_text = plain_rows(picker.render_rows(80, Styles(None), max_rows=14))
    assert "Loading model catalog…" not in loaded_text
    assert "Choose an option (1/2):" in loaded_text
    assert "Filter: mode" in loaded_text
    assert picker.selected_id == "provider/model"


def test_model_switch_collapses_duplicate_notice_in_both_orders_and_flags_custom_model(tmp_path: Path, monkeypatch) -> None:
    full_rev = "4fc3c9d242ea4dcc89973bed58b4a36d"

    class _HealthClient(StubClient):
        def health(self) -> HealthStatus:
            return _health(workspace=str(tmp_path), model=_model())

    # Order 1: ModelSwitchDoneEvent arrives before ACTIVATION_COMMITTED.
    terminal1 = StubTerminal(width=90)
    app1 = CoreTuiApp(_HealthClient(), session_id="s1", terminal=terminal1, workspace_dir=tmp_path)
    app1.state.workspace_config_in_flight = "activation"
    presentation_refreshes: list[str] = []
    monkeypatch.setattr(app1, "_reload_tui_config", lambda: presentation_refreshes.append("receipt-first"))
    app1.event_queue.put(
        ModelSwitchDoneEvent(
            ok=True,
            revision=full_rev,
            field="model",
            value="openai/custom-unlisted-99",
            not_in_catalog=True,
            session_id="s1",
            generation=0,
        )
    )
    app1._drain_events()
    rows1: list[str] = []
    handle_stream_event(app1, make_stream_event(1, "core.activation_committed", session_id="s1", to_revision_id=full_rev), rows1)
    combined1 = plain_rows([*terminal1.committed, *rows1])
    assert "[Model switched: openai/custom-unlisted-99 (rev 4fc3c9d2) (not in local catalog)]" in combined1
    assert full_rev not in combined1
    assert "Reloaded:" not in combined1
    assert presentation_refreshes == ["receipt-first"]

    # Order 2: ACTIVATION_COMMITTED arrives before ModelSwitchDoneEvent.
    terminal2 = StubTerminal(width=90)
    app2 = CoreTuiApp(_HealthClient(), session_id="s1", terminal=terminal2, workspace_dir=tmp_path)
    app2.state.workspace_config_in_flight = "activation"
    monkeypatch.setattr(app2, "_reload_tui_config", lambda: presentation_refreshes.append("stream-first"))
    rows2: list[str] = []
    handle_stream_event(app2, make_stream_event(1, "core.activation_committed", session_id="s1", to_revision_id=full_rev), rows2)
    assert rows2 == []
    app2.event_queue.put(
        ModelSwitchDoneEvent(
            ok=True,
            revision=full_rev,
            field="model",
            value="openai/gpt-4o",
            not_in_catalog=False,
            session_id="s1",
            generation=0,
        )
    )
    app2._drain_events()
    combined2 = plain_rows(terminal2.committed)
    assert "[Model switched: openai/gpt-4o (rev 4fc3c9d2)]" in combined2
    assert "not in local catalog" not in combined2
    assert "Reloaded:" not in combined2
    assert presentation_refreshes == ["receipt-first", "stream-first"]

    # Subsequent plain reload still emits [Reloaded: ...].
    rows3: list[str] = []
    handle_stream_event(app2, make_stream_event(2, "core.activation_committed", session_id="s1", to_revision_id="9988776655443322"), rows3)
    assert "[Reloaded: revision 99887766 admitted]" in plain_rows(rows3)
    assert presentation_refreshes == ["receipt-first", "stream-first", "stream-first"]

    # Catalog lookup helper checks static and cached live catalogs without blocking.
    operations._LIVE_MODEL_CACHE.clear()
    assert operations._is_model_outside_local_catalog(tmp_path, "openai/definitely-custom-model-xyz") is True
    assert operations._is_model_outside_local_catalog(tmp_path, "customprov/some-model") is False
    cache_key = (str(tmp_path.resolve()), "customprov", "digest")
    operations._LIVE_MODEL_CACHE[cache_key] = (1e12, ("known-model",))
    try:
        assert operations._is_model_outside_local_catalog(tmp_path, "customprov/known-model") is False
        assert operations._is_model_outside_local_catalog(tmp_path, "customprov/unknown-model") is True
    finally:
        operations._LIVE_MODEL_CACHE.clear()


def test_ctrl_c_clears_draft_without_arming_quit_and_resize_clears_quit_hint() -> None:
    class _ResizableTerminal(StubTerminal):
        def resize_pending(self) -> bool:
            pending = self._resize
            self._resize = False
            return pending

    terminal = _ResizableTerminal(width=90, height=24)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.running = True
    app.status_line = ""
    app.composer.set_text("line one\nline two")

    # First Ctrl+C on non-empty draft only clears draft and never arms exit.
    assert app._handle_input_bytes(b"\x03") is True
    assert app.running is True
    assert app.composer.value == ""
    assert app.state.quit_armed_at == float("-inf")
    app._render_frame()
    assert "Press Ctrl+C again to exit" not in plain_rows(terminal.frames[-1])

    # Ctrl+C on empty draft arms exit hint; resize immediately clears it.
    app._handle_input_bytes(b"\x03")
    app._render_frame()
    assert "Press Ctrl+C again to exit" in plain_rows(terminal.frames[-1])
    terminal._resize = True
    assert app._runtime._fire_due_timers() is True
    assert app.state.quit_armed_at == float("-inf")
    app._render_frame()
    assert "Press Ctrl+C again to exit" not in plain_rows(terminal.frames[-1])

    # Second Ctrl+C inside window on empty draft exits cleanly.
    app._handle_input_bytes(b"\x03")
    app._handle_input_bytes(b"\x03")
    assert app.running is False


def test_statusline_shortens_workspace_without_left_clipping() -> None:
    ws = "/tmp/vc-tui-probe-2zxmmyq_/ws"
    assert shorten_workspace_tail(ws, 20) == "…/ws"
    assert shorten_workspace_tail("/tmp/very-long-directory-name", 8) is None

    terminal = StubTerminal(width=52, height=20)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.state.upgrade = _health(workspace=ws, model=_model())
    app.status_line = ""
    app._render_frame()
    narrow_text = plain_rows(terminal.frames[-1])
    assert "tui-probe-" not in narrow_text
    assert "…/ws · openrouter/openai/gpt-6-luna" in narrow_text

    # Segment mode also avoids left-slicing workspace mid-word.
    cfg = parse_config({"tui": {"statusline": {"segments": ["workspace", "model"]}}})
    snap = StatuslineSnapshot(
        chrome=resolve_chrome(cfg.tui),
        upgrade=_health(workspace=ws, model=_model()),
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
        custom_configured=True,
    )
    seg_text = strip_ansi(render_statusline_row(snap, width=52, styles=Styles(None)))
    assert "tui-probe-" not in seg_text
    assert "…/ws" in seg_text
    assert "openrouter/openai/gpt-6-luna" in seg_text


def test_prefix_shell_command_commits_dimmed_echo_before_invoking() -> None:
    invoked: list[tuple[str, dict[str, object]]] = []

    class _PrefixClient(StubClient):
        def invoke_command(
            self,
            session_id: str,
            name: str,
            arguments: Mapping[str, object] | None = None,
            expected_revision: str = "",
        ) -> CommandResult:
            invoked.append((name, dict(arguments or {})))
            return CommandResult(status="ok")

    terminal = StubTerminal(width=80)
    app = CoreTuiApp(_PrefixClient(), session_id="s1", terminal=terminal)
    shell_cmd = CommandDescriptor(
        name="shell",
        owner="user_shell",
        description="Run shell",
        entry=PrefixEntry("!", "command", "Shell", "posix"),
    )
    catalog.cache(app, (shell_cmd,), "rev-1")
    match = app._input_catalog.resolve_prefix("!echo hello-from-shell")
    assert match is not None
    app._commands.dispatch_prefix_command(match)
    assert "! echo hello-from-shell" in plain_rows(terminal.committed)


def test_approval_omits_uuid_noise_and_requires_explicit_decision() -> None:
    req_id = "0123456789abcdef0123456789abcdef"
    gate = ApprovalGate(
        call=ToolCall(tool_name="edit", arguments={"path": "a.py"}),
        request_id=req_id,
        run_id="r1",
        revision_id="rev-1",
    )
    terminal = StubTerminal(width=90)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.status_line = "Submitting..."
    app._apply_gate_change(ApprovalRequested(gate))
    assert app.status_line == ""

    approval = app.pending_approval
    assert approval is not None
    rendered = plain_rows(approval.render_rows(90, Styles(None)))
    assert "Tool approval required" in rendered
    assert "tool: edit" in rendered
    assert "request:" not in rendered
    assert req_id not in rendered
    assert "allow once" in rendered
    assert "Esc deny" in rendered

    assert approval.handle_key(Key("y")) is None
    assert approval.handle_key(Key("n")) is None
    assert approval.handle_key(Key("enter")) is None
    approval.handle_key(Key("tab"))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) == ApprovalDecided(request_id=req_id, decision="allow")

    # Session grant confirmation disarms on arbitrary text and trailing Enter.
    for _ in range(3):
        approval.handle_key(Key("tab"))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) is None
    assert "Grant session-wide allow" in plain_rows(approval.render_rows(90, Styles(None)))
    assert approval.handle_key(Key("y")) is None
    assert approval.handle_key(Key("enter")) is None

    # Inside deliberately selected reason mode, y/n are ordinary text.
    approval.handle_key(Key("shift+tab"))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) is None
    assert approval.handle_key(Key("y", "y")) is None
    assert approval.handle_key(Key("n", "n")) is None
    assert approval.reason_input == "yn"


def test_palette_uses_clear_badges_and_ellipsis_truncates_usage_preview() -> None:
    long_usage = "Usage: /session [id|--include-archived|search <query>|archive [id]|unarchive [id]|prune-plan [id]]"
    palette = InteractivePalette(
        (
            PaletteEntry(id="control:session", label="/session", detail="Browse sessions", category="control", preview=long_usage),
            PaletteEntry(id="cmd:goal.list", label="/goal list", detail="List goals", category="command"),
            PaletteEntry(id="view:a.b", label="view:a.b", detail="Active view", category="view"),
        ),
        revision_id="rev-1",
    )
    rendered = plain_rows(palette.render_rows(64, Styles(None), max_rows=18))
    assert "[ui]" in rendered
    assert "[cmd]" in rendered
    assert "[view]" in rendered
    assert "[con]" not in rendered
    assert "[com]" not in rendered
    usage_line = next(line for line in rendered.splitlines() if "Usage: /session" in line)
    assert usage_line.endswith("…")
    assert not usage_line.endswith("|pr")


def test_help_wraps_with_hanging_indent_and_usage_control_summarizes_state() -> None:
    sample = (
        "Available commands:\n"
        "  /session [id|--include-archived|search <query>|archive [id]|unarchive [id]]"
        " — Browse, search, switch, or manage sessions."
    )
    wrapped = format_help_rows(sample, 56)
    assert wrapped[0] == "Available commands:"
    assert wrapped[1].startswith("  /session ")
    assert len(wrapped) >= 3
    for line in wrapped[2:]:
        assert line.startswith("    ")
        assert visible_width(line) <= 56

    terminal = StubTerminal(width=90)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.state.upgrade = _health(model=_model(context_window=100_000))
    app.state.cumulative_input_tokens = 12_000
    app.state.cumulative_output_tokens = 3_000
    app.state.latest_input_tokens = 10_000
    app.state.latest_cache_read_tokens = 4_000
    app.state.cumulative_cost_usd = 0.042
    app.state.latest_output_tps = 55.2

    assert app._dispatch_slash_command("/usage") is True
    usage_text = plain_rows(terminal.committed)
    assert "=== Session Usage ===" in usage_text
    assert "openrouter/openai/gpt-6-luna" in usage_text
    assert "in 12,000 · out 3,000 · total 15,000" in usage_text
    assert "10,000/100,000 (10%) · 40% cache" in usage_text
    assert "$0.042" in usage_text
    assert "55.2 tok/s" in usage_text
    assert "/trace" in usage_text


def test_help_command_done_applies_hanging_indent_to_commands_and_tui_controls() -> None:
    from voidcode.tui.events import CommandDoneEvent

    class _HelpClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(revision_id="rev-1", commands=())

    terminal = StubTerminal(width=58, chrome_only=True)
    app = CoreTuiApp(_HelpClient(), session_id="s1", terminal=terminal)
    app._streams.mark_command_active()
    long_output = "Available commands:\n  /thinking [on|off|toggle] — Browse committed reasoning blocks or toggle inline expansion."
    app.event_queue.put(
        CommandDoneEvent(
            name="help",
            status="ok",
            result=CommandResult(status="ok", output=long_output, data={"commands": []}),
            session_id="s1",
            generation=0,
        )
    )
    app._drain_events()
    lines = plain_rows(terminal.committed).splitlines()
    exp_idx = next(i for i, line in enumerate(lines) if "expansion." in line)
    assert lines[exp_idx].startswith("    "), repr(lines[exp_idx])
    assert "/usage" in plain_rows(terminal.committed)


@pytest.mark.parametrize("history", [(), ("older submitted prompt",)])
def test_idle_clear_up_recovers_folded_draft_without_submitting(history: tuple[str, ...]) -> None:
    terminal = StubTerminal()
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app.composer.load_history(history)
    data = ("多行 😀\n" * 14).encode()
    app._handle_input_bytes(b"\x1b[200~" + data + b"\x1b[201~")
    assert len(app.composer.paste_blocks) == 1
    app._handle_input_bytes(b"\x1b[D")
    before = app.composer.value, app.composer.cursor, app.composer.paste_blocks
    app._handle_input_bytes(b"\x03")
    assert not app.composer.value
    app._render_frame()
    assert "Up to restore" in plain_rows(terminal.frames[-1])
    app._handle_input_bytes(b"\x1b[A")
    assert (app.composer.value, app.composer.cursor, app.composer.paste_blocks) == before
    assert app.composer.history == history
    assert app.state.quit_armed_at == float("-inf")


def test_real_input_draft_undo_redo_preserves_paste_word_and_caret() -> None:
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal())
    app.composer.set_text("first\nimportant second")
    app._handle_input_bytes(b"\x15")
    assert app.composer.value == "first\n"
    app._handle_input_bytes(b"\x1b[45;5u")  # Kitty Ctrl+-
    assert app.composer.value == "first\nimportant second"
    app._handle_input_bytes(b"\x19")
    assert app.composer.value == "first\n"
    app._handle_input_bytes(b"\x1f")  # legacy Ctrl+_
    app._handle_input_bytes(b"\x17")
    assert app.composer.value == "first\nimportant "
    app._handle_input_bytes(b"\x1f")
    assert app.composer.value == "first\nimportant second"
    data = b"one\ntwo\n" * 10
    app._handle_input_bytes(b"\x1b[200~" + data + b"\x1b[201~")
    before = app.composer.value, app.composer.cursor, app.composer.paste_blocks
    assert before[2] and before[2][0][2]
    app._handle_input_bytes(b"\x1bx")  # Alt+X removes the folded block
    assert app.composer.value == "first\nimportant second"
    app._handle_input_bytes(b"\x1f")
    assert (app.composer.value, app.composer.cursor, app.composer.paste_blocks) == before
    app._handle_input_bytes(b"hello")
    app._handle_input_bytes(b"\x1f")
    assert (app.composer.value, app.composer.cursor, app.composer.paste_blocks) == before
    app._handle_input_bytes(b"!")
    app._handle_input_bytes(b"\x19")
    assert app.composer.value.endswith("!")  # a new edit invalidates redo
