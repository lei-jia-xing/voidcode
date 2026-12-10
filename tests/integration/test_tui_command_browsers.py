"""Real PTY acceptance for detail actions, prepared forms and passive replay."""

from __future__ import annotations

import errno
import os
import re
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.tui_pty import TuiPty
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.capabilities.providers.native.model_catalog import static_catalog_model_ids
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml, load_config
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk.commands import PrefixEntry

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


class _TerminalProcess:
    def __init__(self, workspace: Path, state: Path, *, width: int, height: int, palette: str, session_id: str | None = None):
        import fcntl
        import termios

        master, slave = os.openpty()
        self.master = master
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
        env = dict(os.environ)
        env.pop("NO_COLOR", None)
        env.pop("COLORTERM", None)
        env.update({"TERM": "ansi", "COLORFGBG": palette, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")})
        args = [sys.executable, "-m", "voidcode", "--workspace", str(workspace), "--state-dir", str(state)]
        if session_id:
            args.extend(["--session-id", session_id])
        try:
            self.process = subprocess.Popen(args, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
        finally:
            os.close(slave)
        self.output = bytearray()

    @property
    def text(self) -> str:
        return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", self.output.decode("utf-8", errors="replace"))

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def until(self, marker: str, *, timeout: float = 12) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker in self.text:
                return
            readable, _, _ = select.select([self.master], [], [], 0.05)
            if readable:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                self.output.extend(chunk)
            elif self.process.poll() is not None:
                break
        raise AssertionError(f"Terminal never displayed {marker!r}; exit={self.process.poll()}, tail={self.text[-3000:]!r}")

    def quit(self) -> None:
        self.send(b"\x03\x03")
        assert self.process.wait(timeout=8) == 0

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        os.close(self.master)


@pytest.mark.parametrize("width,height,palette", [(80, 24, "15;0")])
def test_todo_add_actions_and_restart_replay_in_real_terminal(tmp_path: Path, width: int, height: int, palette: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    plugins["todo"] = {"enabled": True}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}))
    terminal = _TerminalProcess(workspace, state, width=width, height=height, palette=palette)
    try:
        terminal.until("no model")
        footer_spans = re.findall(r"\x1b\[([0-9;]+)m([^\x1b]*no model[^\x1b]*)", terminal.output.decode("utf-8", errors="replace"))
        assert any("39" in codes.split(";") for codes, _text in footer_spans), "Footer did not use terminal default foreground"
        terminal.send(b"/todo\r")
        terminal.until("❯ Add tasks")
        terminal.send(b"\r")
        terminal.until("Tasks (one per line)")
        terminal.send(b"\t\x1b[200~PTY first\nPTY second\x1b[201~\x13")
        terminal.until("Edit: PTY second")
        terminal.quit()
    finally:
        terminal.close()
    store = SqliteStore(state / "voidcode.db")
    try:
        session_id = store.sessions(workspace=str(workspace))[0].session_id
        data, _version = store.plugin_state("todo", "session", session_id)
        state_data = as_mapping(data, what="todo session state")
        assert state_data["revision"] == 1
        phase = as_mapping(as_sequence(state_data["phases"], what="phases")[0], what="phase")
        tasks = [as_mapping(task, what="task") for task in as_sequence(phase["tasks"], what="tasks")]
        assert [task["content"] for task in tasks] == ["PTY first", "PTY second"]
        assert [task["status"] for task in tasks] == ["in_progress", "pending"]
        stored_ids = [str(task["id"]) for task in tasks]
        assert len(stored_ids) == len(set(stored_ids)) == 2
        assert all(len(task_id) == 32 for task_id in stored_ids)
    finally:
        store.close()
    reopened = _TerminalProcess(workspace, state, width=width, height=height, palette=palette, session_id=session_id)
    try:
        reopened.until("PTY first")
        reopened.until("no model")
        assert "Tab action" not in reopened.text, "History replay reopened an interactive detail"
        reopened.quit()
    finally:
        reopened.close()


def test_model_picker_filters_cancels_and_switches_in_real_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    current = f"openai/{static_catalog_model_ids('openai')[0]}"
    target = f"deepseek/{static_catalog_model_ids('deepseek')[0]}"
    plugins = {name: {"enabled": name == "providers"} for name in bundled_sources()}
    original = dumps_toml({"plugins": plugins, "providers": {"openai": {"api_key": "test-key"}}, "model": {"model": current}})
    path = workspace / "voidcode.toml"
    path.write_text(original, encoding="utf-8")

    with TuiPty(workspace, tmp_path / "state", width=100) as terminal:
        terminal.until(current)
        terminal.send(b"/effort\r")
        terminal.until("=== Effort (admitted) ===")
        terminal.until("  current: unknown")
        terminal.until("  supported levels:")

        terminal.send(b"/session\r")
        terminal.until("Active Sessions")
        terminal.send(b"\x1b")
        terminal.until_gone("Active Sessions")
        terminal.send(b"/model\r")
        terminal.until(f"{current} [current]")
        terminal.send(b"no-such-test-model")
        terminal.until("No matches")
        terminal.send(b"\x1b")
        terminal.until_gone("No matches")
        terminal.send(b"\x1b")
        terminal.until_gone("Choose a model")
        assert path.read_text(encoding="utf-8") == original

        terminal.send(b"/model\r")
        terminal.until("Choose a model")
        terminal.send(target.encode("utf-8"))
        terminal.until(f"Filter: {target}")
        terminal.send(b"\r")
        terminal.until("Model switched:")
        terminal.until(target)
        assert load_config(workspace).model.model == target
        terminal.send(b"/providers models deepseek\r")
        terminal.until("shipped catalog model")
        assert load_config(workspace).model.model == target
        terminal.quit()


def test_goal_tab_explains_subcommands_and_enter_opens_panel_in_real_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    plugins = {name: {"enabled": name == "goal"} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}), encoding="utf-8")
    with open_core(workspace, state_dir=state) as core:
        core.auto_drain = False
        session = core.create_session().session_id
        revision = core.command_catalog().revision_id
        assert core.invoke_command(session, "goal.set", {"objective": "Keep the existing goal"}, expected_revision=revision).status == "ok"
        assert core.invoke_command(session, "goal.pause", {}, expected_revision=revision).status == "ok"

    with TuiPty(workspace, state, width=100, session_id=session) as terminal:
        terminal.until("no model")
        terminal.send(b"/help\r")
        terminal.until("Unknown command: /help")

        terminal.send(b"/goal\t")
        terminal.until("/goal set")
        terminal.until("[objective] — Edit current goal")
        assert "/goal load" not in terminal.screen.visible()
        assert "expected_goal" not in terminal.screen.visible()
        assert "expected_state_version" not in terminal.screen.visible()
        terminal.send(b"edit\r")
        terminal.until("Edit Goal")
        terminal.send(b"\x1b")
        # Wait for the composer redraw, not just the erasure of an overlay row.
        composer_row = "▎ ❯"
        terminal.until_screen(lambda screen: composer_row in screen.visible() and "Edit Goal" not in screen.visible(), "composer after edit")

        terminal.send(b"/goal\r")
        terminal.until("Keep the existing goal")
        terminal.until("Edit goal")
        terminal.send(b"\t\t\r")
        terminal.until("Replace Goal")
        terminal.send(b"\x1b")
        terminal.until_screen(lambda screen: composer_row in screen.visible() and "Replace Goal" not in screen.visible(), "composer after replace")
        terminal.send(b"/quit\r")
        assert terminal.process.wait(timeout=10) == 0


def test_prefix_feedback_and_safe_shell_path_completion_in_real_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    (workspace / "shell completion.txt").write_text("FILE-COMPLETION-OK\n", encoding="utf-8")
    plugins = {name: {"enabled": name in {"files", "user_shell"}} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}), encoding="utf-8")
    with open_core(workspace, state_dir=state) as core:
        core.auto_drain = False
        session = core.create_session().session_id
        shell = next(command for command in core.command_catalog().commands if command.name == "shell")
        assert shell.entry == PrefixEntry(prefix="!", argument="command", label="Shell", dialect="posix")

    with TuiPty(workspace, state, width=100, session_id=session) as terminal:
        terminal.until("no model")
        terminal.send(b"!")
        terminal.until("Shell")
        terminal.send(b"\x7f")
        terminal.until_gone("Shell")

        terminal.send(b"!cat shell")
        terminal.send(b"\t")
        terminal.until("▎ ❯ shell completion.txt")
        assert any("shell completion.txt" in line and "file" in line for line in terminal.screen.visible().splitlines())
        assert "FILE-COMPLETION-OK" not in terminal.screen.visible()
        terminal.send(b"\t")
        terminal.until_screen(
            lambda screen: "!cat 'shell completion.txt' " in screen.visible(),
            "accepted relative shell path",
        )
        assert "FILE-COMPLETION-OK" not in terminal.screen.visible()
        terminal.send(b"\r")
        terminal.until("FILE-COMPLETION-OK")
        terminal.quit()

    with open_core(workspace, state_dir=state) as core:
        events = core.events_after(session)
        shell_events = [event for event in events if event.event_type == "plugin.user_shell.shell_executed"]
        assert len(shell_events) == 1
        payload = shell_events[0].payload
        assert str(payload["command"]).strip() == "cat 'shell completion.txt'"
        assert payload["exit_code"] == 0
        stdout_artifact = as_mapping(payload["stdout_artifact"], what="stdout_artifact")
        assert stdout_artifact["bytes"] == len(b"FILE-COMPLETION-OK\n")
        assert core.read_artifact(str(stdout_artifact["sha256"])).data == b"FILE-COMPLETION-OK\n"
        assert not any(event.event_type == "core.user_message" for event in events)
