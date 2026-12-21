"""Structured delivery over a real core fact: task tool decodes it cleanly."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.core_factory import loopback_server as _server
from tests.fixtures.fake_services import FakeServices
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.plugins.subagents.state import (
    ChildRecord,
    DelegationState,
)
from voidcode.plugins.subagents.task_tool import TaskTool
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ToolCall

_SCHEMA = {
    "type": "object",
    "required": ["files", "ok"],
    "properties": {"files": {"type": "array", "items": {"type": "string"}}, "ok": {"type": "boolean"}},
    "additionalProperties": False,
}

_DELIVERY = '{"files": ["a"], "ok": true}'


def _open(tmp_path: Path, server: OpenAILoopbackServer) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo", "read_only": False},
                "providers": {
                    "endpoint": {
                        "api_key": "loopback-secret-not-for-storage",
                        "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                    }
                },
                "plugins": bundled_plugin_config("providers"),
            }
        ),
        encoding="utf-8",
    )
    core = open_core(workspace, state_dir=tmp_path / "state")
    core.create_session("root")
    return core


def test_task_reads_one_real_fact_identically(tmp_path: Path) -> None:
    reply = openai_response(message={"role": "assistant", "content": _DELIVERY}, finish="stop")
    with _server([reply]) as server:
        core = _open(tmp_path, server)
        try:
            child_id = core.spawn_child("root", "shaped work", owner="probe", result_schema=dict(_SCHEMA))
            outcome = core.join_child("root", child_id, timeout_seconds=30)
            assert outcome.status == "completed"
            assert outcome.output == _DELIVERY
        finally:
            core.close()

    expected = {"files": ["a"], "ok": True}

    task_services = FakeServices(session_id="session-1")
    task_services.seed_state(
        DelegationState(children={child_id: ChildRecord(label="", result_schema=dict(_SCHEMA))}, groups={}).to_payload(),
        version=1,
    )
    task_services.roster[child_id] = outcome
    task_context = ToolContext(
        workspace=tmp_path,
        session_id="session-1",
        run_id="run-1",
        invocation_id="inv-1",
        revision_id="rev-1",
        actor="model",
        logical_turn="turn-1",
    )
    task_result = TaskTool().invoke(
        ToolCall(tool_name="task", arguments={"operation": "output", "task_id": child_id}, tool_call_id="call-1"),
        context=task_context,
        services=task_services,
    )
    assert task_result.body is not None
    task_payload = task_result.body.as_payload()
    assert task_payload["data"] == expected
    assert "parse_error" not in task_payload
