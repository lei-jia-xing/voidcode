"""Headless --session selects an existing conversation, never implicitly creates one."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml


def _configure(root: Path, server: OpenAILoopbackServer) -> list[str]:
    workspace = root / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": "endpoint/fixture"},
                "providers": {"endpoint": {"api_key": "loopback", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": bundled_plugin_config("providers"),
            }
        ),
        encoding="utf-8",
    )
    return [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(root / "state")]


def _cli(command: list[str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*command, *args], input="", capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("mode", ["--text", "--json", "--stream-jsonl"])
def test_displayed_session_reference_retains_conversation(tmp_path: Path, mode: str) -> None:
    replies = [openai_response(message={"role": "assistant", "content": f"reply-{i}"}, finish="stop") for i in range(4)]
    with loopback_server(replies) as server:
        command = _configure(tmp_path, server)
        first = _cli(command, "run", "--json", "FIRST-MARKER")
        assert first.returncode == 0, first.stdout + first.stderr
        sid = json.loads(first.stdout)["session_id"]
        listing = _cli(command, "session", "list", "--text")
        assert listing.returncode == 0
        prefix = listing.stdout.splitlines()[2].split()[0]
        assert sid.startswith(prefix) and sid != prefix
        followup = _cli(command, "run", mode, "--session", prefix, "FOLLOWUP-MARKER")
        assert followup.returncode == 0, followup.stdout + followup.stderr
        assert "FIRST-MARKER" in json.dumps(server.requests[1])
        if mode == "--json":
            assert json.loads(followup.stdout)["session_id"] == sid
        elif mode == "--stream-jsonl":
            receipt = json.loads(followup.stdout.splitlines()[-1])
            assert receipt["type"] == "run_result" and receipt["result"]["session_id"] == sid
        else:
            assert "reply-1" in followup.stdout
        for ref in (sid, "latest"):
            continued = _cli(command, "run", "--json", "--session", ref, "further")
            assert continued.returncode == 0 and json.loads(continued.stdout)["session_id"] == sid
        sessions = json.loads(_cli(command, "session", "list", "--json").stdout)["sessions"]
        assert len(sessions) == 1 and sessions[0]["session_id"] == sid and sessions[0]["turn"] == 4


def test_missing_and_ambiguous_references_fail_before_admission(tmp_path: Path) -> None:
    with loopback_server([openai_response(message={"role": "assistant", "content": "unexpected"}, finish="stop")]) as server:
        command = _configure(tmp_path, server)
        missing = _cli(command, "run", "--json", "--session", "missing", "never sent")
        assert missing.returncode == 1 and "unknown session" in missing.stdout.lower()
        assert not (tmp_path / "state").exists() and not server.requests
        for named in ("fixture-first", "fixture-second"):
            created = _cli(command, "session", "new", "--json", "--session", named)
            assert created.returncode == 0 and json.loads(created.stdout)["session_id"] == named
        state = tmp_path / "state" / "voidcode.db"
        previous = state.read_bytes()
        for ref in ("fixture-", "missing"):
            refused = _cli(command, "run", "--stream-jsonl", "--session", ref, "never sent")
            assert refused.returncode == 1
            [terminal] = [json.loads(line) for line in refused.stdout.splitlines()]
            assert terminal["type"] == "run_result" and terminal["result"]["status"] == "failed"
            assert ("ambiguous" if ref == "fixture-" else "unknown session") in terminal["result"]["error"].lower()
            assert state.read_bytes() == previous and not server.requests


def test_explicit_named_create_conflict_preserves_conversation(tmp_path: Path) -> None:
    with loopback_server([openai_response(message={"role": "assistant", "content": "saved reply"}, finish="stop")]) as server:
        command = _configure(tmp_path, server)
        named = "valid_user%id"
        created = _cli(command, "session", "new", "--json", "--session", named)
        assert created.returncode == 0
        result = _cli(command, "run", "--json", "--session", "valid_user%", "saved prompt")
        assert result.returncode == 0 and json.loads(result.stdout)["session_id"] == named
        before = _cli(command, "session", "show", named, "--events", "--json")
        duplicate = _cli(command, "session", "new", "--session", named, "--json")
        assert duplicate.returncode == 1 and "already exists" in duplicate.stdout
        after = _cli(command, "session", "show", named, "--events", "--json")
        assert json.loads(before.stdout) == json.loads(after.stdout) and len(server.requests) == 1
