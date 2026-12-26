"""Real PTY acceptance for detail actions, prepared forms and passive replay."""

from __future__ import annotations

import base64
import os
import re
import threading
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.capabilities.providers.native.model_catalog import static_catalog_model_ids
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml, load_config
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk.commands import PrefixEntry

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@pytest.mark.parametrize("width,height,palette", [(80, 24, "15;0")])
def test_todo_add_actions_and_restart_replay_in_real_terminal(tmp_path: Path, width: int, height: int, palette: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    plugins["todo"] = {"enabled": True}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}))
    terminal = TuiPty(workspace, state, width=width, height=height, palette=palette)
    try:
        terminal.until("no model")
        footer_spans = re.findall(r"\x1b\[([0-9;]+)m([^\x1b]*no model[^\x1b]*)", terminal.output.decode("utf-8", errors="replace"))
        assert any("39" in codes.split(";") for codes, _text in footer_spans), "Footer did not use terminal default foreground"
        terminal.send(b"/todo\r")
        terminal.until("❯ Add tasks")
        terminal.send(b"\r")
        terminal.until("Tasks (one per line)")
        long_text = "word " * 85 + "tyop"
        terminal.send(b"\t\x1b[200~" + long_text.encode() + b"\nPTY second\x1b[201~\x13")
        terminal.until("Edit: PTY second")
        store = SqliteStore(state / "voidcode.db")
        try:
            session = store.sessions(workspace=str(workspace))[0].session_id
            snapshot, _ = store.plugin_state("todo", "session", session)
            old_id = snapshot["phases"][0]["tasks"][0]["id"]
        finally:
            store.close()
        terminal.send(b"\t\r")
        terminal.until("Task text")
        terminal.send(b"\x7f" * 4 + b"typo\x13")
        terminal.until("Edit: PTY second")
        terminal.quit()
    finally:
        terminal.close()
    store = SqliteStore(state / "voidcode.db")
    try:
        session_id = store.sessions(workspace=str(workspace))[0].session_id
        data, _version = store.plugin_state("todo", "session", session_id)
        state_data = as_mapping(data, what="todo session state")
        assert state_data["revision"] == 2
        phase = as_mapping(as_sequence(state_data["phases"], what="phases")[0], what="phase")
        tasks = [as_mapping(task, what="task") for task in as_sequence(phase["tasks"], what="tasks")]
        assert [task["content"] for task in tasks] == ["word " * 85 + "typo", "PTY second"]
        assert [task["status"] for task in tasks] == ["in_progress", "pending"]
        stored_ids = [str(task["id"]) for task in tasks]
        assert stored_ids[0] == old_id
        assert len(stored_ids) == len(set(stored_ids)) == 2
        assert all(len(task_id) == 32 for task_id in stored_ids)
    finally:
        store.close()
    reopened = TuiPty(workspace, state, width=width, height=height, palette=palette, session_id=session_id)
    try:
        reopened.until("PTY second")
        reopened.until("no model")
        plain = _ANSI_RE.sub("", reopened.output.decode("utf-8", errors="replace"))
        assert "Tab action" not in plain, "History replay reopened an interactive detail"
        reopened.quit()
    finally:
        reopened.close()


def test_plan_review_rejects_missing_draft_and_accidental_enter_in_real_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    plugins = {name: {"enabled": name == "plan"} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}))
    with open_core(workspace, state_dir=state) as core:
        session = core.create_session().session_id
    with TuiPty(workspace, state, width=120, session_id=session) as terminal:
        terminal.until("no model")
        terminal.send(b"/plan check docs\r")
        terminal.until("Plan mode enabled")
        terminal.send(b"/plan approve\r")
        terminal.until("No non-empty plan to approve")
        terminal.until("PLAN: read-only")
        plans = state / "local" / session / "plans"
        plans.mkdir(parents=True, exist_ok=True)
        (plans / "01-check-docs.md").write_text("# Reviewable plan\nVerify documentation.\n")
        terminal.send(b"/plan\r")
        terminal.until("Approve & Execute")
        terminal.send(b"/plan list\r")
        terminal.until("Esc to type")
        terminal.until("PLAN: read-only")
        terminal.send(b"\t\r")
        terminal.until("Plan approved.")
        terminal.quit()


def test_plan_use_offers_saved_plans_in_real_terminal(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    plugins = {name: {"enabled": name == "plan"} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}))
    with open_core(workspace, state_dir=state) as core:
        session = core.create_session().session_id
    plans = state / "local" / session / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / "01-index.md").write_text("# Index design")
    (plans / "02-cache.md").write_text("# Cache design")
    with TuiPty(workspace, state, width=120, session_id=session) as terminal:
        terminal.until("no model")
        terminal.send(b"/plan use\r")
        terminal.until("Session Plans")
        terminal.send(b"cache\r")
        terminal.until("Active plan set to local://plans/02-cache.md")
        terminal.quit()


def test_copy_uses_rendered_markdown_fences_and_preserves_original_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TMUX", raising=False)
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    raw = "> ```sh\n> echo COPYQUOTE\n> ```\n\n- Example:\n\n  ```python\n  if True:\n      print('COPYINDENT')\n  ```"
    with loopback_server([openai_response(message={"role": "assistant", "content": raw}, finish="stop")]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with TuiPty(workspace, state, width=120, height=30) as terminal:
            terminal.until("exact-model")
            terminal.send(b"show examples\r")
            terminal.until("COPYQUOTE")
            terminal.until("COPYINDENT")
            for selection, expected in ((0, "echo COPYQUOTE"), (1, "if True:\n    print('COPYINDENT')"), (2, raw)):
                terminal.send(b"/copy\r")
                terminal.until("Snippets (3/3)")
                before = len(terminal.output)
                terminal.send(b"\x1b[B" * selection + b"\r")
                terminal.until(f"Copied {len(expected.encode())} bytes")
                payload = b"\x1b]52;c;" + base64.b64encode(expected.encode()) + b"\x07"
                assert payload in terminal.output[before:]
            terminal.quit()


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
        # Filter text is editable even before the asynchronous catalog arrives.
        terminal.until_screen(
            lambda screen: f"Filter: {target}" in screen.visible() and "Choose an option" in screen.visible() and f"[1] {target}" in screen.visible(),
            "loaded filtered model choice",
        )
        terminal.send(b"\r")
        terminal.until("Model switched:")
        terminal.until(target)
        assert load_config(workspace).model.model == target
        terminal.quit()


def test_model_picker_never_selects_a_result_before_catalog_arrives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    current = f"openai/{static_catalog_model_ids('openai')[0]}"
    target = f"deepseek/{static_catalog_model_ids('deepseek')[0]}"
    release_listing = threading.Event()
    with loopback_server([]) as server:

        def delayed_listing(request: dict[str, object], _index: int) -> dict[str, object]:
            assert request["method"] == "GET"
            assert release_listing.wait(timeout=15)
            return {"object": "list", "data": [{"id": "fixture-model", "object": "model", "created": 1, "owned_by": "fixture"}]}

        server.before_reply = delayed_listing
        path = workspace / "voidcode.toml"
        original = dumps_toml(
            {
                "plugins": bundled_plugin_config("providers"),
                "model": {"model": current},
                "providers": {
                    "openai": {"api_key": "test-key"},
                    "endpoint": {"api_key": "test-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"},
                },
            }
        )
        path.write_text(original, encoding="utf-8")
        try:
            with TuiPty(workspace, tmp_path / "state", width=100) as terminal:
                terminal.until(current)
                terminal.send(b"/model\r")
                terminal.until("Loading model catalog")
                terminal.send(target.encode("utf-8"))
                terminal.until(f"Filter: {target}")
                assert "Loading model catalog" in terminal.screen.visible()
                terminal.send(b"\r")
                terminal.settle(0.1)
                assert path.read_text(encoding="utf-8") == original

                release_listing.set()
                terminal.until_screen(
                    lambda screen: (
                        "Choose an option" in screen.visible() and f"[1] {target}" in screen.visible() and f"Filter: {target}" in screen.visible()
                    ),
                    "loaded filtered model choice",
                )
                assert path.read_text(encoding="utf-8") == original
                terminal.send(b"\r")
                terminal.until("Model switched:")
                assert load_config(workspace).model.model == target
                terminal.quit()
        finally:
            release_listing.set()
        assert len(server.requests) == 1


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
        terminal.until("TUI Controls:")
        assert "Available commands:" in _ANSI_RE.sub("", terminal.output.decode("utf-8", errors="replace"))

        terminal.send(b"/goal\t")
        terminal.until("/goal")
        assert "/goal set" in terminal.screen.visible()
        assert "/goal load" not in terminal.screen.visible()
        assert "expected_goal" not in terminal.screen.visible()
        assert "expected_state_version" not in terminal.screen.visible()
        terminal.send(b"\x1b")
        terminal.settle(0.15)
        terminal.send(b"\r")
        terminal.until("Keep the existing goal")
        terminal.until("Edit goal")
        terminal.send(b"mistyped command\r")
        terminal.until("Esc to type")
        terminal.send(b"\t")
        composer_row = "▎ ❯"
        terminal.send(b"\r")
        terminal.until("Edit Goal")
        terminal.send(b"\x1b")
        # Wait for the composer redraw, not just the erasure of an overlay row.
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


def test_session_typo_preserves_turn_and_home_export_in_real_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, home, state = (tmp_path / name for name in ("workspace", "home", "state"))
    workspace.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    reply = openai_response(message={"role": "assistant", "content": "original-session-reply"}, finish="stop")
    with loopback_server([reply]) as provider:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
            "plugins": bundled_plugin_config("providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config))
        with TuiPty(workspace, state, width=132) as terminal:
            terminal.until("exact-model")
            terminal.send(b"hello\r")
            terminal.until("original-session-reply")
            terminal.send(b"/session missing-session\r")
            terminal.until("Use /session to choose")
            terminal.send(b'/export md "~/session notes.md"\r')
            terminal.until("Exported ")
            dest = home / "session notes.md"
            original = dest.read_bytes()
            assert b"original-session-reply" in original
            assert not (workspace / "~").exists()
            terminal.send(b'/export md "~/session notes.md"\r')
            terminal.until("already exists")
            assert dest.read_bytes() == original
            for arg, path in (("relative.md", workspace / "relative.md"), (str(tmp_path / "absolute.md"), tmp_path / "absolute.md")):
                terminal.send(f'/export md "{arg}"\r'.encode())
                terminal.until(str(path))
                assert path.read_bytes() == original
            terminal.quit()
        assert len(provider.requests) == 1


def test_session_references_and_archive_match_visible_ids_in_real_terminal(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    ids = ("origin-aaaaaaaa", "refonly-bbbbbbbb", "collisio-cccccccc", "collisio-dddddddd")
    replies = [openai_response(message={"role": "assistant", "content": f"reply-{sid}"}, finish="stop") for sid in ids]
    with loopback_server(replies) as provider:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "test-key", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
            "plugins": bundled_plugin_config("providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config))
        with open_core(workspace, state_dir=state) as core:
            for sid in ids:
                core.create_session(sid)
                assert core.run(f"prompt-{sid}", session_id=sid).status == "completed"
        with TuiPty(workspace, state, width=132, session_id=ids[0]) as terminal:
            terminal.until(f"reply-{ids[0]}")
            terminal.send(b"/session\r")
            terminal.until("refonly-")
            terminal.send(b"\x1b")
            terminal.until_gone("Active Sessions")
            terminal.send(b"/session refonly-\r")
            terminal.until(f"reply-{ids[1]}")
            terminal.send(b"/session collisio\r")
            terminal.until("ambiguous session prefix")
            terminal.send(b"/session\r")
            terminal.until_screen(
                lambda screen: any("refonly-" in row and "[current]" in row for row in screen.visible().splitlines()), "unchanged current session"
            )
            terminal.send(b"\x1b")
            terminal.until_gone("Active Sessions")
            terminal.send(b"/session latest\r")
            terminal.until(f"reply-{ids[3]}")
            terminal.send(b"/session archive refonly-\r")
            terminal.until(f"Archived session branch {ids[1]}")
            terminal.send(b"/session --include-archived\r")
            terminal.until_screen(
                lambda screen: any("refonly-" in row and "[archived]" in row for row in screen.visible().splitlines()), "archived short ID"
            )
            terminal.send(b"\x1b")
            terminal.until_gone("Sessions")
            terminal.send(b"/session prune-plan refonly-\r")
            terminal.until(f"Prune plan for {ids[1]}")
            terminal.send(b"/session unarchive refonly-\r")
            terminal.until(f"Restored session branch {ids[1]}")
            terminal.quit()
        assert len(provider.requests) == len(ids)
