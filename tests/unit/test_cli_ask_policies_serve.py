"""CLI dispatch coverage: answer-ask / cancel-ask / approval-policies / serve via main()."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import loopback_server
from tests.provider_loopback import openai_response
from tests.rpc_client import request as rpc_request
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.tools import ToolSuccess

PLUGIN_ID = "cli-ask-fixture"

_PLUGIN_CODE = """
from __future__ import annotations

from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess
from voidcode.sdk.views import FormField


class AskProbe:
    @property
    def definition(self):
        return ToolDefinition(name="ask_probe", description="ask fixture", effects=frozenset({ToolEffect.SESSION}))

    def invoke(self, call, *, context, services):
        draft = AskRequestDraft(
            title=str(call.arguments.get("title", "Pick")),
            questions=(FormField(name="q1", label="First", field_type="text", required=True),),
        )
        services.suspend_for_ask(draft)
        raise AssertionError("suspend_for_ask returned")


class WriteProbe:
    @property
    def definition(self):
        return ToolDefinition(name="write_probe", description="approval probe", effects=frozenset({ToolEffect.WRITE}))

    def invoke(self, call, *, context, services):
        return ToolSuccess("write_probe", TextOutput("wrote"))


def create_plugin(config=None):
    return Plugin(tools=(AskProbe(), WriteProbe()))
"""


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


def _configure(tmp_path: Path, server: object, *, approval: str = "yolo") -> Path:
    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(_PLUGIN_CODE, encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": approval, "read_only": False},
                "providers": {
                    "endpoint": {"api_key": "cli-fixture-secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}  # ty: ignore[attr-defined]
                },
                "plugins": {"files": {"enabled": False}, PLUGIN_ID: {"path": str(source)}},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _park_ask(tmp_path: Path, server: object) -> tuple[Path, Path, str, str]:
    """Drive one run into a parked ask, close the core, return (workspace, state, request_id, revision)."""
    state = tmp_path / "state"
    with open_core(tmp_path / "workspace", state_dir=state) as core:
        core.create_session("s")
        parked = core.run("ask me", session_id="s")
        assert parked.status == "waiting", parked
        assert parked.pending_ask is not None
        request_id = str(parked.pending_ask["request"]["request_id"])
        return tmp_path / "workspace", state, request_id, core.revision_id


def test_cli_answer_ask_continues_the_run(tmp_path: Path) -> None:
    replies = [_turn(_call("c1", "ask_probe", title="Pick")), _turn(output="done")]
    with loopback_server(replies) as server:
        _configure(tmp_path, server)
        workspace, state, request_id, revision = _park_ask(tmp_path, server)
        status, stdout, stderr = run_cli(
            workspace,
            state,
            "rpc",
            "answer-ask",
            "s",
            request_id,
            "--values",
            json.dumps({"q1": "hello"}),
            "--expected-revision",
            revision,
        )
        assert status == 0, stderr
        result = json.loads(stdout)
        assert result["status"] == "completed", result
        with open_core(workspace, state_dir=state) as core:
            completions = [e for e in core.store.events("s") if e.event_type == "core.tool_completed"]
            outcome = decode_tool_result(completions[0].payload["result"])
            assert isinstance(outcome, ToolSuccess)


def test_cli_cancel_ask_continues_the_run(tmp_path: Path) -> None:
    replies = [_turn(_call("c1", "ask_probe", title="Pick")), _turn(output="done")]
    with loopback_server(replies) as server:
        _configure(tmp_path, server)
        workspace, state, request_id, revision = _park_ask(tmp_path, server)
        status, stdout, stderr = run_cli(workspace, state, "rpc", "cancel-ask", "s", request_id, "--expected-revision", revision)
        assert status == 0, stderr
        assert json.loads(stdout)["status"] == "completed"
        with open_core(workspace, state_dir=state) as core:
            assert core.session("s").status.value == "completed"


def test_cli_approval_policies_list_and_revoke(tmp_path: Path) -> None:
    replies = [_turn(_call("c1", "write_probe")), _turn(output="done")]
    with loopback_server(replies) as server:
        _configure(tmp_path, server, approval="ask")
        state = tmp_path / "state"
        with open_core(tmp_path / "workspace", state_dir=state) as core:
            core.create_session("s")
            parked = core.run("write it", session_id="s")
            assert parked.status == "waiting", parked
            assert parked.pending_approval is not None
            resumed = core.resume(
                "s",
                ResumeSpec(
                    approval_request_id=str(parked.pending_approval["request_id"]),
                    decision="allow",
                    grant_session_policy=True,
                ),
            )
            assert resumed.status == "completed", resumed

        workspace = tmp_path / "workspace"
        status, stdout, stderr = run_cli(workspace, state, "rpc", "approval-policies", "s")
        assert status == 0, stderr
        policies = json.loads(stdout)
        assert len(policies) == 1 and policies[0]["tool_name"] == "write_probe", policies
        rule_id = policies[0]["rule_id"]

        status, stdout, stderr = run_cli(workspace, state, "rpc", "approval-policies", "s", "--revoke", rule_id)
        assert status == 0, stderr
        assert json.loads(stdout) == {"revoked": True}

        status, stdout, stderr = run_cli(workspace, state, "rpc", "approval-policies", "s")
        assert status == 0, stderr
        assert json.loads(stdout) == []


def test_cli_serve_dispatches_and_answers_rpc(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": {}}), encoding="utf-8")
    state = tmp_path / "state"
    process = subprocess.Popen(
        [sys.executable, "-m", "voidcode", "--workspace", str(workspace), "--state-dir", str(state), "serve", "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        endpoint = ""
        announced: list[str] = []
        deadline = time.monotonic() + 30.0
        assert process.stdout is not None
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            announced.append(line)
            if line.startswith("core endpoint: "):
                endpoint = line.split(": ", 1)[1].strip()
            elif line.startswith("core ready: "):
                break
        assert endpoint, "serve did not announce readiness"
        # The bearer token travels only via the 0600 handoff file, never stdout.
        handoff_path = state / "server.json"
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        token = handoff["token"]
        assert handoff["endpoint"] == endpoint
        assert token not in "".join(announced)
        assert handoff_path.stat().st_mode & 0o777 == 0o600
        # "core ready" prints at bind time; uvicorn accepts only after app startup.
        status = 0
        body = b""
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            assert process.poll() is None, "serve exited before answering RPC"
            try:
                status, body = rpc_request(endpoint, "session.list", {}, token=token)
                break
            except OSError:
                time.sleep(0.2)
        assert status == 200, body
    finally:
        process.terminate()
        process.wait(timeout=10)
