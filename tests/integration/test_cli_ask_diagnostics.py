"""A real headless developer can answer the actual parked model question."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


@pytest.mark.parametrize("mode", ["--text", "--json", "--stream-jsonl"])
def test_headless_ask_exposes_questions_and_explicit_rpc_answers(tmp_path: Path, mode: str) -> None:
    args = {
        "title": "Choose migration\x1b[2J",
        "questions": [
            {"kind": "field", "name": "count", "label": "How many tests?", "field_type": "integer"},
            {
                "kind": "field",
                "name": "mode",
                "label": "Strategy?",
                "options": [{"id": "safe", "label": "Preserve schema", "recommended": True}, {"id": "fast", "label": "Rebuild"}],
            },
            {
                "kind": "multi",
                "name": "checks",
                "label": "Which checks?",
                "min_selections": 1,
                "max_selections": 2,
                "options": [{"id": "test", "label": "Tests"}, {"id": "lint", "label": "Lint"}],
            },
            {"kind": "field", "name": "note", "label": "Optional note\x07", "required": False},
        ],
        "timeout_ms": 120000,
    }
    call = {"id": "headless-ask", "type": "function", "function": {"name": "ask", "arguments": json.dumps(args)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "ANSWER-ACCEPTED"}, finish="stop"),
    ]
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    state = tmp_path / "state with spaces"
    cli = [sys.executable, "-m", "voidcode"]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("ask", "providers"),
                }
            ),
            encoding="utf-8",
        )
        parked = subprocess.run(
            [*cli, "-C", workspace.name, "--state-dir", state.name, "run", mode, "Clarify tests"],
            cwd=tmp_path,
            input="",
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert parked.returncode == 2 and len(server.requests) == 1
        assert "\x1b" not in parked.stderr and "\x07" not in parked.stderr
        line = next(line for line in parked.stderr.splitlines() if line.startswith("Ask parked: "))
        copied = shlex.split(line.removeprefix("Ask parked: "))
        assert copied[:7] == ["voidcode", "--workspace", str(workspace), "--state-dir", str(state), "rpc", "answer-ask"]
        session, request, values_flag, placeholder, revision_flag, revision = copied[7:]
        assert (values_flag, placeholder, revision_flag) == ("--values", "{...}", "--expected-revision")
        if mode == "--text":
            assert parked.stdout == ""
            assert f"? input requested: Choose migration\\x1b[2J ({request})" in parked.stderr
            assert "Question: Choose migration\\x1b[2J" in parked.stderr
            assert "Time limit: 120000 ms from request" in parked.stderr
            assert '"count" (integer; required): How many tests?' in parked.stderr
            assert '"mode" (choice id; required): Strategy?' in parked.stderr
            assert '"safe": Preserve schema (recommended)' in parked.stderr and '"fast": Rebuild' in parked.stderr
            assert '"checks" (list of choice ids; required, min 1, max 2): Which checks?' in parked.stderr
            assert '"test": Tests' in parked.stderr and '"lint": Lint' in parked.stderr
            assert '"note" (text; optional): Optional note\\x07' in parked.stderr
        else:
            if mode == "--json":
                payload = json.loads(parked.stdout)
            else:
                events = [json.loads(line) for line in parked.stdout.splitlines()]
                assert [event["type"] for event in events].count("run_result") == 1
                payload = events[-1]["result"]
            assert payload["status"] == "waiting"
            nested = payload["pending_ask"]["request"]
            assert nested["request_id"] == request and nested["title"] == args["title"]
            assert len(nested["questions"]) == 4 and nested["questions"][2]["options"][1]["id"] == "lint"
        answer = json.dumps({"count": 42, "mode": "safe", "checks": ["test", "lint"]})
        copied[copied.index("{...}")] = answer
        result = subprocess.run([*cli, "--json", *copied[1:]], cwd=tmp_path, input="", capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["status"] == "completed"
        assert len(server.requests) == 2
        messages = [as_mapping(message) for message in as_sequence(server.requests[-1]["messages"])]
        answer = next(message for message in messages if message.get("tool_call_id") == "headless-ask")
        text = json.loads(str(answer["content"]))["text"]
        assert "How many tests?: 42" in text and "Strategy?: safe" in text
        assert 'Which checks?: ["test", "lint"]' in text
