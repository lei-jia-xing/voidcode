"""External draft editing preserves recovery boundaries in real terminal input."""

import os
import shlex
import stat
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.tui_pty import AnsiScreen, TuiPty
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, editor: str) -> Path:
    home, workspace, editor_temp = (tmp_path / name for name in ("home", "workspace", "editor-temp"))
    for directory in (home, workspace, editor_temp):
        directory.mkdir()
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(home))
    for variable, suffix in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
        monkeypatch.setenv(variable, str(home / suffix))
    monkeypatch.setenv("TMPDIR", str(editor_temp))
    script = tmp_path / "fake_editor.py"
    script.write_text("from pathlib import Path\nimport sys\np = Path(sys.argv[1])\n" + editor, encoding="utf-8")
    monkeypatch.setenv("VISUAL", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
    monkeypatch.delenv("EDITOR", raising=False)
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config("providers")}), encoding="utf-8")
    return workspace


def _caret(screen: AnsiScreen, text: str, offset: int) -> bool:
    row, col = screen.cursor_cell
    lines = screen.visible().splitlines()
    return 0 <= row < len(lines) and text in lines[row] and col == lines[row].find(text) + offset


@pytest.mark.parametrize("changed", [False, True])
def test_external_editor_uses_one_existing_draft_undo_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool) -> None:
    original, edited = "important original draft", "edited externally"
    editor = f"p.write_text({edited!r}, encoding='utf-8')\n" if changed else "pass\n"
    workspace = _workspace(tmp_path, monkeypatch, editor)
    caret = len(original) - 8
    with TuiPty(workspace, tmp_path / "state", width=100, height=24) as term:
        term.until("no model")
        term.type_and_move_left(original, 8)
        term.send(b"\x07")
        if changed:
            term.until("Draft updated")
            term.until_screen(lambda screen: _caret(screen, edited, len(edited)), "external edited text")
            term.send(b"\x1f")  # Ctrl+_ (undo)
            term.until_screen(lambda screen: _caret(screen, original, caret), "original draft and caret restored")
            term.send(b"\x19")  # Ctrl+Y (redo)
            term.until_screen(lambda screen: _caret(screen, edited, len(edited)), "external text redone")
        else:
            term.until("Draft unchanged")
            term.until_screen(lambda screen: _caret(screen, original, caret), "no-op kept caret")
            term.send(b"\x1f")
            term.until_gone(original)
            term.send(b"\x19")
            term.until_screen(lambda screen: _caret(screen, original, caret), "no-op retained typing history")
        term.send(b"\x03")
        term.until("Up to restore")
        term.quit()
    assert not list((tmp_path / "editor-temp").iterdir())


def test_invalid_external_editor_encoding_keeps_original_and_private_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = "important original draft"
    raw = "private edited draft".encode("utf-16")
    workspace = _workspace(tmp_path, monkeypatch, f"p.write_bytes({raw!r})\n")
    caret = len(original) - 8
    with TuiPty(workspace, tmp_path / "state", width=100, height=24) as term:
        term.until("no model")
        term.type_and_move_left(original, 8)
        term.send(b"\x07")
        term.until("Editor result is not UTF-8")
        term.until("Edited file retained at")
        term.until_screen(lambda screen: _caret(screen, original, caret), "original editable draft kept")
        assert term.process.poll() is None
        (recovery,) = (tmp_path / "editor-temp").glob("voidcode-draft-*/draft-*.md")
        assert recovery.read_bytes() == raw
        assert stat.S_IMODE(recovery.parent.stat().st_mode) & 0o077 == 0
        assert b"private edited draft" not in term.output
        term.send(b"\x1f")
        term.until_gone(original)
        term.quit()


def test_handoff_from_palette_is_one_undoable_draft_edit(tmp_path: Path) -> None:
    from tests.fixtures.core_factory import loopback_server
    from tests.provider_loopback import openai_response

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    replies = [
        openai_response(message={"role": "assistant", "content": "FIRST-REPLY"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "HANDOFF-BRIEF"}, finish="stop"),
    ]
    with loopback_server(replies) as provider:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers", "compaction"),
                    "model": {"model": "endpoint/test-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with TuiPty(workspace, tmp_path / "state", width=120, height=38) as term:
            term.until("test-model")
            term.send(b"initial history\r")
            term.until("FIRST-REPLY")
            original = "unsent important draft"
            caret = len(original) - 5
            term.type_and_move_left(original, 5)
            term.until_screen(lambda screen: _caret(screen, original, caret), "original draft and caret")
            term.send(b"\x1bp")
            term.until("Command Palette")
            term.send(b"handoff")
            term.until("/handoff")
            term.send(b"\r")
            term.until("Session Handoff")
            term.until("Load into current composer")
            term.send(b"\t\t\r")
            term.until("Draft loaded in composer")
            term.send(b"\x1f")
            term.until_screen(lambda screen: _caret(screen, original, caret), "undo restores pre-handoff draft and caret")
            term.send(b"\x19")
            term.until_screen(lambda screen: _caret(screen, "HANDOFF-BRIEF", len("HANDOFF-BRIEF")), "redo restores handoff draft without submission")
            assert len(provider.requests) == 2
            term.send(b"\x03")
            term.until("Up to restore")
            term.quit()
