"""Real launch grammar and first-prompt lifecycle; no paid provider traffic."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore


def _rows(state: Path, workspace: Path) -> dict[str, int]:
    with SqliteStore(state / "voidcode.db") as store:
        return {row.session_id: row.turn for row in store.session_rows(str(workspace), limit=100)}


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_fresh_restore_and_initial_prompt_in_real_terminal(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    replies = [openai_response(message={"role": "assistant", "content": text}, finish="stop") for text in ("LAUNCH-OK", "CONTINUE-OK", "LITERAL-OK")]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers"),
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "tui": {"show_session": True},
                }
            )
        )
        with open_core(workspace, state_dir=state) as core:
            core.create_session("previous-session")
        with TuiPty(workspace, state, width=120) as term:
            term.until("exact-model")
            rows = _rows(state, workspace)
            (fresh,) = set(rows) - {"previous-session"}
            term.until_screen(lambda screen: any(fresh[:8] in line for line in screen.visible().splitlines()[-1:]), "fresh default session")
            term.quit()
        assert len(server.requests) == 0
        with TuiPty(workspace, state, width=120, arguments=("-c",)) as term:
            term.until_screen(lambda screen: any(fresh[:8] in line for line in screen.visible().splitlines()[-1:]), "latest explicit continuation")
            term.quit()
        with TuiPty(workspace, state, width=120, arguments=("--session", "previous")) as term:
            term.until_screen(
                lambda screen: any("previous" in line for line in screen.visible().splitlines()[-1:]), "explicit existing unique reference"
            )
            term.quit()
        assert _rows(state, workspace) == {"previous-session": 0, fresh: 0}
        with TuiPty(workspace, state, width=120, arguments=("launch prompt",)) as term:
            term.until("LAUNCH-OK")
            term.quit()
        (launched,) = set(_rows(state, workspace)) - {"previous-session", fresh}
        assert _rows(state, workspace)[launched] == 1
        assert len(server.requests) == 1

        with TuiPty(workspace, state, width=120, arguments=("--continue", "follow up")) as term:
            term.until("CONTINUE-OK")
            term.quit()
        assert _rows(state, workspace)[launched] == 2
        assert len(server.requests) == 2

        with TuiPty(workspace, state, width=120, arguments=("--", "run")) as term:
            term.until("LITERAL-OK")
            term.quit()
        assert len(server.requests) == 3

        def users(request: dict[str, object]) -> list[object]:
            messages = request["messages"]
            assert isinstance(messages, list)
            return [message["content"] for message in messages if message["role"] == "user"]

        assert [users(request) for request in server.requests] == [["launch prompt"], ["launch prompt", "follow up"], ["run"]]
        assert len(_rows(state, workspace)) == 4


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_initial_prompt_without_model_keeps_draft_and_no_turn(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config("providers")}))
    with TuiPty(workspace, state, width=120, arguments=("keep this launch draft",)) as term:
        term.until("Set up a model")
        term.send(b"\x1b")
        term.until_gone("Set up a model")
        term.until("keep this launch draft")
        term.send(b"\x03")
        term.until("Up to restore")
        term.quit()
    (session_id,) = _rows(state, workspace)
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row(session_id).turn == 0
        assert not any(event.event_type == "core.user_message" for event in store.events(session_id))


@pytest.mark.parametrize(
    "arguments",
    [
        ("--continue", "--session", "missing"),
        ("--new-session",),
        ("--token", "dummy"),
        ("--not-a-real-flag",),
        ("session", "not-a-command"),
        ("run", "--not-a-real-flag"),
        ("interactive prompt",),
    ],
)
def test_invalid_or_noninteractive_launch_never_opens_state(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), *arguments],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert not state.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
def test_remote_launch_uses_the_same_fresh_and_restore_policy(tmp_path: Path) -> None:
    from tests.fixtures.polling import wait_for
    from voidcode.transport.server import read_server_handoff
    from voidcode.tui.client import CoreRpcClient

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    reply = openai_response(message={"role": "assistant", "content": "REMOTE-LAUNCH-OK"}, finish="stop")
    with loopback_server([reply]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers"),
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "tui": {"show_session": True},
                }
            )
        )
        token = "local-test-server-token"
        process = subprocess.Popen(
            [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", "0", "--bearer-token", token],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            wait_for(lambda: read_server_handoff(state) is not None, what="isolated remote server handoff")
            handoff = read_server_handoff(state)
            assert handoff is not None and isinstance(handoff["endpoint"], str)
            url = handoff["endpoint"]

            def healthy() -> bool:
                try:
                    with CoreRpcClient(url, token=token) as probe:
                        return probe.health().status == "ok"
                except Exception:
                    return False

            wait_for(healthy, what="isolated remote server health")
            with CoreRpcClient(url, token=token) as client:
                client.create_session("remote-old")
                with TuiPty(workspace, state, width=120, server=url, token=token, arguments=("remote initial",)) as term:
                    term.until("REMOTE-LAUNCH-OK")
                    term.quit()
                (fresh,) = {row.session_id for row in client.list_sessions()} - {"remote-old"}
                assert client.get_session(fresh).turn == 1
                with TuiPty(workspace, state, width=120, server=url, token=token, arguments=("-c",)) as term:
                    term.until_screen(
                        lambda screen: any(fresh[:8] in line for line in screen.visible().splitlines()[-1:]), "remote latest restoration"
                    )
                    term.quit()
                with TuiPty(workspace, state, width=120, server=url, token=token, arguments=("--session", "remote-o")) as term:
                    term.until_screen(
                        lambda screen: any("remote-o" in line for line in screen.visible().splitlines()[-1:]), "remote explicit prefix restoration"
                    )
                    term.quit()
                assert {row.session_id: row.turn for row in client.list_sessions()} == {"remote-old": 0, fresh: 1}
            assert len(server.requests) == 1
            messages = server.requests[0]["messages"]
            assert isinstance(messages, list)
            assert [message["content"] for message in messages if message["role"] == "user"] == ["remote initial"]
        finally:
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=10)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")
@pytest.mark.parametrize(("arguments", "error"), [(("-c",), "no active session"), (("--session", "unknown"), "unknown session")])
def test_explicit_restore_refusal_never_creates_replacement_session(tmp_path: Path, arguments: tuple[str, ...], error: str) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}))
    with TuiPty(workspace, state, width=120, arguments=arguments) as term:
        term.until(error)
        assert term.process.wait(timeout=10) != 0
    assert not _rows(state, workspace)
