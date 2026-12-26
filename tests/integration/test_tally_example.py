"""Runnable-example consumer behavior: the tally package over a live core.

Covers the tally example's real tool/command/state behavior over a live core
with the loopback provider.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server as _provider
from tests.fixtures.narrowing import as_mapping
from tests.fixtures.polling import wait_for
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.client import Client
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk import ClientError
from voidcode.sdk.views import StatusViewData, ViewsSnapshot
from voidcode.transport.server import read_server_handoff

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "tally-counter"


def _copy_example(root: Path) -> Path:
    target = root / "tally-counter"
    shutil.copytree(_EXAMPLE, target, ignore=shutil.ignore_patterns("__pycache__"))
    return target


def _configure(workspace: Path, server: OpenAILoopbackServer, plugin: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    # Isolated author path: disable every bundled plugin the example does not
    # need (existing `enabled: false` contract, no default changes), so the
    # consumer test never depends on unrelated bundled identities. The
    # normal-setup smoke (full default bundle + example) runs separately once
    # the tree's bundled generation is stable.
    disabled = {
        name: {"enabled": False}
        for name in (
            "ast_grep",
            "btw",
            "compaction",
            "subagents",
            "exec",
            "files",
            "goal",
            "hooks",
            "lsp",
            "mcp",
            "plan",
            "review",
            "skills",
            "todo",
            "user_shell",
            "web",
        )
    }
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "ask"},
        "providers": {"endpoint": {"api_key": "loopback-test-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
        "plugins": {**disabled, "tally-counter": {"path": str(plugin)}},
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def test_example_command_and_tool_share_durable_session_state(tmp_path: Path) -> None:
    plugin = _copy_example(tmp_path)
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    replies = [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "reasoning_content": "loopback reasoning",
                "tool_calls": [_call("tally-1", "tally_add", delta=5)],
            },
            finish="tool_calls",
        ),
        openai_response(
            message={"role": "assistant", "content": "tally updated", "reasoning_content": "loopback reasoning"},
            finish="stop",
        ),
    ]
    with _provider(replies) as server:
        _configure(workspace, server, plugin)
        with closing(open_core(workspace, state_dir=state)) as core:
            core.create_session("tally-session")
            revision = core.command_catalog().revision_id

            # JSON Schema `integer` also accepts integral floats on the wire;
            # the committed state must still be a true integer the next
            # invocation can read back.
            first = core.invoke_command("tally-session", "tally", {"delta": 3.0}, expected_revision=revision)
            assert first.status == "ok", first.as_payload()
            assert first.data == {"total": 3, "updates": 1}
            assert type(first.data["total"]) is int

            run = core.run("add five to the tally", session_id="tally-session")
            assert run.status == "completed", run.as_payload()
            assert len(server.requests) == 2, server.requests

            snapshot = core.plugin_views("tally-session")
            (view,) = tuple(v for v in snapshot.views if v.owner == "tally-counter")
            assert view.name == "tally" and view.title == "Tally"
            assert isinstance(view.parsed_data, StatusViewData)
            assert view.parsed_data.value == "8 (2 update(s))"
            assert view.parsed_data.style is not None and view.parsed_data.style.foreground == "#12ab34"
            assert snapshot.revision_id == revision
            assert ViewsSnapshot.from_payload(snapshot.as_payload()) == snapshot

            with SqliteStore(state / "voidcode.db") as store:
                stored, _version = store.plugin_state("tally-counter", "session", "tally-session")
                assert stored == {"schema_version": 1, "total": 8, "updates": 2}, stored
                assert type(stored["total"]) is int
                completions = [event for event in store.events("tally-session") if event.event_type == "core.tool_completed"]
                assert completions
                result = as_mapping(completions[0].payload["result"], what="result")
                assert result["status"] == "ok"


@pytest.mark.skipif(shutil.which("bash") is None, reason="requires Bash for the documented quickstart")
def test_documented_tally_quickstart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _copy_example(tmp_path)
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    readme = (_EXAMPLE / "README.md").read_text(encoding="utf-8")
    config = readme.split("```toml\n", 1)[1].split("```", 1)[0]
    config = config.replace('"/abs/path/to/tally-counter"', json.dumps(str(plugin)))
    (workspace / "voidcode.toml").write_text(config, encoding="utf-8")

    script = readme.split("```bash\n", 1)[1].split("```", 1)[0]
    # Execute the literal doc sequence with this test's Python installation.
    bootstrap = 'voidcode() { "$PYTHON" -m voidcode "$@"; }\npython() { "$PYTHON" "$@"; }\n'
    result = subprocess.run(
        ["bash", "-e", "-c", bootstrap + script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "WS": str(workspace), "STATE": str(state), "PYTHON": sys.executable},
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    _session, first, second, views = [json.loads(line) for line in result.stdout.splitlines()]
    assert first["status"] == second["status"] == "ok"
    assert first["data"] == {"total": 3, "updates": 1}
    assert second["data"] == {"total": 5, "updates": 2}
    tally = next(view for view in views["views"] if view["owner"] == "tally-counter")
    assert tally["name"] == "tally" and tally["title"] == "Tally"
    assert tally["view_type"] == "status"
    assert tally["data"]["value"] == "5 (2 update(s))"
    assert tally["data"]["style"]["foreground"] == "#12ab34"
    decoded = ViewsSnapshot.from_payload(views)
    assert decoded.as_payload() == views
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("demo").turn == 0
        stored, _version = store.plugin_state("tally-counter", "session", "demo")
        assert stored == {"schema_version": 1, "total": 5, "updates": 2}


def test_documented_tally_async_sdk_local_and_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _copy_example(tmp_path)
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("WS", str(workspace))
    monkeypatch.setenv("STATE", str(state))
    readme = (_EXAMPLE / "README.md").read_text(encoding="utf-8")
    config = readme.split("```toml\n", 1)[1].split("```", 1)[0].replace('"/abs/path/to/tally-counter"', json.dumps(str(plugin)))
    (workspace / "voidcode.toml").write_text(config, encoding="utf-8")
    local, remote = [part.split("```", 1)[0] for part in readme.split("```python\n")[1:]]
    before_main, _ = local.split("async def main()", 1)
    remote_script = before_main + remote + '\nif __name__ == "__main__":\n    asyncio.run(main())\n'

    def run(source: str) -> str:
        proc = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return proc.stdout.strip()

    assert run(local) == "3 (1 update(s))"
    token = "local-tally-fixture"
    process = subprocess.Popen(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", "0", "--bearer-token", token],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for(lambda: read_server_handoff(state) is not None, what="tally SDK server handoff")
        handoff = read_server_handoff(state)
        assert handoff is not None and isinstance(endpoint := handoff["endpoint"], str)

        async def healthy() -> bool:
            try:
                async with Client.remote(endpoint, token=token) as client:
                    return (await client.health()).status == "ok"
            except ClientError:
                return False

        wait_for(lambda: asyncio.run(healthy()), what="tally SDK server health")
        monkeypatch.setenv("VOIDCODE_SDK_SERVER", endpoint)
        monkeypatch.setenv("VOIDCODE_SDK_TOKEN", token)
        assert run(remote_script) == "5 (2 update(s))"
    finally:
        process.terminate()
        process.wait(timeout=10)
