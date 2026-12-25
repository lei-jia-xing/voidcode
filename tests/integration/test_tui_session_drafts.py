"""Session navigation keeps unsent multimodal input scoped to its originating session."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.png import rgb_png
from tests.fixtures.tui_pty import AnsiScreen, TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore


def _picker(term: TuiPty, current: str) -> None:
    term.send(b"\x1bp")
    term.until("Command Palette")
    term.send(b"session")
    term.until("/session")
    term.send(b"\r")
    term.until("Active Sessions")
    term.until_screen(lambda screen: any(current in line and "[current]" in line for line in screen.visible().splitlines()), f"{current} current")


def _switch(term: TuiPty, source: str, target: str, *, restoring_cleared: bool = False) -> None:
    _picker(term, source)
    term.send(target.encode())
    term.until(f"Filter: {target}")
    term.send(b"\r")
    term.until_gone("Active Sessions")

    def target_footer(screen: AnsiScreen) -> bool:
        lines = screen.visible().splitlines()
        if restoring_cleared:
            return len(lines) >= 2 and "Draft cleared · Up to restore" in lines[-1] and target in lines[-2]
        return target in lines[-1]

    term.until_screen(target_footer, f"{target} status footer")
    _picker(term, target)
    term.send(b"\x1b")
    term.until_gone("Active Sessions")


def _attach(term: TuiPty, path: Path) -> None:
    term.send(b"\x1bi")
    term.until("Image path:")
    term.send(str(path).encode())
    term.send(b"\r")
    term.until(path.name)


def _caret_at(screen: AnsiScreen, draft: str, offset: int) -> bool:
    row, col = screen.cursor_cell
    lines = screen.visible().splitlines()
    return 0 <= row < len(lines) and draft in lines[row] and col == lines[row].find(draft) + offset


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_session_switch_isolates_unsent_text_caret_and_images_until_submit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    source, target = "source-aaaaaa", "target-bbbbbb"
    first, second, other = workspace / "one.png", workspace / "two.png", workspace / "other.png"
    for path, size in ((first, 8), (second, 9), (other, 10)):
        path.write_bytes(rgb_png(size, size))
    answer = openai_response(message={"role": "assistant", "content": "SOURCE-REPLIED", "tool_calls": []}, finish="stop")
    with loopback_server([answer]) as server:
        plugins = {name: {"enabled": name == "providers"} for name in bundled_sources()}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": plugins,
                    "tui": {"show_session": True},
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with open_core(workspace, state_dir=state) as core:
            core.create_session(session_id=source)
            core.create_session(session_id=target)
        with TuiPty(workspace, state, width=120, height=30, session_id=source) as term:
            term.until("exact-model")
            draft = "source draft abc"
            term.type_and_move_left(draft, 3)
            _attach(term, first)
            _attach(term, second)
            term.until_screen(lambda screen: _caret_at(screen, draft, len(draft) - 3), "source draft caret")
            _picker(term, "source-a")
            term.send(b"\x1b")
            term.until_gone("Active Sessions")
            term.until_screen(lambda screen: _caret_at(screen, draft, len(draft) - 3), "cancel kept source caret")
            _switch(term, "source-a", "target-b")
            assert draft not in term.screen.visible()
            assert first.name not in term.screen.visible()
            assert second.name not in term.screen.visible()
            term.type_and_move_left("target draft XYZ", 2)
            _attach(term, other)
            _switch(term, "target-b", "source-a")
            term.until_screen(lambda screen: _caret_at(screen, draft, len(draft) - 3), "restored source caret")
            term.until(first.name)
            term.until(second.name)
            assert other.name not in term.screen.visible()
            assert "target draft XYZ" not in term.screen.visible()
            term.send(b"\r")
            term.until("SOURCE-REPLIED")
            _switch(term, "source-a", "target-b")
            term.until_screen(lambda screen: _caret_at(screen, "target draft XYZ", len("target draft XYZ") - 2), "restored target caret")
            term.until(other.name)
            assert first.name not in term.screen.visible()
            assert second.name not in term.screen.visible()
            _switch(term, "target-b", "source-a")
            assert other.name not in term.screen.visible()
            assert first.name not in term.screen.visible()
            assert second.name not in term.screen.visible()
            assert "target draft XYZ" not in term.screen.visible()
            term.quit()
        assert len(server.requests) == 1
        messages = [as_mapping(message) for message in as_sequence(server.requests[0]["messages"])]
        users = [message for message in messages if message["role"] == "user"]
        assert len(users) == 1
        blocks = [as_mapping(block) for block in as_sequence(users[0]["content"])]
        assert blocks == [
            {"type": "text", "text": draft},
            *[
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()}}
                for path in (first, second)
            ],
        ]
    store = SqliteStore(state / "voidcode.db")
    try:
        assert store.session_row(source).turn == 1
        assert store.session_row(target).turn == 0
    finally:
        store.close()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_clear_recalled_history_preserves_original_draft_across_navigation_and_switch(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    source, target = "source-aaaaaa", "target-bbbbbb"
    answer = openai_response(message={"role": "assistant", "content": "SOURCE-REPLIED"}, finish="stop")
    with loopback_server([answer]) as server:
        plugins = {name: {"enabled": name == "providers"} for name in bundled_sources()}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": plugins,
                    "tui": {"show_session": True},
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=state) as core:
            core.create_session(session_id=source)
            core.create_session(session_id=target)
        with TuiPty(workspace, state, width=120, height=30, session_id=source) as term:
            submitted, original = "submitted-history-marker", "important unsent original"
            term.until("exact-model")
            term.send(submitted.encode() + b"\r")
            term.until("SOURCE-REPLIED")
            # The reply can paint before the run-completed frame; clearing
            # the composer must be tested idle rather than during cancellation.
            term.settle(0.5)
            term.type_and_move_left(original, 4)
            caret = len(original) - 4

            def recall_and_clear() -> None:
                term.send(b"\x1b[A")
                term.until_screen(lambda screen: _caret_at(screen, submitted, 0), "browsed history entry")
                term.settle(0.2)
                term.send(b"\x03")
                term.until("Draft cleared · Up to restore")

            def restore_original() -> None:
                term.send(b"\x1b[A")
                term.until_screen(lambda screen: _caret_at(screen, submitted, 0), "restored history entry")
                term.send(b"\x1b[B")
                term.until_screen(lambda screen: _caret_at(screen, original, caret), "original unsent draft and caret")

            recall_and_clear()
            restore_original()
            recall_and_clear()
            _switch(term, "source-a", "target-b")
            assert "Draft cleared · Up to restore" not in term.screen.visible()
            assert original not in term.screen.visible()
            term.type_and_move_left("other draft", 2)
            _switch(term, "target-b", "source-a", restoring_cleared=True)
            term.until("Draft cleared · Up to restore")
            restore_original()
            assert "other draft" not in term.screen.visible()
            assert len(server.requests) == 1
            term.send(b"\x03")
            term.until("Draft cleared · Up to restore")
            term.quit()
        with SqliteStore(state / "voidcode.db") as store:
            assert store.session_row(source).turn == 1
            assert store.session_row(target).turn == 0
