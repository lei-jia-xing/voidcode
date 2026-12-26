"""Headless resume preserves the committed event stream from the recovery cursor."""

from __future__ import annotations

import json
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


@pytest.mark.parametrize("scenario", ["approval", "max_steps", "root_actions", "interrupt"])
def test_resume_stream_jsonl_continues_only_new_events(tmp_path: Path, scenario: str) -> None:
    if scenario == "interrupt" and sys.platform == "win32":
        pytest.skip("POSIX SIGINT signal delivery")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    (workspace / "readme.txt").write_text("fixture")
    is_approval = scenario in ("approval", "interrupt")
    is_interrupt = scenario == "interrupt"
    arguments = {"path": "approved.txt", "content": "fixture"} if is_approval else {"path": "readme.txt"}
    tool = "write" if is_approval else "read"
    call = {"id": "fixture-call", "type": "function", "function": {"name": tool, "arguments": json.dumps(arguments)}}
    reply = openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls")
    arrived, release = threading.Event(), threading.Event()

    with loopback_server([reply]) as server:

        def answer(_request: dict[str, object], number: int) -> dict[str, object] | None:
            if number == 1:
                return None
            arrived.set()
            if not release.wait(timeout=30):
                raise AssertionError("test did not release model reply")
            return openai_response(message={"role": "assistant", "content": "RESUMED"}, finish="stop")

        server.before_reply = answer
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "ask", "read_only": False},
                    "providers": {"endpoint": {"api_key": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("files", "providers"),
                }
            )
        )
        cli = [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state)]
        cap = ["--max-steps", "1"] if scenario == "max_steps" else ["--root-action-budget", "1"] if scenario == "root_actions" else []
        parked = subprocess.run([*cli, "run", "--stream-jsonl", *cap, "fixture"], input="", capture_output=True, text=True, timeout=30)
        assert parked.returncode == (2 if is_approval else 1), parked.stdout + parked.stderr
        initial = [json.loads(line) for line in parked.stdout.splitlines()]
        assert initial[-1]["type"] == "run_result" and len(server.requests) == 1
        initial_result = initial[-1]["result"]
        cursor = max(event["sequence"] for event in initial[:-1])
        sid = initial_result["session_id"]
        if is_approval:
            req = initial_result["pending_approval"]["request_id"]
            continuation = ["--approval-request-id", req, "--decision", "allow"]
            assert not (workspace / "approved.txt").exists()
        else:
            continuation = ["--max-steps", "2"] if scenario == "max_steps" else ["--extend-root-actions", "2"]

        process = subprocess.Popen(
            [*cli, "resume", "--stream-jsonl", sid, *continuation],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout = process.stdout
        assert stdout is not None
        received: queue.Queue[str] = queue.Queue()

        def receive() -> None:
            for line in stdout:
                received.put(line)

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        try:
            # At least one committed event must be visible before the model's
            # second response is released.
            assert arrived.wait(timeout=25), "resume never dispatched provider"
            first = json.loads(received.get(timeout=10))
            assert first["type"] != "run_result" and first["sequence"] > cursor
            assert process.poll() is None
            if is_interrupt:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=10)
                release.set()
            else:
                release.set()
                process.wait(timeout=20)
            reader.join(timeout=5)
            assert not reader.is_alive()
            assert process.stderr is not None
            stderr = process.stderr.read()
            rest: list[dict[str, object]] = []
            while not received.empty():
                rest.append(json.loads(received.get_nowait()))
            records = [first, *rest]
            assert process.returncode == (130 if is_interrupt else 0), stderr
            assert records[-1]["type"] == "run_result"
            assert sum(record["type"] == "run_result" for record in records) == 1
            result = records[-1]["result"]
            assert result["session_id"] == sid
            resumed = next(event for event in records[:-1] if event["type"] == "core.run_resumed")
            assert result["run_id"] == resumed["run_id"] != initial_result["run_id"]
            assert result["status"] == ("interrupted" if is_interrupt else "completed")
            assert result["output"] == (None if is_interrupt else "RESUMED")
            if is_interrupt:
                assert result["stop_cause"] == "user_stop"
            event_sequences = [event["sequence"] for event in records[:-1]]
            assert event_sequences == sorted(set(event_sequences))
            assert event_sequences[0] > cursor
            assert all(event["session_id"] == sid for event in records[:-1])
            assert len(server.requests) == 2
            if is_approval:
                assert (workspace / "approved.txt").read_text() == "fixture"
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            reader.join(timeout=3)


def test_resume_stream_jsonl_setup_failure_has_one_terminal_record(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(tmp_path), "--state-dir", str(tmp_path / "state"), "resume", "--stream-jsonl", "nonexistent"],
        input="",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 1
    [terminal] = [json.loads(line) for line in result.stdout.splitlines()]
    assert terminal["type"] == "run_result"
    assert terminal["result"]["status"] == "failed"
    assert terminal["result"]["error"]


def test_resume_stream_jsonl_and_text_are_mutually_exclusive(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(tmp_path), "resume", "--text", "--stream-jsonl", "nonexistent"],
        input="",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "--stream-jsonl and --text cannot be used together" in result.stderr
