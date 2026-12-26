"""Structured output from a headless CLI delegates to the durable SDK contract."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml

_SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}


def _configure(root: Path, server: OpenAILoopbackServer) -> list[str]:
    workspace = root / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": "endpoint/fixture"},
                "providers": {"endpoint": {"api_key": "loopback", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": bundled_plugin_config("files", "providers"),
                "policy": {"approval_mode": "ask"},
            }
        ),
        encoding="utf-8",
    )
    return [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(root / "state")]


def _cli(root: Path, command: list[str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*command, *args], cwd=root, input="", capture_output=True, text=True, timeout=30)


def _receipt(result: subprocess.CompletedProcess[str], mode: str) -> dict[str, object]:
    if mode == "--json":
        return json.loads(result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [event["type"] for event in events].count("run_result") == 1
    assert events[-1]["type"] == "run_result"
    return events[-1]["result"]


@pytest.mark.parametrize("mode", ["--text", "--json", "--stream-jsonl"])
@pytest.mark.parametrize("valid", [True, False])
def test_headless_structured_receipt(tmp_path: Path, mode: str, valid: bool) -> None:
    raw = '{"count":7}' if valid else '{"count":"not an integer"}'
    (tmp_path / "schema.json").write_text(json.dumps(_SCHEMA), encoding="utf-8")
    with loopback_server([openai_response(message={"role": "assistant", "content": raw}, finish="stop")]) as server:
        command = _configure(tmp_path, server)
        # Relative schema path belongs to invocation cwd, not -C workspace.
        result = _cli(tmp_path, command, "run", mode, "--output-schema", "schema.json", "fixture")
        assert result.returncode == (0 if valid else 1), result.stdout + result.stderr
        assert len(server.requests) == 1
        assert "When giving your final answer" in json.dumps(server.requests[0])
        if mode == "--text":
            assert result.stdout == raw + "\n"
            if not valid:
                assert "structured terminal output rejected" in result.stderr
        else:
            receipt = _receipt(result, mode)
            assert receipt["status"] == ("completed" if valid else "failed")
            assert receipt["output"] == raw
            if valid:
                assert receipt["output_data"] == {"count": 7}
                assert receipt.get("output_parse_error") is None
            else:
                assert receipt.get("output_data") is None
                error = receipt["output_parse_error"]
                assert isinstance(error, dict) and error["kind"] == "schema_violation" and error["path"] == "$.count"


@pytest.mark.parametrize(
    ("bad_file", "diagnostic"),
    [
        (None, "schema.json"),
        (b"{}", None),
        (b'{"type":"object","type":"array"}', "duplicate"),
        (b'{"$ref":"#/$defs/missing"}', "unresolved"),
        (b"\xff", "UTF-8"),
        (b" " * (64 * 1024 + 1), "limit"),
    ],
)
def test_invalid_schema_precedes_state_admission(tmp_path: Path, bad_file: bytes | None, diagnostic: str | None) -> None:
    # An empty schema is valid; the others fail before state or provider activity.
    if bad_file is not None:
        (tmp_path / "schema.json").write_bytes(bad_file)
    replies = [openai_response(message={"role": "assistant", "content": "{}"}, finish="stop")] if diagnostic is None else []
    with loopback_server(replies) as server:
        command = _configure(tmp_path, server)
        result = _cli(tmp_path, command, "run", "--stream-jsonl", "--output-schema", "schema.json", "fixture")
        receipt = _receipt(result, "--stream-jsonl")
        if diagnostic is None:
            assert result.returncode == 0 and receipt["output_data"] == {}
            assert len(server.requests) == 1
        else:
            assert result.returncode == 1 and receipt["status"] == "failed"
            assert diagnostic.lower() in str(receipt["error"]).lower()
            assert not (tmp_path / "state").exists() and not server.requests


def test_cli_structured_schema_survives_resume_without_schema_file(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(_SCHEMA), encoding="utf-8")
    write = {
        "id": "fixture-call",
        "type": "function",
        "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "committed"})},
    }
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [write]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": '{"count":"wrong"}'}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "ordinary reply"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        command = _configure(tmp_path, server)
        parked = _cli(tmp_path, command, "run", "--json", "--output-schema", str(schema_path), "write and report")
        draft = _receipt(parked, "--json")
        assert parked.returncode == 2 and draft["status"] == "waiting"
        approval = draft["pending_approval"]
        assert isinstance(approval, dict) and isinstance(approval["request_id"], str)
        sid = draft["session_id"]
        assert isinstance(sid, str)
        schema_path.unlink()
        resumed = _cli(tmp_path, command, "resume", "--stream-jsonl", sid, "--approval-request-id", approval["request_id"], "--decision", "allow")
        failed = _receipt(resumed, "--stream-jsonl")
        assert resumed.returncode == 1 and failed["status"] == "failed" and failed["output"] == '{"count":"wrong"}'
        assert failed.get("output_parse_error") is not None
        assert (tmp_path / "workspace" / "proof.txt").read_text() == "committed"
        ordinary = _cli(tmp_path, command, "run", "--json", "--session", sid, "ordinary")
        complete = _receipt(ordinary, "--json")
        assert ordinary.returncode == 0 and complete["output"] == "ordinary reply"
        assert complete.get("output_data") is None and complete.get("output_parse_error") is None
        assert ["When giving your final answer" in json.dumps(request) for request in server.requests] == [True, True, False]
