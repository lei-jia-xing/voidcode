"""A real multi-tool turn exposes useful inline evidence and a durable full-output target."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


def _batch(*tools: tuple[str, dict[str, str]]) -> dict[str, object]:
    calls = [
        {"id": f"call-{index}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for index, (name, arguments) in enumerate(tools)
    ]
    return openai_response(message={"role": "assistant", "content": None, "tool_calls": calls}, finish="tool_calls")


def _done(text: str) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": text}, finish="stop")


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")
def test_replay_targets_one_shell_output_across_turns(tmp_path: Path) -> None:
    ws, state = tmp_path / "workspace", tmp_path / "state"
    ws.mkdir()
    source = "FIRST-LINE-HIDDEN\n" + "middle\n" * 85 + "END-MARKER\n"
    (ws / "long.txt").write_text(source)
    (ws / "short.txt").write_text("CHECK-OK\n")
    (ws / "fail.txt").write_text("ACTUAL-FAIL\n")
    content = "change\n" * 15
    replies = [
        _batch(
            ("read", {"path": "long.txt"}),
            ("shell_exec", {"command": "cat short.txt"}),
            ("shell_exec", {"command": "cat long.txt"}),
            ("write", {"path": "created.txt", "content": content}),
        ),
        _done("BATCH-DONE"),
        _batch(("shell_exec", {"command": "cat fail.txt >&2; exit 7"})),
        _done("SECOND-DONE"),
    ]
    with loopback_server(replies) as server:
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with TuiPty(ws, state, width=112, height=40) as pty:
            pty.until("exact-model")
            pty.send(b"exercise batch\r")
            pty.until("BATCH-DONE")
            transcript = pty.screen.document
            assert "CHECK-OK" in transcript and "END-MARKER" in transcript
            assert "FIRST-LINE-HIDDEN" not in transcript
            assert "Created created.txt (+15 -0)" in transcript
            assert (ws / "created.txt").read_text() == content
            target = re.search(r"END-MARKER.*?Full output: /output (\d+)", transcript, re.S)
            assert target is not None, transcript
            pty.send(b"exercise failure\r")
            pty.until("SECOND-DONE")
            assert "ACTUAL-FAIL" in pty.screen.document
        with sqlite3.connect(state / "voidcode.db") as db:
            (session,) = db.execute("SELECT session_id FROM sessions LIMIT 1").fetchone()
        with TuiPty(ws, state, width=112, height=40, session_id=session) as pty:
            pty.until("exact-model")
            pty.send(f"/output {target[1]}\r".encode())
            pty.until("FIRST-LINE-HIDDEN")
            visible = pty.screen.visible()
            assert "URI: artifact://" not in visible and "Complete structured result JSON" not in visible
            assert not server.replies
