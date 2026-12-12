"""SDK tool policy: allow/deny/ask rulings above the core approval machinery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.seam_plugin import PLUGIN_ID, WRITE_TOOL, write_seam_plugin
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.sdk._client_run_models import ResumeSpec


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


def _configure(tmp_path: Path, server: OpenAILoopbackServer) -> Path:
    source = write_seam_plugin(tmp_path / "source", policy=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "ask", "read_only": False},
                "providers": {"endpoint": {"api_key": "secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": {PLUGIN_ID: {"path": str(source)}},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _open(tmp_path: Path):
    return open_core(tmp_path / "workspace", state_dir=tmp_path / "state")


def _write_call(identity: str, path: str, policy: str) -> dict[str, object]:
    return _call(identity, WRITE_TOOL, action="write", path=path, text="data", policy=policy)


def test_policy_allow_bypasses_core_ask(tmp_path: Path) -> None:
    with loopback_server([_turn(_write_call("call_1", "allowed.txt", "allow")), _turn(output="done")]) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write a file")
            assert res.status == "completed", res.error
            assert (workspace / "allowed.txt").exists()


def test_policy_deny_reports_reason_to_model(tmp_path: Path) -> None:
    with loopback_server([_turn(_write_call("call_1", "denied.txt", "deny")), _turn(output="understood")]) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write a file")
            assert res.status == "completed", res.error
            assert not (workspace / "denied.txt").exists()
            tool_res = next(e for e in core.store.events(res.session_id) if e.event_type == EventType.TOOL_COMPLETED)
            assert "tool policy seam-fixture denied the call: seam policy refused this call" in str(tool_res.payload)


def test_policy_ask_parks_and_resume_allow_executes(tmp_path: Path) -> None:
    with loopback_server([_turn(_write_call("call_1", "asked.txt", "ask")), _turn(output="done")]) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write a file")
            assert res.status == "waiting"
            assert res.pending_approval is not None
            assert res.pending_approval["policy_owner"] == PLUGIN_ID
            assert res.pending_approval["policy_question"] == "seam policy approval required"
            assert res.pending_approval["policy_preview"] == "seam preview"
            request_id = res.pending_approval["request_id"]

            res2 = core.resume(res.session_id, ResumeSpec(approval_request_id=request_id, decision="allow"))
            assert res2.status == "completed", res2.error
            assert (workspace / "asked.txt").exists()


def test_policy_ask_resume_reask_can_still_deny(tmp_path: Path) -> None:
    with loopback_server([_turn(_write_call("call_1", "refused.txt", "ask_resume_deny")), _turn(output="understood")]) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write a file")
            assert res.status == "waiting"
            assert res.pending_approval is not None
            request_id = res.pending_approval["request_id"]

            res2 = core.resume(res.session_id, ResumeSpec(approval_request_id=request_id, decision="allow"))
            assert res2.status == "completed", res2.error
            assert not (workspace / "refused.txt").exists()
            tool_res = next(e for e in core.store.events(res.session_id) if e.event_type == EventType.TOOL_COMPLETED)
            assert "seam policy still refuses after approval" in str(tool_res.payload)


def _policy_only_plugin(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "__init__.py").write_text(
        "from voidcode.sdk.hooks import ToolPolicyAllow\n"
        "from voidcode.sdk.plugin import Plugin\n"
        "def _rule(intent, context, services):\n"
        "    return ToolPolicyAllow()\n"
        "def create_plugin(config):\n"
        "    return Plugin(tool_policy=_rule)\n",
        encoding="utf-8",
    )
    return root


def test_session_grant_does_not_satisfy_policy_ask(tmp_path: Path) -> None:
    with loopback_server(
        [
            _turn(_write_call("call_1", "first.txt", "ask")),
            _turn(_write_call("call_2", "second.txt", "ask")),
            _turn(output="done"),
        ]
    ) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write two files")
            assert res.status == "waiting" and res.pending_approval is not None
            # Allow with a session grant: the core grant is recorded, but it must
            # not satisfy the policy's next Ask.
            res2 = core.resume(
                res.session_id,
                ResumeSpec(approval_request_id=res.pending_approval["request_id"], decision="allow", grant_session_policy=True),
            )
            assert (workspace / "first.txt").exists()
            assert res2.status == "waiting", res2.error
            assert res2.pending_approval is not None
            assert res2.pending_approval["policy_owner"] == PLUGIN_ID
            assert not (workspace / "second.txt").exists()

            res3 = core.resume(res.session_id, ResumeSpec(approval_request_id=res2.pending_approval["request_id"], decision="allow"))
            assert res3.status == "completed", res3.error
            assert (workspace / "second.txt").exists()


def test_policy_may_allow_on_grant_satisfied_intent(tmp_path: Path) -> None:
    with loopback_server(
        [
            _turn(_write_call("call_1", "first.txt", "ask_unless_grant")),
            _turn(_write_call("call_2", "second.txt", "ask_unless_grant")),
            _turn(output="done"),
        ]
    ) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            res = core.run("Write two files")
            assert res.status == "waiting" and res.pending_approval is not None
            res2 = core.resume(
                res.session_id,
                ResumeSpec(approval_request_id=res.pending_approval["request_id"], decision="allow", grant_session_policy=True),
            )
            # The grant is offered to the next ruling as intent input; the policy
            # allows on its basis, so no second park happens.
            assert res2.status == "completed", res2.error
            assert (workspace / "first.txt").exists()
            assert (workspace / "second.txt").exists()


def test_duplicate_tool_policy_is_refused_at_admission(tmp_path: Path) -> None:
    sources = (
        PluginSource(root=_policy_only_plugin(tmp_path / "first"), plugin_id="policy-one", config={}),
        PluginSource(root=_policy_only_plugin(tmp_path / "second"), plugin_id="policy-two", config={}),
    )
    with pytest.raises(ValueError, match="duplicate tool policy"):
        PluginRuntime(sources, workspace=tmp_path, revision_id="rev-1")


def test_policy_never_rules_on_native_tools() -> None:
    """Native tools (reload) keep the core approval + pin path even under a match-all policy."""
    from types import SimpleNamespace

    from voidcode.core.engine.governance import ToolGovernance
    from voidcode.sdk.hooks import ToolPolicyAllow
    from voidcode.sdk.tools import ToolCall, ToolDefinition, ToolEffect

    calls: list[str] = []

    class _Runtime:
        def tool_policy_owner_for(self, tool_name: str, effects: object) -> str:
            return "policy-plugin"

        def tool_policy(self, owner: str, intent: object, **kwargs: object) -> ToolPolicyAllow:
            calls.append(intent.tool_name)  # type: ignore[attr-defined]
            return ToolPolicyAllow()

    host = SimpleNamespace(
        default_abort=None,
        active_abort=lambda session_id: None,
        store=SimpleNamespace(approval_policies=lambda session_id: ()),
    )
    governance = ToolGovernance(host)  # type: ignore[arg-type]
    snapshot = SimpleNamespace(plugin_runtime=_Runtime(), native_tools=frozenset({"reload"}))
    execution = SimpleNamespace(session=SimpleNamespace(session_id="s1"), cursor=SimpleNamespace(logical_turn=""), run_id="r1")

    def rule(tool_name: str, owner: str) -> object:
        definition = ToolDefinition(
            name=tool_name,
            description="t",
            input_schema={"type": "object"},
            effects=frozenset({ToolEffect.EXECUTE}),
        )
        return governance.tool_policy_decision(
            execution,  # type: ignore[arg-type]
            snapshot,  # type: ignore[arg-type]
            ToolCall(tool_name=tool_name, tool_call_id="c1", arguments={}),
            definition,
            SimpleNamespace(owner=owner, definition=definition, digest="d1", target_id="t1"),  # type: ignore[arg-type]
            restrictive=False,
            phase="initial",
        )

    assert rule("reload", "core") is None
    assert calls == []
    ruled = rule("other_tool", "someone")
    assert ruled is not None and ruled[0] == "policy-plugin"
    assert calls == ["other_tool"]
