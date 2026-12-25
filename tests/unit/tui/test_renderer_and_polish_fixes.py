"""Targeted regressions for TUI renderer, flicker, ANSI, resize, overlay, and polish fixes."""

from __future__ import annotations

import os
import pty
import re
import signal
import threading
import time
from pathlib import Path

import pytest
from rich import box as rich_box
from rich.color import ColorSystem
from rich.text import Text

from tests.fixtures.tui_stubs import StubClient, StubTerminal, plain_rows
from voidcode.sdk import ui
from voidcode.sdk._ask_models import AskRequest
from voidcode.sdk._client_common import StreamEvent
from voidcode.sdk._client_frames import EventFrame
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import DiffViewData, FormField, FormViewData
from voidcode.tui.composer import Composer
from voidcode.tui.events import StreamEventEvent
from voidcode.tui.formatting import prefixed_rows
from voidcode.tui.keys import Key
from voidcode.tui.picker import InteractivePalette, PaletteEntry
from voidcode.tui.region import TuiFrame
from voidcode.tui.runtime import _SPINNER_TICK_SECONDS
from voidcode.tui.styles import Styles
from voidcode.tui.term import Terminal
from voidcode.tui.term_ansi import HIDE_CURSOR, SHOW_CURSOR, SYNC_BEGIN, SYNC_END
from voidcode.tui.term_paint import _reflow_row_metrics
from voidcode.tui.term_text import clamp_row, visible_width, wrap_plain
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.theme_picker import InteractiveThemePicker, ThemeEntry
from voidcode.tui.themes import contrast_ratio, resolve_theme
from voidcode.tui.ui_layout import InteractiveUiOverlay
from voidcode.tui.view_forms import InteractiveAsk, InteractiveForm
from voidcode.tui.view_renderers import render_diff, render_thinking, render_user_message


def _make_tty_terminal(size: tuple[int, int] = (80, 24), color_system: ColorSystem | None = ColorSystem.TRUECOLOR) -> tuple[Terminal, list[str]]:
    term = Terminal(input_fd=None, output_fd=1, is_tty=True, size=size, color_system=color_system)
    term._private_modes = {7: True, 25: True, 2004: False, 2026: False, 1049: False}
    term._unsupported_private_modes = set()
    out: list[str] = []
    term._emit = out.append  # type: ignore[method-assign]
    return term, out


def test_spinner_tick_is_wall_clock_throttled() -> None:
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(chrome_only=True))
    app.state.working.run_active = True
    start = app.state.working.spinner_tick
    app.begin_render_frame(width=80, now=10.0)
    assert app.state.working.spinner_tick == start + 1
    app.begin_render_frame(width=80, now=10.0 + _SPINNER_TICK_SECONDS / 2)
    assert app.state.working.spinner_tick == start + 1
    app.begin_render_frame(width=80, now=10.0 + _SPINNER_TICK_SECONDS + 0.001)
    assert app.state.working.spinner_tick == start + 2


def test_streaming_main_loop_coalesces_deltas_to_spinner_cadence() -> None:
    term = StubTerminal(width=80, height=24, chrome_only=True)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=term)
    app.state.working.run_active = True
    app.state.working.stream_dispatch = "d1"
    app.running = True
    worker = threading.Thread(target=app._main_loop, daemon=True)
    worker.start()
    try:
        time.sleep(0.05)
        start_frames = len(term.frames)
        t0 = time.monotonic()
        seq = 1
        while time.monotonic() - t0 < 0.5:
            ev = StreamEvent(
                session_id="s1",
                sequence=seq,
                type="core.model_delta",
                run_id="r1",
                revision_id="rev-1",
                source="model",
                actor="model",
                payload={"dispatch_id": "d1", "text": "a"},
            )
            app.event_queue.put(StreamEventEvent(frame=EventFrame(session_id="s1", event=ev), session_id="s1", generation=app._generation))
            seq += 1
            time.sleep(0.0075)
        elapsed = time.monotonic() - t0
        frames = len(term.frames) - start_frames
        assert frames / elapsed <= 15.0
    finally:
        app.running = False
        worker.join(timeout=2.0)


def test_cursor_visibility_is_atomic_inside_dec_2026_sync_block() -> None:
    term, out = _make_tty_terminal()
    assert term._paint_begin().index(SYNC_BEGIN) < term._paint_begin().index(HIDE_CURSOR)
    assert term._paint_end(show_cursor=True).index(SHOW_CURSOR) < term._paint_end(show_cursor=True).index(SYNC_END)
    assert term._paint_end(show_cursor=False).index(HIDE_CURSOR) < term._paint_end(show_cursor=False).index(SYNC_END)

    term.paint_frame(TuiFrame(chrome_rows=("a", "b"), cursor=(0, 1)))
    term._resize = True
    term._size = (42, 24)
    term.paint_frame(TuiFrame(chrome_rows=("c", "d"), cursor=(0, 1)))
    term._resize = True
    term._size = (80, 24)
    term.commit_rows(["settled"])

    raw = "".join(out)
    assert raw.count(SYNC_BEGIN) == 3
    assert raw.count(SYNC_END) == 3
    depth = 0
    for match in re.finditer(r"\x1b\[\?(?:2026[hl]|25[hl])", raw):
        token = match.group(0)
        if token == SYNC_BEGIN:
            depth += 1
        elif token == SYNC_END:
            depth -= 1
        else:
            assert depth > 0, f"Cursor toggle {token!r} emitted outside sync block"


def test_reflow_row_metrics_handles_cjk_and_cursor_column() -> None:
    row = "╭" + "─" * 78 + "╮"
    assert _reflow_row_metrics(row, 42) == (2, 0)
    mixed = "│❯ 你好世界 hello world 你好世界 hello world 你好世界 end"
    phys_rows, cur_phys = _reflow_row_metrics(mixed, 42, cursor_col=50)
    assert phys_rows == 2
    assert cur_phys == 1
    assert _reflow_row_metrics("▎ ❯ hi" + " " * 70, 42, cursor_col=6) == (1, 0)


def test_unsupported_private_modes_are_honored() -> None:
    term, out = _make_tty_terminal()
    term._unsupported_private_modes = {7, 25, 2004, 2026, 1049}
    term._enter_application_mode()
    assert "\x1b[?2004h" not in "".join(out)
    out.clear()
    term.enter_alt_screen()
    assert not term._alt and not out
    assert term._paint_begin() == ""
    assert term._paint_end() == ""
    assert term._frame_row_width() == 79
    # Permanently reset autowrap (mode 7 == False) keeps full width.
    term._private_modes[7] = False
    assert term._frame_row_width() == 80


def test_commit_rows_defers_while_alt_screen_active_and_forwards_color_system() -> None:
    term, out = _make_tty_terminal(size=(20, 10), color_system=None)
    term._alt = True
    term.commit_rows(["\x1b[31mdeferred line that wraps cleanly\x1b[0m"])
    assert out == []
    term.leave_alt_screen()
    joined = "".join(out)
    assert "deferred line" in joined
    assert "\x1b[31m" not in joined


@pytest.mark.skipif(os.name != "posix", reason="PTY required")
def test_winch_seq_wakes_main_loop_promptly() -> None:
    import fcntl
    import struct
    import termios

    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        term = Terminal(input_fd=slave, output_fd=slave, is_tty=True, size=(80, 24))
        term._private_modes = {7: True, 25: True, 2004: False, 2026: False, 1049: False}
        app = CoreTuiApp(StubClient(), session_id="s1", terminal=term)
        app.running = True
        worker = threading.Thread(target=app._main_loop, daemon=True)
        worker.start()
        try:
            time.sleep(0.1)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            t0 = time.monotonic()
            term._on_winch(signal.SIGWINCH, None)
            while term.width != 100 and time.monotonic() - t0 < 1.0:
                time.sleep(0.005)
            assert term.width == 100
            assert (time.monotonic() - t0) < 0.25
        finally:
            app.running = False
            worker.join(timeout=2.0)
    finally:
        os.close(slave)
        os.close(master)


def test_maybe_welcome_uses_content_width() -> None:
    class _NarrowContentTerminal(StubTerminal):
        @property
        def content_width(self) -> int:
            return 40

    term = _NarrowContentTerminal(width=80, height=24, chrome_only=True)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=term)
    app.state.welcomed_sessions.clear()
    app._maybe_welcome()
    assert term.committed
    assert all(visible_width(row) <= 40 for row in term.committed)


def test_diff_expands_tabs_fills_gutter_bg_and_indents_wrapped_lines() -> None:
    tinted = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="tinted"), surfaces="tinted")
    diff = DiffViewData(
        before="def f():\n\treturn 1\n",
        after="def f():\n\treturn 'a very long string that should wrap cleanly inside narrow width'\n",
        path="t.py",
    )
    rows = render_diff(diff, 36, tinted)
    assert all("\x09" not in row and "\t" not in row and "\\x09" not in row for row in rows)
    added_rows = [row for row in rows if "+" in Text.from_ansi(row).plain and "return" in Text.from_ansi(row).plain]
    assert added_rows
    assert visible_width(added_rows[0]) == 36
    parsed = Text.from_ansi(added_rows[0])
    assert parsed.spans[0].style is not None and not isinstance(parsed.spans[0].style, str) and parsed.spans[0].style.bgcolor is not None
    # Continuation lines preserve gutter indent spaces (4-char line number + 1-char marker).
    plain = [Text.from_ansi(r).plain for r in rows]
    added_idx = next(i for i, line in enumerate(plain) if "return 'a very" in line)
    assert plain[added_idx + 1].startswith("     ")


def test_user_message_tinted_fills_rail_gap_and_full_width() -> None:
    tinted = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="tinted"), surfaces="tinted")
    rows = render_user_message("hi", 30, tinted)
    assert len(rows) == 1
    assert visible_width(rows[0]) == 30
    parsed = Text.from_ansi(rows[0])
    assert len(parsed.plain) == 30
    # Every cell including the rail gap (index 1) and trailing pad carries a bgcolor.
    covered = [False] * 30
    for span in parsed.spans:
        if span.style is not None and not isinstance(span.style, str) and span.style.bgcolor is not None:
            for idx in range(span.start, min(span.end, 30)):
                covered[idx] = True
    assert all(covered), f"Uncovered cells in tinted user message: {covered}"


def test_term_text_tabs_and_apc_dcs_charset_escapes() -> None:
    assert visible_width("ab\tcd") == 6
    assert visible_width("\x1b_Ga=T;payload\x1b\\ok") == 2
    assert visible_width("\x1bP1$r0 q\x1b\\ok") == 2
    assert visible_width("\x1b(Bhello") == 5
    assert "\t" not in clamp_row("ab\tcdef", 5)
    assert visible_width(clamp_row("ab\tcdef", 5)) <= 5
    assert wrap_plain("a\tb\tc", 6) == ["a   b", "c"]


def test_prefixed_rows_uses_visible_width_and_thinking_is_grapheme_safe() -> None:
    rows = prefixed_rows("你好", "one\ntwo", Styles(None), slot="text")
    assert rows[1] == "     two"
    text = "e\u0301" * 40
    collapsed = render_thinking(text, 80, Styles(None), collapsed=True)
    assert len(collapsed) == 1
    assert visible_width(collapsed[0]) <= 80
    assert not collapsed[0].endswith("\u0301…")


def test_overlays_respect_short_height_and_scroll_form_and_ask() -> None:
    styles = Styles(None)
    fields = tuple(FormField(name=f"f{i}", label=f"Field {i}") for i in range(15))
    form = InteractiveForm(FormViewData(fields=fields, action="x.submit"), title="Big Form")
    form.active_index = 12
    form_rows = form.render_rows(60, styles, max_rows=10, panel_box=rich_box.ROUNDED)
    assert len(form_rows) <= 10
    assert "Field 12" in plain_rows(form_rows)

    ask_req = AskRequest(
        request_id="req-1",
        session_id="s1",
        revision_id="rev-1",
        owner="ask",
        title="Questions",
        questions=fields,
        context=(),
        media=(),
        timeout_ms=None,
    )
    ask = InteractiveAsk(ask_req)
    ask.active_index = 12
    ask_rows = ask.render_rows(60, styles, max_rows=10, panel_box=rich_box.ROUNDED)
    assert len(ask_rows) <= 10
    assert "Field 12" in plain_rows(ask_rows)

    # Grapheme-safe Backspace on combining character in Form and Ask.
    form.active_index = 0
    form.values["f0"] = "ae\u0301"
    form.handle_key(Key("backspace"))
    assert form.values["f0"] == "a"
    ask.active_index = 0
    ask.values["f0"] = "ae\u0301"
    ask.handle_key(Key("backspace"))
    assert ask.values["f0"] == "a"

    # InteractiveUiOverlay enforces max_rows cleanly.
    ui_ov = InteractiveUiOverlay(UiViewData(root=ui.col(*(ui.text(f"L{i}") for i in range(30)))), title="Scroll")
    ui_rows = ui_ov.render_rows(60, styles, max_rows=10, panel_box=rich_box.SQUARE)
    assert len(ui_rows) <= 10
    assert ui_ov._max_scroll > 0

    # Short terminal render_frame never overflows height with max(6, ...) floor.
    short_term = StubTerminal(width=60, height=4, chrome_only=True)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=short_term)
    app.state.overlays.show(form)
    app._render_frame()
    assert len(short_term.frames[-1]) <= 4

    # 60x18 boxed theme picker keeps bottom border and hint line visible.
    entries = tuple(ThemeEntry(name=f"theme-{i}", background="dark", source="builtin") for i in range(10))
    picker = InteractiveThemePicker(entries, current_theme="theme-0")
    tp_rows = picker.render_rows(60, styles, max_rows=17, panel_box=rich_box.ROUNDED)
    assert len(tp_rows) <= 17
    plain_tp = [Text.from_ansi(r).plain for r in tp_rows]
    assert "╰" in plain_tp[-1] and "╯" in plain_tp[-1]
    assert "Esc revert" in plain_tp[-2]


def test_composer_status_padding_dense_stability_gutter_color_and_narrow_width() -> None:
    styles = Styles(ColorSystem.STANDARD)
    box_comp = Composer(styles=styles, width=40, style="box", gutter="prompt", padding="compact")
    status_row = box_comp._status_row("working")
    assert status_row is not None and visible_width(status_row) == 40

    dense_comp = Composer(styles=styles, width=40, style="band", gutter="prompt", padding="compact")
    idle_rows = list(dense_comp.render(""))
    idle_cursor = dense_comp.cursor_position
    active_rows = list(dense_comp.render("working"))
    active_cursor = dense_comp.cursor_position
    assert len(idle_rows) == len(active_rows)
    assert idle_cursor == active_cursor
    assert "\x1b[" in active_rows[0]

    # input_label must not strip prompt cursor foreground color via nested \x1b[39m.
    labeled = Composer(styles=styles, width=40, style="rail", gutter="prompt", padding="compact")
    labeled.input_label = "Shell"
    labeled.input_label_slot = "warning"
    row_text = Text.from_ansi(list(labeled.render())[0])
    cursor_idx = row_text.plain.index("❯")
    assert any(span.start <= cursor_idx < span.end for span in row_text.spans)

    # Narrow width=3 never exceeds 3 cells and rail paste-fold inset matches renderer.
    narrow = Composer(styles=Styles(None), width=3, style="box", gutter="prompt", padding="compact")
    narrow.set_text("abcdef")
    assert all(visible_width(r) <= 3 for r in narrow.render())
    rail = Composer(styles=Styles(None), width=40, style="rail", gutter="prompt", padding="compact")
    assert rail._layout_width() == 36


def test_palette_cursor_theme_contrast_and_styles_fg_no_redundant_reset() -> None:
    palette = InteractivePalette((PaletteEntry(id="a", label="Alpha", detail="", category="command"),))
    rendered = plain_rows(palette.render_rows(60, Styles(None)))
    assert "❯" in rendered

    for name, keys in (
        ("catppuccin-latte", ("warning", "dim", "success")),
        ("tokyonight", ("dim",)),
        ("nord", ("dim",)),
    ):
        theme = resolve_theme(name, themes_dir=Path("/nonexistent"))
        surface = theme.palette["surface"]
        for key in keys:
            assert contrast_ratio(theme.palette[key], surface) >= 3.0, f"{name}.{key} contrast < 3.0"
        assert contrast_ratio(theme.get("diff_lineno").fg or "", surface) >= 3.0

    # Styles.fg with rule.fg == None returns plain text without redundant \x1b[39m.
    assert Styles(ColorSystem.STANDARD).fg("text", "plain") == "\x1b[39mplain\x1b[39m"


def test_run_embedded_tui_propagates_sigterm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    from voidcode.tui import entrypoint

    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()

    delegated: list[int] = []
    original_handler = signal.getsignal(signal.SIGTERM)

    def fake_prev(signum: int, _frame: object) -> None:
        delegated.append(signum)

    class _FakeApp:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.state = type("S", (), {"session_id": "", "working": type("W", (), {"run_active": False})()})()

        def run(self) -> int:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
            return 0

    monkeypatch.setattr("voidcode._session_transport.open_session_transport", lambda **_kw: nullcontext(StubClient()))
    monkeypatch.setattr(entrypoint, "CoreTuiApp", _FakeApp)
    signal.signal(signal.SIGTERM, fake_prev)
    try:
        assert entrypoint.run_embedded_tui(ws, state) == 0
        assert delegated == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, original_handler)
