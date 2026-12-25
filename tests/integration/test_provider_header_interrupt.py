"""Actual CLI and terminal cancellation before any HTTP response headers."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX signal and PTY support")


@pytest.fixture
def stalled_provider(tmp_path: Path) -> Iterator[tuple[Path, Path, OpenAILoopbackServer, threading.Event, threading.Event]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    entered = threading.Event()
    release = threading.Event()
    late = openai_response(
        message={
            "role": "assistant",
            "content": "LATE-OUTPUT-MUST-NOT-APPEAR",
            "tool_calls": [
                {"id": "late", "type": "function", "function": {"name": "write", "arguments": json.dumps({"path": "late.txt", "content": "late"})}}
            ],
        },
        finish="tool_calls",
    )
    good = openai_response(message={"role": "assistant", "content": "SECOND-REQUEST-OK"}, finish="stop")
    with loopback_server([]) as server:

        def reply(_request: dict[str, object], index: int) -> dict[str, object]:
            if index == 1:
                entered.set()
                assert release.wait(timeout=30)
                return late
            return good

        server.before_reply = reply
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {
                        "endpoint": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "test-fake", "timeout_seconds": 15}
                    },
                }
            ),
            encoding="utf-8",
        )
        try:
            yield workspace, state, server, entered, release
        finally:
            release.set()


def _assert_continuation(server: OpenAILoopbackServer, workspace: Path) -> None:
    assert len(server.requests) == 2
    messages = server.requests[1]["messages"]
    assert isinstance(messages, list)
    assert [message["content"] for message in messages if message["role"] == "user"] == ["FIRST-UNFINISHED", "SECOND-CONTINUE"]
    assert not (workspace / "late.txt").exists()


@pytest.mark.parametrize("mode", ["--json", "--text"])
def test_cli_sigint_before_headers_settles_and_continues_without_reply(
    stalled_provider: tuple[Path, Path, OpenAILoopbackServer, threading.Event, threading.Event], mode: str
) -> None:
    workspace, state, server, entered, release = stalled_provider
    cmd = [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state)]
    seeded = subprocess.run(
        [*cmd, "--json", "session", "new", "--session", "interrupt-case"],
        input="",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert seeded.returncode == 0, (seeded.stdout, seeded.stderr)
    assert not server.requests
    proc = subprocess.Popen(
        [*cmd, mode, "run", "FIRST-UNFINISHED", "--session", "interrupt-case"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert entered.wait(timeout=20), "provider did not receive first request"
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=6)
        assert proc.returncode == 130, (stdout, stderr)
        assert "LATE-OUTPUT-MUST-NOT-APPEAR" not in stdout + stderr
        if mode == "--json":
            assert json.loads(stdout)["status"] == "interrupted"
        else:
            assert "interrupted" in stderr.lower()
        assert not release.is_set(), "test must not release headers to get interruption"
        result = subprocess.run(
            [*cmd, "--json", "run", "--continue", "SECOND-CONTINUE"],
            input="",
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        receipt = json.loads(result.stdout)
        assert receipt["status"] == "completed" and receipt["session_id"] == "interrupt-case"
        assert receipt["output"] == "SECOND-REQUEST-OK"
        _assert_continuation(server, workspace)
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_tui_escape_before_headers_can_start_next_turn_in_same_terminal(
    stalled_provider: tuple[Path, Path, OpenAILoopbackServer, threading.Event, threading.Event],
) -> None:
    workspace, state, server, entered, release = stalled_provider
    with TuiPty(workspace, state, width=120, height=30) as terminal:
        try:
            terminal.until("exact-model")
            terminal.send(b"FIRST-UNFINISHED\r")
            assert entered.wait(timeout=20), "provider did not receive first request"
            terminal.until("Esc to interrupt")
            terminal.send(b"\x1b")
            terminal.until("Operation aborted", timeout=6)
            assert not release.is_set()
            terminal.send(b"SECOND-CONTINUE\r")
            terminal.until("SECOND-REQUEST-OK", timeout=15)
            terminal.until_gone("Esc to interrupt")
            _assert_continuation(server, workspace)
            release.set()
            visible = terminal.settle(0.5)
            assert "LATE-OUTPUT-MUST-NOT-APPEAR" not in visible and b"LATE-OUTPUT-MUST-NOT-APPEAR" not in terminal.output
            _assert_continuation(server, workspace)
            terminal.quit()
        finally:
            release.set()


def test_late_response_fixture_would_execute_without_interruption(
    stalled_provider: tuple[Path, Path, OpenAILoopbackServer, threading.Event, threading.Event],
) -> None:
    workspace, state, server, _entered, release = stalled_provider
    release.set()
    result = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--json", "run", "CONTROL"],
        input="",
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["status"] == "completed"
    assert (workspace / "late.txt").read_text(encoding="utf-8") == "late"
    assert len(server.requests) == 2
