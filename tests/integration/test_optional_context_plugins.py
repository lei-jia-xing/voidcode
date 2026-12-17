"""Model-facing discovery, read-only overlays and approvals for optional plugins."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.sdk._client_run_models import ResumeSpec


def _call(name: str, **arguments: object) -> dict[str, object]:
    return {"id": f"ctx-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": None if calls else "done", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def test_forge_in_plan_and_governed_browser_outside_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    secret = "forge-secret-in-environment-only"
    monkeypatch.setenv("PROJECT_FORGE_KEY", secret)
    http_request = httpx.HTTPTransport.handle_request
    seen: list[str] = []

    def api(transport, request: httpx.Request) -> httpx.Response:
        if request.url.host != "forge.example":
            return http_request(transport, request)
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {secret}"
        seen.append(request.url.path)
        issue = {"number": 12, "title": "Handle bad input", "body": f"Relevant context {secret}", "state": "open", "comments": 0}
        return httpx.Response(200, json=[issue] if request.url.path.endswith("/issues") else issue)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", api)
    replies = [
        _turn(_call("glob", path="issue://", pattern="*"), _call("read", path="issue://12"), _call("grep", path="issue://12", pattern="Relevant")),
        _turn(),
        _turn(_call("read", path="tool://browser")),
        _turn(_call("browser", action="navigate", url="https://example.org")),
        _turn(),
    ]
    with loopback_server(replies) as server:
        config = {
            "schema_version": 1,
            "model": {"model": "openai/gpt-4o"},
            "policy": {"approval_mode": "ask"},
            "providers": {"openai": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "test-key"}},
            "plugins": {
                **bundled_plugin_config("files", "plan", "providers"),
                "browser": {"enabled": True},
                "repo_map": {"enabled": True},
                "forge": {
                    "enabled": True,
                    "config": {"repo": "acme/project", "api_base_url": "https://forge.example", "token_env": "PROJECT_FORGE_KEY"},
                },
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with open_core(workspace, state_dir=state) as core:
            session = core.create_session().session_id
            assert core.invoke_command(session, "plan", {}, expected_revision=core.command_catalog().revision_id).status == "ok"
            assert core.session_read_only(session)
            result = core.run("Investigate", session_id=session)
            assert result.status == "completed", result
            assert "browser" not in {tool["function"]["name"] for tool in server.requests[0]["tools"]}
            assert seen.count("/repos/acme/project/issues/12") == 2 and "/repos/acme/project/issues" in seen
            reports = [message["content"] for message in server.requests[1]["messages"] if message.get("role") == "tool"]
            assert "issue://12" in reports[0] and all("Relevant context" in r for r in reports[1:])
            assert "[redacted]" in reports[1]
            waiting = core.run("Open the website")
            assert waiting.status == "waiting" and waiting.pending_approval is not None, waiting
            assert not core.plugin_runtime.processes.list_background(owner="browser", session_id=waiting.session_id)
            decision = ResumeSpec(approval_request_id=waiting.pending_approval["request_id"], decision="deny")
            assert core.resume(waiting.session_id, decision).status == "completed"
            assert not core.plugin_runtime.processes.list_background(owner="browser", session_id=waiting.session_id)
            assert secret not in str(server.requests)
        assert not any(secret.encode() in p.read_bytes() for p in state.rglob("*") if p.is_file())
