"""The documented client SDK example runs with the same public local/RPC API."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_session_client
from voidcode.config import dumps_toml
from voidcode.sdk import CoreClientError, ResumeSpec
from voidcode.transport.server import read_server_handoff

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "sdk-client" / "run.py"


def _example(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(_EXAMPLE), *args], input="", capture_output=True, encoding="utf-8", timeout=30)


def test_documented_sdk_client_example_local_and_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    token = "loopback-only-token"
    monkeypatch.setenv("VOIDCODE_SDK_TOKEN", token)
    request = {
        "id": "write-probe",
        "type": "function",
        "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "must not be written"})},
    }
    replies = [
        openai_response(message={"role": "assistant", "content": "SDK-FIRST"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "SDK-FOLLOW"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [request]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "SDK-DENIED"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test-model"},
                    "policy": {"approval_mode": "ask"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("providers", "files"),
                }
            ),
            encoding="utf-8",
        )
        local = _example("--workspace", str(workspace), "--state-dir", str(state), "first prompt")
        assert local.returncode == 0, (local.stdout, local.stderr)
        first = json.loads(local.stdout)
        assert first["status"] == "completed" and first["output"] == "SDK-FIRST"
        session_id = first["session_id"]
        assert len(server.requests) == 1

        process = subprocess.Popen(
            [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", "0", "--bearer-token", token],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_for(lambda: read_server_handoff(state) is not None, what="isolated SDK server handoff")
            handoff = read_server_handoff(state)
            assert handoff is not None and isinstance(handoff["endpoint"], str)
            url = handoff["endpoint"]

            def healthy() -> bool:
                try:
                    with open_session_client(server_url=url, token=token) as client:
                        return client.health().status == "ok"
                except CoreClientError:
                    return False

            wait_for(healthy, what="isolated SDK server health")
            remote = _example("--server", url, "--session", session_id, "continue remotely")
            assert remote.returncode == 0, (remote.stdout, remote.stderr)
            second = json.loads(remote.stdout)
            assert second["session_id"] == session_id and second["status"] == "completed" and second["output"] == "SDK-FOLLOW"
            assert len(server.requests) == 2
            assert [message["content"] for message in server.requests[1]["messages"] if message["role"] == "user"] == [
                "first prompt",
                "continue remotely",
            ]
            waiting = _example("--server", url, "--session", session_id, "request write")
            assert waiting.returncode == 2, (waiting.stdout, waiting.stderr)
            parked = json.loads(waiting.stdout)
            assert parked["status"] == "waiting" and parked["pending_approval"] is not None
            assert len(server.requests) == 3 and not (workspace / "proof.txt").exists()

            with open_session_client(server_url=url, token=token) as client:
                denied = client.resume(session_id, ResumeSpec(approval_request_id=parked["pending_approval"]["request_id"], decision="deny"))
                assert denied.status == "completed" and denied.output == "SDK-DENIED"
                assert len(server.requests) == 4 and not (workspace / "proof.txt").exists()
                cursor = 0
                entries = []
                pages = 0
                while True:
                    page = client.transcript(session_id, after_sequence=cursor, limit=2)
                    pages += 1
                    entries.extend(page.entries)
                    if not page.has_more:
                        break
                    assert page.next_sequence > cursor
                    cursor = page.next_sequence
                assert pages > 1 and len(entries) > 2
        finally:
            process.terminate()
            process.wait(timeout=15)
