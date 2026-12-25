"""Public command discovery and argument validation through a physical terminal."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.tui_pty import AnsiScreen, TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


def _draft_is(screen: AnsiScreen, text: str) -> bool:
    return any(line.startswith("▎ ❯") and line[3:].strip() == text for line in screen.visible().splitlines())


def _workspace(tmp_path: Path, config: dict[str, object]) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml(config))
    return workspace, tmp_path / "state"


@pytest.mark.parametrize("width", [39, 80, 120])
def test_slash_help_uses_visible_names_at_all_terminal_widths(tmp_path: Path, width: int) -> None:
    workspace, state = _workspace(tmp_path, {"plugins": bundled_plugin_config("goal")})
    with TuiPty(workspace, state, width=width, height=28) as terminal:
        terminal.until("no model")
        terminal.send(b"/help model\r")
        terminal.until("owner: TUI")
        assert "invocation: /model" in terminal.screen.document
        assert "Unknown command" not in terminal.screen.document

        terminal.send(b"/help /login\r")
        terminal.until("invocation: /login")
        assert "owner: TUI" in terminal.screen.visible()

        terminal.send(b"/help goal s\t")
        terminal.until_screen(lambda screen: _draft_is(screen, "/help goal set"), "help's public path completed, not submitted")
        assert "invocation: /goal set" not in terminal.screen.document
        terminal.send(b"\r")
        terminal.until("invocation: /goal set")
        terminal.send(b"/help goal.set\r")
        terminal.until_screen(lambda screen: screen.document.count("invocation: /goal set") == 2, "canonical help still resolves")

        terminal.send(b"/help not-loaded\r")
        terminal.until_screen(lambda screen: "Unknown command" in screen.document and "not-loaded" in screen.document, "missing command refused")
        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0


@pytest.mark.parametrize("width", [39, 80, 120])
def test_argumentless_controls_do_not_discard_extra_text(tmp_path: Path, width: int) -> None:
    workspace, state = _workspace(tmp_path, {"plugins": bundled_plugin_config()})
    with TuiPty(workspace, state, width=width, height=28) as terminal:
        terminal.until("no model")
        for command in ("/new keep text", "/quit keep text", "/permissions keep text"):
            terminal.send(command.encode() + b"\r")
            terminal.until_screen(lambda screen, command=command: _draft_is(screen, command), "invalid invocation remains editable")
            terminal.settle(0.1)
            assert "takes no arguments" in terminal.screen.document
            assert terminal.process.poll() is None
            terminal.send(b"\x03")
            terminal.until_gone(command)
        store = SqliteStore(state / "voidcode.db")
        try:
            assert len(store.sessions(workspace=str(workspace))) == 1
        finally:
            store.close()

        terminal.send(b"/thinking on\r")
        terminal.until_gone("/thinking on")
        terminal.send(b"/new\r")
        terminal.settle(0.5)
        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0
    store = SqliteStore(state / "voidcode.db")
    try:
        sessions = store.sessions(workspace=str(workspace))
        assert len(sessions) == 2
        assert all(session.turn == 0 for session in sessions)
    finally:
        store.close()


def test_read_only_help_is_available_during_active_model_stream(tmp_path: Path) -> None:
    reply = openai_response(message={"role": "assistant", "content": "STREAM-BEGIN " + "body " * 90 + " STREAM-DONE"}, finish="stop")
    with loopback_server([reply]) as provider:
        provider.stream_delay = 0.07
        provider.stream_chunk_chars = 24
        workspace, state = _workspace(
            tmp_path,
            {
                "plugins": bundled_plugin_config("providers"),
                "providers": {"endpoint": {"api_key": "test-only", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
                "model": {"model": "endpoint/exact-model"},
            },
        )
        with TuiPty(workspace, state, width=100) as terminal:
            terminal.until("exact-model")
            terminal.send(b"perform test\r")
            terminal.until("STREAM-BEGIN")
            assert "STREAM-DONE" not in terminal.screen.document
            terminal.send(b"/help model\r")
            terminal.until("invocation: /model")
            terminal.until("STREAM-DONE")
            assert "working" not in terminal.settle(0.3)
            terminal.send(b"/quit\r")
            assert terminal.process.wait(timeout=10) == 0
        assert len(provider.requests) == 1


def test_large_json_argument_keeps_real_composer_editable(tmp_path: Path) -> None:
    workspace, state = _workspace(tmp_path, {"plugins": bundled_plugin_config("goal")})
    with TuiPty(workspace, state, width=80) as terminal:
        terminal.until("no model")
        draft = b'/goal set {"objective":"local test","token_budget":' + b"9" * 4301 + b"}"
        terminal.send(b"\x1b[200~" + draft + b"\x1b[201~")
        terminal.settle(0.2)
        terminal.send(b"\r")
        terminal.until("Arguments must be valid JSON")
        assert terminal.process.poll() is None
        terminal.send(b"\x01")  # inspect the preserved first logical line at its start
        terminal.until('/goal set {"objective":"local test"')
        terminal.send(b"\x0b")
        terminal.send(b"/help goal set\r")
        terminal.until("invocation: /goal set")
        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0
