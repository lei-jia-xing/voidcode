"""Real ask-mode local URI access is bound to the actual owned scratch directory."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml


@pytest.mark.parametrize("case", ["linked-root", "linked-session", "normal"])
def test_local_uri_cannot_access_another_session_through_directory_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for variable, suffix in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
        monkeypatch.setenv(variable, str(home / suffix))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    replies = [
        openai_response(message={"role": "assistant", "content": "INITIAL"}, finish="stop"),
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "probe-read", "type": "function", "function": {"name": "read", "arguments": json.dumps({"path": "local://keep.txt"})}},
                    {
                        "id": "probe-write",
                        "type": "function",
                        "function": {"name": "write", "arguments": json.dumps({"path": "local://keep.txt", "content": "MODIFIED-SYNTHETIC"})},
                    },
                ],
            },
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "DONE"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("files", "providers"),
                    "model": {"model": "endpoint/fixture"},
                    "policy": {"approval_mode": "ask"},
                    "providers": {"endpoint": {"api_key": "synthetic", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        cmd = [sys.executable, "-m", "voidcode", "--workspace", str(workspace), "--state-dir", str(state), "--json", "run"]

        for session in ("live", "other"):
            created = subprocess.run(
                [*cmd[:-1], "session", "new", "--session", session], input="", capture_output=True, text=True, timeout=30, check=True
            )
            assert json.loads(created.stdout)["session_id"] == session
        assert not server.requests

        def run(session: str, prompt: str) -> dict[str, object]:
            result = subprocess.run([*cmd, "--session", session, prompt], input="", capture_output=True, text=True, timeout=30, check=True)
            return json.loads(result.stdout)

        assert run("live", "initialize")["status"] == "completed"
        local = state / "local"
        if case == "linked-root":
            target = tmp_path / "outside-state"
            (target / "other").mkdir(parents=True)
            protected = target / "other" / "keep.txt"
            link, destination = local, target
        elif case == "linked-session":
            (local / "live").mkdir(parents=True, exist_ok=True)
            protected = local / "live" / "keep.txt"
            link, destination = local / "other", local / "live"
        else:
            (local / "other").mkdir(parents=True, exist_ok=True)
            (local / "live").mkdir(parents=True, exist_ok=True)
            protected = local / "live" / "keep.txt"
            local_target = local / "other" / "keep.txt"
            local_target.write_text("CURRENT-SCRATCH")
        protected.write_text("RETAINED-SENTINEL")
        if case != "normal":
            if link.exists():
                assert not list(link.iterdir())
                link.rmdir()
            try:
                link.symlink_to(destination, target_is_directory=True)
            except OSError as exc:
                pytest.skip(f"directory symlinks unavailable: {exc}")
        result = run("other", "write my local scratch")
        assert result["status"] == "completed" and result["pending_approval"] is None
        assert protected.read_text() == "RETAINED-SENTINEL"
        assert len(server.requests) == 3
        messages = server.requests[-1]["messages"]
        tools = {m.get("tool_call_id"): m["content"] for m in messages if m["role"] == "tool"}
        assert {"probe-read", "probe-write"} <= tools.keys()
        assert "RETAINED-SENTINEL" not in str(messages)
        if case == "normal":
            assert local_target.read_text() == "MODIFIED-SYNTHETIC"
            assert all("must be a regular directory" not in str(reply) for reply in tools.values())
        else:
            for reply in tools.values():
                assert "must be a regular directory" in str(reply)
