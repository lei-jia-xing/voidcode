from __future__ import annotations

import io
import json
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server as _server
from tests.fixtures.narrowing import as_dict, as_mapping, as_sequence, at_path
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS
from voidcode.cli import main as cli_main
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore
from voidcode.core.workspace_lock import workspace_lease


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "authentic loopback reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _configure(workspace: Path, server: OpenAILoopbackServer, **policy: object) -> dict[str, object]:
    # This file asserts an authentic reasoning replay on the wire, and a provider only replays
    # its persisted reasoning when its own thinking rule requires it for tool calls — so the
    # configured provider is `deepseek`, which does (an `endpoint`-style provider would not).
    config = {
        "schema_version": 1,
        "model": {"model": "deepseek/exact-model"},
        "policy": policy,
        "providers": {"deepseek": {"api_key": "loopback-secret-not-for-storage", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
        "plugins": {name: {"enabled": name in {"providers", "files"}} for name in BUNDLED_PLUGIN_IDS},
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    return config


def _command(workspace: Path, state: Path, *arguments: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "voidcode",
        "--workspace",
        str(workspace),
        "--state-dir",
        str(state),
        *arguments,
    ]


def _cli(workspace: Path, state: Path, *arguments: str, code: int = 0) -> dict:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = cli_main(["--workspace", str(workspace), "--state-dir", str(state), *arguments])
    out = stdout.getvalue()
    err = stderr.getvalue()
    assert status == code, out + err
    return json.loads(out)


def _messages(request: Mapping[str, object]) -> list[Mapping[str, object]]:
    return [as_mapping(message, what="message") for message in as_sequence(request["messages"], what="messages")]


def _message_text(message: Mapping[str, object], field: str) -> str:
    value = message[field]
    assert isinstance(value, str), f"expected text for {field}, got {type(value).__name__}"
    return value


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_native_batch_prefix_survives_approval_restart(tmp_path: Path, decision: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    (workspace / "input.txt").write_text("original observation\n", encoding="utf-8")
    replies = [
        _turn(_call("read-id", "read", path="input.txt"), _call("write-id", "write", path="derived.txt", content="derived output\n")),
        _turn(_call("read-id", "read", path="input.txt")),  # Native IDs are batch-scoped, not session-global.
        _turn(output="finished after recovery"),
    ]
    with _server(replies) as server:
        config = _configure(workspace, server, approval_mode="ask")
        first = _cli(workspace, state, "run", "read and write", code=2)
        assert first["status"] == "waiting"
        assert not (workspace / "derived.txt").exists()
        pending = first["pending_approval"]
        rejected = _cli(workspace, state, "resume", first["session_id"], "--approval-request-id", "wrong-id", "--decision", "allow", code=1)
        assert "identity" in rejected["error"]
        # A workspace configuration edit is not a capability change: the persisted revision
        # stays active until an explicit reload, so the parked approval stays resumable and
        # the activation barrier keeps a config-driven swap from happening underneath it.
        config["policy"] = {"approval_mode": "yolo", "read_only": True}
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        unchanged = _cli(workspace, state, "session", "show", first["session_id"])
        assert unchanged["revision_id"] == first["revision_id"]
        blocked = _cli(
            workspace,
            state,
            "rpc",
            "invoke",
            first["session_id"],
            "reload",
            "--arguments",
            "{}",
            "--expected-revision",
            first["revision_id"],
            code=1,
        )
        assert "requires an idle session" in blocked["error"]
        config["policy"] = {"approval_mode": "ask"}
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        (workspace / "input.txt").write_text("new observation\n", encoding="utf-8")
        resumed = _cli(workspace, state, "resume", first["session_id"], "--approval-request-id", pending["request_id"], "--decision", decision)
        assert resumed["status"] == "completed"
        assert resumed["output"] == "finished after recovery"
        assert resumed["revision_id"] == first["revision_id"]
        assert resumed["run_id"] != first["run_id"]
        if decision == "allow":
            assert (workspace / "derived.txt").read_text(encoding="utf-8") == "derived output\n"
        else:
            assert not (workspace / "derived.txt").exists()
        messages = _messages(server.requests[1])
        assistant = next(message for message in messages if message["role"] == "assistant")
        assert assistant["reasoning_content"] == "authentic loopback reasoning"
        reports = [message for message in messages if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in reports] == ["read-id", "write-id"]
        assert "original observation" in _message_text(reports[0], "content")
        assert "new observation" not in _message_text(reports[0], "content")
        if decision == "deny":
            assert "denied" in _message_text(reports[1], "content")
        assert all(request["model"] == "exact-model" and "tool_choice" not in request for request in server.requests)
    with SqliteStore(state / "voidcode.db") as store:
        events = store.events(first["session_id"])
        intents = [event for event in events if event.event_type == "core.tool_intent"]
        assert [at_path(event.payload, "call", "tool_name") for event in intents] == (
            ["read", "write", "read"] if decision == "allow" else ["read", "read"]
        )
        assert "loopback-secret-not-for-storage" not in json.dumps(dict(store.revision(first["revision_id"])), default=dict)
        checkpoint = store.checkpoint(first["session_id"])
        assert checkpoint is not None
        assert checkpoint.kind == "terminal"


def test_read_only_overrides_yolo_without_dispatch(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    with _server([_turn(_call("write", "write", path="forbidden.txt", content="no")), _turn(output="denial observed")]) as server:
        _configure(workspace, server, approval_mode="yolo", read_only=True)
        result = _cli(workspace, state, "run", "attempt a write")
        assert result["status"] == "completed"
        assert not (workspace / "forbidden.txt").exists()
        assert "read-only" in _message_text(_messages(server.requests[1])[-1], "content")
    with SqliteStore(state / "voidcode.db") as store:
        assert not any(event.event_type == "core.tool_intent" for event in store.events(result["session_id"]))


def test_unknown_tool_argument_typo_is_rejected_without_side_effect(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    with _server(
        [
            _turn(_call("typo", "write", path="typo.txt", content="must not land", offest=1)),
            _turn(output="typo observed"),
        ]
    ) as server:
        _configure(workspace, server, approval_mode="yolo")
        result = _cli(workspace, state, "run", "attempt a typo write")
        assert result["status"] == "completed"
        assert not (workspace / "typo.txt").exists()
        assert "admitted JSON schema" in _message_text(_messages(server.requests[1])[-1], "content")
    with SqliteStore(state / "voidcode.db") as store:
        assert not any(event.event_type == "core.tool_intent" for event in store.events(result["session_id"]))


def _counter_plugin(source: Path, *, safe: bool = False) -> None:
    source.mkdir()
    effects = "READ" if safe else "WRITE"
    code = f"""from pathlib import Path
import os
import time
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.tools import tool, ToolEffect, ToolFailure, ToolSuccess, TextOutput

@tool(
        name="counter",
        description="gated read" if {safe!r} else "write once then wait for cancellation",
        args=JsonArguments({{"type": "object", "properties": {{"path": {{"type": "string"}}}}, "required": ["path"], "additionalProperties": False}}),
        effects=frozenset({{ToolEffect.{effects}}}),
        replay_policy="safe" if {safe!r} else "never",
    )
def counter(args, *, context, services):
    target = context.workspace / args["path"]
    if {safe!r}:
        with (context.workspace / "read.invocations").open("a") as stream:
            stream.write(context.invocation_id + "\\n")
        (context.workspace / "read.entered").touch()
        while not (context.workspace / "release").exists():
            if context.abort_signal.cancelled:
                return ToolFailure("counter", "read cancelled")
            time.sleep(0.01)
        return ToolSuccess("counter", TextOutput(target.read_text()))
    with target.open("a", encoding="utf-8") as stream:
        stream.write("effect\\n")
        stream.flush()
        os.fsync(stream.fileno())
    (context.workspace / "tool.started").touch()
    while not context.abort_signal.cancelled:
        time.sleep(0.01)
    return ToolFailure("counter", "cooperatively stopped after the effect")

def create_plugin(config):
    return Plugin(tools=(counter,))
"""
    (source / "__init__.py").write_text(code, encoding="utf-8")


#: Cold start is not just the core: the subprocess admits the whole bundled plugin set and
#: loads the plugin runtime before its first tool call can write a marker, and these tests run
#: under parallel xdist workers. The old 15 s cutoff failed here while the durable database
#: proved the process was still making progress, so the wait is generous and the failure
#: message now carries how long it actually waited.
_STARTUP_DEADLINE_SECONDS = 60


def _await_marker(path: Path, process: subprocess.Popen[str]) -> None:
    started = time.monotonic()
    deadline = started + _STARTUP_DEADLINE_SECONDS
    while not path.is_file():
        if process.poll() is not None or time.monotonic() >= deadline:
            elapsed = time.monotonic() - started
            if process.poll() is None:
                process.kill()
            stdout, stderr = process.communicate(timeout=15)
            pytest.fail(f"invocation never reached its side effect within {elapsed:.1f}s: {stdout} {stderr}")
        time.sleep(0.02)


def _await_lease_release(workspace: Path) -> None:
    deadline = time.monotonic() + _STARTUP_DEADLINE_SECONDS
    while True:
        try:
            with workspace_lease(workspace):
                return
        except RuntimeError:
            if time.monotonic() >= deadline:
                pytest.fail("orphan core process retained the workspace lease")
            time.sleep(0.02)


@pytest.mark.parametrize("stop", ["kill", "signal"])
def test_interrupted_mutation_is_not_replayed(tmp_path: Path, stop: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _counter_plugin(source)
    state = tmp_path / "state"
    (workspace / "input.txt").write_text("completed prefix\n", encoding="utf-8")
    with _server(
        [
            _turn(
                _call("prefix", "read", path="input.txt"), _call("effect", "counter", path="counter.txt"), _call("tail", "counter", path="tail.txt")
            ),
            _turn(output="interruption observed, no replay"),
        ]
    ) as server:
        config = _configure(workspace, server, approval_mode="yolo")
        as_dict(config["plugins"], what="plugins")["counter"] = {"path": str(source)}
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        process = subprocess.Popen(
            _command(workspace, state, "run", "exercise real effects"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_marker(workspace / "tool.started", process)
            if stop == "kill":
                process.kill()
            else:
                process.send_signal(signal.SIGINT)
            # A signaled run must settle; the shared startup bound covers a loaded machine's slow shutdown.
            stdout, stderr = process.communicate(timeout=_STARTUP_DEADLINE_SECONDS)
            assert process.returncode == (-signal.SIGKILL if stop == "kill" else 130), stdout + stderr
            if stop == "signal":
                assert json.loads(stdout)["status"] == "interrupted"
            _await_lease_release(workspace)
            with SqliteStore(state / "voidcode.db") as store:
                [row] = store.session_rows(str(workspace), limit=2)
                sid = row.session_id
            if stop == "signal":
                with SqliteStore(state / "voidcode.db") as store:
                    events = store.events(sid)
                    interrupted = [event for event in events if event.event_type == "core.tool_interrupted"]
                    assert [at_path(event.payload, "call", "tool_call_id") for event in interrupted] == ["effect", "tail"]
                    first_error = at_path(interrupted[0].payload, "result", "error")
                    assert isinstance(first_error, str) and "external effects are unknown" in first_error
                    second_error = at_path(interrupted[1].payload, "result", "error")
                    assert isinstance(second_error, str) and "not executed" in second_error
                    assert all(not at_path(event.payload, "fact_metadata", "changes") for event in interrupted)
                    checkpoint = store.checkpoint(sid)
                    assert checkpoint is not None
                    assert checkpoint.payload["batch_sequence"] is None
            (workspace / "input.txt").write_text("changed after crash\n", encoding="utf-8")
            if stop == "signal":
                # A deliberate user stop is terminal for that run: the session admits a NEW
                # user action directly and never replays the abandoned batch.
                recovered = _cli(workspace, state, "run", "continue after user stop", "--session", sid)
            else:
                recovered = _cli(workspace, state, "resume", sid)
            assert recovered["status"] == "completed"
            assert (workspace / "counter.txt").read_text(encoding="utf-8") == "effect\n"
            assert not (workspace / "tail.txt").exists()
            reports = [message for message in _messages(server.requests[1]) if message["role"] == "tool"]
            assert [report["tool_call_id"] for report in reports] == ["prefix", "effect", "tail"]
            assert "completed prefix" in _message_text(reports[0], "content")
            assert "not executed" in _message_text(reports[2], "content")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=_STARTUP_DEADLINE_SECONDS)


def test_safe_read_recovery_reuses_the_durable_invocation_identity(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _counter_plugin(source, safe=True)
    state = tmp_path / "state"
    (workspace / "input.txt").write_text("before crash\n", encoding="utf-8")
    with _server([_turn(_call("read", "counter", path="input.txt")), _turn(output="safe recovery complete")]) as server:
        config = _configure(workspace, server, approval_mode="ask")
        as_dict(config["plugins"], what="plugins")["counter"] = {"path": str(source)}
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        process = subprocess.Popen(
            _command(workspace, state, "run", "read input"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_marker(workspace / "read.entered", process)
            process.kill()
            process.communicate(timeout=_STARTUP_DEADLINE_SECONDS)
            _await_lease_release(workspace)
            with SqliteStore(state / "voidcode.db") as store:
                [row] = store.session_rows(str(workspace), limit=2)
                sid = row.session_id
            (workspace / "input.txt").write_text("fresh recovery observation\n", encoding="utf-8")
            (workspace / "release").touch()
            recovered = _cli(workspace, state, "resume", sid)
            assert recovered["status"] == "completed"
            identities = (workspace / "read.invocations").read_text().splitlines()
            assert len(identities) == 2 and identities[0] == identities[1]
            assert json.loads(_message_text(_messages(server.requests[1])[-1], "content"))["text"] == "fresh recovery observation\n"
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=_STARTUP_DEADLINE_SECONDS)
