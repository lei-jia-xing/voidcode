"""Unsent prompt edits survive real terminal controls without calling a provider."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.tui_pty import TuiPty
from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_edit_clear_recall_in_real_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}), encoding="utf-8")
    with TuiPty(workspace, tmp_path / "state", width=100) as terminal:
        terminal.until("no model")
        terminal.send(b"\x1b[200~first line\nessential detail\x1b[201~")
        terminal.until("essential detail")
        terminal.send(b"\x15")
        terminal.until_gone("essential detail")
        terminal.send(b"\x1f")
        terminal.until("essential detail")
        terminal.send(b"\x03")
        terminal.until("Up to restore")
        terminal.until_gone("essential detail")
        terminal.send(b"\x1b[A")
        terminal.until("essential detail")
        terminal.until_gone("Up to restore")
        terminal.send(b"\x03")
        terminal.until("Up to restore")
        terminal.quit()
