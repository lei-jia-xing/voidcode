"""Real PTY acceptance for /theme live picker and persistence."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.tui_pty import TuiPty
from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml, load_config

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


def test_theme_command_live_picker_and_persistence_in_real_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    original = dumps_toml({"schema_version": 1, "tui": {"style": "boxed"}, "plugins": plugins})
    config_path = workspace / "voidcode.toml"
    config_path.write_text(original, encoding="utf-8")

    with TuiPty(workspace, tmp_path / "state", width=100, height=28) as terminal:
        terminal.until("no model")

        # Bare /theme opens the live-preview picker; filtering + Esc leaves config intact.
        terminal.send(b"/theme\r")
        terminal.until("Colorscheme")
        terminal.until("Preview")
        terminal.send(b"no-such-theme")
        terminal.until("No themes matching")
        terminal.send(b"\x1b")
        terminal.until_gone("No themes matching")
        terminal.until("Preview · native")
        terminal.send(b"\x1b")
        terminal.until_gone("Colorscheme")
        assert config_path.read_text(encoding="utf-8") == original

        # Filtering to a built-in theme updates the live preview card and Enter persists it.
        terminal.send(b"/theme\r")
        terminal.until("Colorscheme")
        terminal.send(b"tokyonight")
        terminal.until("Preview · tokyonight")
        terminal.send(b"\r")
        terminal.until_gone("Colorscheme")
        terminal.until("[Theme saved: tokyonight]")
        assert load_config(workspace).tui.theme == "tokyonight"
        assert load_config(workspace).tui.style == "boxed"

        # Direct /theme <name> switches immediately without opening the modal.
        terminal.send(b"/theme nord\r")
        terminal.until("[Theme saved: nord]")
        assert load_config(workspace).tui.theme == "nord"

        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0
