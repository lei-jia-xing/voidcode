"""Run the rendered recovery command from outside the project, not a reconstructed CLI."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


@pytest.mark.parametrize("mode", ["--text", "--json", "--stream-jsonl"])
@pytest.mark.parametrize("scenario", ["approval", "max_steps", "root_actions"])
def test_headless_recovery_hints_preserve_workspace_and_state(tmp_path: Path, mode: str, scenario: str) -> None:
    workspace = tmp_path / ("project path's" if sys.platform != "win32" else "project path")
    state = tmp_path / "custom state"
    workspace.mkdir()
    (workspace / "readme.txt").write_text("fixture")
    tool_name = "write" if scenario == "approval" else "read"
    arguments = {"path": "approved.txt", "content": "fixture"} if scenario == "approval" else {"path": "readme.txt"}
    call = {"id": "fixture-call", "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "RECOVERED"}, finish="stop"),
    ]
    option = {"approval": [], "max_steps": ["--max-steps", "1"], "root_actions": ["--root-action-budget", "1"]}[scenario]
    cli = [sys.executable, "-m", "voidcode"]
    with loopback_server(replies) as server:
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
        parked = subprocess.run(
            [*cli, "-C", workspace.name, "--state-dir", state.name, "run", mode, *option, "fixture"],
            cwd=tmp_path,
            input="",
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert parked.returncode == (2 if scenario == "approval" else 1), parked.stdout + parked.stderr
        assert len(server.requests) == 1
        if mode != "--text":
            if mode == "--json":
                receipt = json.loads(parked.stdout)
            else:
                events = [json.loads(line) for line in parked.stdout.splitlines()]
                assert [event["type"] for event in events].count("run_result") == 1
                receipt = events[-1]["result"]
            assert receipt["status"] == ("waiting" if scenario == "approval" else "interrupted")
        prefix = "Approval needed for write: " if scenario == "approval" else "Continue with: "
        line = next(line for line in parked.stderr.splitlines() if prefix in line)
        copied = shlex.split(line.split(prefix, 1)[1])
        assert copied[:6] == ["voidcode", "--workspace", str(workspace), "--state-dir", str(state), "resume"]
        if scenario == "approval":
            assert not (workspace / "approved.txt").exists()
            assert copied[-2:] == ["--decision", "allow"]
        else:
            assert copied[-2:] == (["--max-steps", "<N>"] if scenario == "max_steps" else ["--extend-root-actions", "<N>"])
            copied[-1] = "2"
        if (bash := shutil.which("bash")) and sys.platform != "win32":
            # Execute the actual copied hint in a shell, substituting only the
            # budget placeholder. A fixture function points at this interpreter.
            raw_hint = line.split(prefix, 1)[1].replace("<N>", "2")
            wrapper = f'voidcode() {{ {shlex.join(cli)} --json "$@"; }}; {raw_hint}'
            resumed = subprocess.run(
                [bash, "--noprofile", "--norc", "-c", wrapper], cwd=tmp_path, input="", capture_output=True, text=True, timeout=20
            )
        else:
            resumed = subprocess.run([*cli, "--json", *copied[1:]], cwd=tmp_path, input="", capture_output=True, text=True, timeout=20)
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        assert json.loads(resumed.stdout)["output"] == "RECOVERED"
        assert len(server.requests) == 2
        if scenario == "approval":
            assert (workspace / "approved.txt").read_text() == "fixture"
