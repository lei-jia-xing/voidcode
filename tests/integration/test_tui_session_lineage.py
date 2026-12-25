"""Session list/search distinguish delegation from rewind provenance."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.tui_pty import TuiPty
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage.store import CheckpointKind, EventDraft, SessionStatus


@pytest.fixture
def lineage(tmp_path: Path) -> tuple[Path, Path]:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}))
    with open_core(workspace, state_dir=state) as core:
        core.create_session("root-session")
        core.rewind_session("root-session", through_sequence=0, new_session_id="fork-session")
        core.store.create_child_session(
            "child-session",
            str(workspace),
            core.revision_id,
            parent_session_id="root-session",
            root_session_id="root-session",
            depth=1,
            birth={"root_id": "captured-action", "root_action_budget": None},
        )
        core.store.commit_staged(
            "child-session",
            run_id="child-run",
            revision_id=core.revision_id,
            events=(
                EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "delegate-lineage-probe", "eligible_owners": []}),
                EventDraft(EventType.RUN_COMPLETED, "core", "core", {"result": "ok", "eligible_owners": []}),
            ),
            status=SessionStatus.COMPLETED,
            checkpoint_kind=CheckpointKind.TERMINAL,
        )
    return workspace, state


def test_cli_session_lineage_list_and_search(lineage: tuple[Path, Path]) -> None:
    workspace, state = lineage
    status, output, error = run_cli(workspace, state, "--json", "session", "list")
    assert status == 0, error
    rows = {row["session_id"]: row for row in json.loads(output)["sessions"]}
    assert rows["child-session"]["parent_session_id"] == "root-session"
    assert "forked_from_session_id" not in rows["child-session"]
    assert "parent_session_id" not in rows["root-session"]
    assert "parent_session_id" not in rows["fork-session"]
    assert rows["fork-session"]["forked_from_session_id"] == "root-session"
    status, output, error = run_cli(workspace, state, "--text", "session", "list")
    assert status == 0, error
    lines = output.splitlines()
    assert any("child-sessio" in row and "child of root-ses" in row for row in lines)
    assert any("fork-session" in row and "↳ root-ses@0" in row for row in lines)
    assert any("root-session" in row and "child of" not in row for row in lines)
    status, output, error = run_cli(workspace, state, "--json", "session", "search", "delegate-lineage-probe")
    assert status == 0, error
    hits = json.loads(output)["hits"]
    assert len(hits) == 1 and hits[0]["session"]["parent_session_id"] == "root-session"
    status, output, error = run_cli(workspace, state, "--text", "session", "search", "delegate-lineage-probe")
    assert status == 0, error
    assert "child of root-ses" in output and "delegate-lineage-probe" in output


@pytest.mark.parametrize("arguments", [("list",), ("search", "delegate-lineage-probe")])
def test_child_text_inspection_stays_lightweight(lineage: tuple[Path, Path], arguments: tuple[str, ...]) -> None:
    workspace, state = lineage
    script = """
import sys
from voidcode.cli import main
assert main(sys.argv[1:]) == 0
for module in ("voidcode.bootstrap", "voidcode.core.engine", "voidcode.sdk._client_protocol", "voidcode.sdk.ui"):
    assert module not in sys.modules, module
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "-C", str(workspace), "--state-dir", str(state), "--text", "session", *arguments],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "child of root-ses" in result.stdout


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_tui_picker_labels_delegated_child_and_rewind_separately(lineage: tuple[Path, Path]) -> None:
    workspace, state = lineage
    with TuiPty(workspace, state, width=120, height=30, session_id="root-session") as term:
        term.until("No model selected")
        term.send(b"/session\r")
        term.until("Active Sessions")
        term.until_screen(
            lambda screen: any("child-se" in row and "child of root-ses" in row for row in screen.visible().splitlines()),
            "child lineage marker",
        )
        frame = term.screen.visible()
        assert any("fork-ses" in row and "from root-ses@seq0" in row for row in frame.splitlines())
        assert any("root-ses" in row and "[current]" in row and "child of" not in row for row in frame.splitlines())
        term.send(b"\x1b")
        term.until_gone("Active Sessions")
        term.send(b"/session search delegate-lineage-probe\r")
        term.until("Session Search:")
        term.until_screen(
            lambda screen: any("child-se" in row and "child of root-ses" in row for row in screen.visible().splitlines()),
            "child search lineage marker",
        )
        term.send(b"\x1b")
        term.until_gone("Session Search:")
