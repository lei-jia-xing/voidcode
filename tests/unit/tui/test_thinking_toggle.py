"""Tests for Ctrl+T inline reasoning toggle and /thinking historical overlay."""

from __future__ import annotations

from tests.fixtures.tui_stubs import StubClient, StubTerminal, settle_app
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.transcript import TranscriptEntry, TranscriptPage
from voidcode.tui.keys import Key
from voidcode.tui.rendering import content_rows
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.view_overlays import InteractiveMarkdown


class _ThinkingClient(StubClient):
    def __init__(self, entries: tuple[TranscriptEntry, ...]) -> None:
        super().__init__()
        self._entries = entries

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 200) -> TranscriptPage:
        del session_id, limit
        page = tuple(entry for entry in self._entries if entry.sequence > after_sequence)
        return TranscriptPage(
            entries=page,
            next_sequence=page[-1].sequence if page else after_sequence,
            has_more=False,
            source_events=len(page),
        )


def test_ctrl_t_and_slash_thinking_toggle_inline_expansion() -> None:
    terminal = StubTerminal()
    app = CoreTuiApp(_ThinkingClient(()), session_id="s1", terminal=terminal)
    assert app.state.thinking_expanded is False

    app._handle_composer_key(Key("ctrl+t"))
    assert app.state.thinking_expanded is True
    assert any("Reasoning expanded" in row for row in terminal.committed)

    turn = ProviderTurnResult(output="final answer", reasoning="Step 1: inspect files.\nStep 2: verify fix.")
    collapsed = content_rows(turn, 80, app.styles, thinking_collapsed=True)
    expanded = content_rows(turn, 80, app.styles, thinking_collapsed=not app.state.thinking_expanded)
    assert any("Thought (" in row for row in collapsed)
    assert not any("Step 2: verify fix." in row for row in collapsed)
    assert any("Step 1: inspect files." in row for row in expanded)
    assert any("Step 2: verify fix." in row for row in expanded)

    app._commands.dispatch_slash_command("/thinking off")
    assert app.state.thinking_expanded is False
    app._commands.dispatch_slash_command("/thinking on")
    assert app.state.thinking_expanded is True
    app._commands.dispatch_slash_command("/thinking toggle")
    assert app.state.thinking_expanded is False


def test_slash_thinking_opens_scrollable_overlay_with_committed_reasoning() -> None:
    entries = (
        TranscriptEntry(
            sequence=1,
            run_id="r1",
            revision_id="rev-1",
            source="model",
            content=ProviderTurnResult(output="first", reasoning="Earlier reasoning body"),
        ),
        TranscriptEntry(
            sequence=2,
            run_id="r1",
            revision_id="rev-1",
            source="model",
            content=ProviderTurnResult(output="second", reasoning="Latest reasoning body"),
        ),
    )
    terminal = StubTerminal()
    app = CoreTuiApp(_ThinkingClient(entries), session_id="s1", terminal=terminal)

    app._commands.dispatch_slash_command("/thinking")
    settle_app(app)

    overlay = app.active_overlay
    assert isinstance(overlay, InteractiveMarkdown)
    assert "Reasoning trace (/thinking · 2 block(s))" in overlay.title
    rendered = "\n".join(overlay.render_rows(80, app.styles, max_rows=30))
    assert rendered.index("Latest reasoning body") < rendered.index("Earlier reasoning body")
    assert "Inline mode: collapsed" in rendered


def test_live_reasoning_obeys_mode_and_bounded_preview() -> None:
    app = CoreTuiApp(_ThinkingClient(()), session_id="s1", terminal=StubTerminal())
    app.state.working.stream_dispatch = "dispatch"
    app.state.working.stream_reasoning["dispatch"] = ["HEAD-MARKER " + "中" * 8192 + "\nLAST-LINE"]
    collapsed = app._runtime.live_stream_rows(80)
    assert len(collapsed) == 1
    assert not any("LAST-LINE" in row for row in collapsed)

    app._handle_composer_key(Key("ctrl+t"))
    expanded = app._runtime.live_stream_rows(80)
    assert any("LAST-LINE" in row for row in expanded)
    assert not any("HEAD-MARKER" in row for row in expanded)

    app._handle_composer_key(Key("ctrl+t"))
    assert app._runtime.live_stream_rows(80) == collapsed
