"""Exercise a prefilled shared command form in a real terminal, no model provider."""

import os
from pathlib import Path

import pytest

from tests.fixtures.tui_pty import TuiPty
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


@pytest.mark.parametrize(("width", "height"), [(40, 18), (100, 28)])
def test_edit_long_goal_draft_and_cancel_in_real_terminal(tmp_path: Path, width: int, height: int) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    plugins = {name: {"enabled": name == "goal"} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}), encoding="utf-8")
    objective = "HEAD-MARK " + "word " * 250 + " END-MARK"
    with open_core(workspace, state_dir=state) as core:
        core.auto_drain = False
        session = core.create_session().session_id
        revision = core.command_catalog().revision_id
        assert core.invoke_command(session, "goal.set", {"objective": objective}, expected_revision=revision).status == "ok"
        assert core.invoke_command(session, "goal.pause", {}, expected_revision=revision).status == "ok"

    with TuiPty(workspace, state, width=width, height=height, session_id=session) as terminal:
        terminal.until("no model")
        terminal.send(b"/goal\r")
        terminal.until("Edit goal", timeout=8)
        terminal.send(b"\r")
        terminal.until("END-MARK▏", timeout=8)
        assert "Token Budget" in terminal.screen.visible()
        assert "Ctrl+S submit" in terminal.screen.visible()
        terminal.send(b"\x1b[D" * 4 + b"X")
        terminal.until("X▏MARK", timeout=8)
        terminal.send(b"\x1b[H")
        terminal.until("▏HEAD-MARK", timeout=8)
        terminal.send(b"\x1b[F")
        terminal.until("XMARK▏", timeout=8)
        terminal.send(b"\t")
        terminal.until("> Token Budget", timeout=8)
        terminal.send(b"\x1b[Z")
        terminal.until("XMARK▏", timeout=8)
        terminal.send(b"\x13")
        terminal.until_gone("Ctrl+S submit", timeout=8)
        terminal.send(b"\x1b")
        terminal.settle(0.2)
        terminal.send(b"/goal\r")
        terminal.until("Edit goal", timeout=8)
        terminal.send(b"\r")
        terminal.until("XMARK▏", timeout=8)
        terminal.send(b"SHOULD-NOT-SAVE")
        terminal.until("SHOULD-NOT-SAVE▏", timeout=8)
        terminal.send(b"\x1b")
        terminal.until_gone("Ctrl+S submit", timeout=8)
        terminal.quit()

    with SqliteStore(state / "voidcode.db") as store:
        saved, _version = store.plugin_state("goal", "session", session)
        assert saved is not None
        assert saved["objective"] == objective[:-4] + "X" + objective[-4:]
        assert saved["status"] == "paused"
