"""Real-Core integration tests for MCP server elicitation mapped to Core ``ask``."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.narrowing import as_mapping, as_sequence, at_path
from tests.fixtures.polling import wait_for
from tests.provider_loopback import openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.sdk.json_values import json_wire_object


def _tool_turn(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}],
        },
        finish="tool_calls",
    )


def _final_turn(text: str) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": text}, finish="stop")


def _write_elicit_server(path: Path) -> None:
    path.write_text(
        """from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field
from mcp.server.mcpserver import Context, MCPServer

server = MCPServer("elicit-test")


class ConfirmArgs(BaseModel):
    env: Literal["staging", "prod"] = Field(description="Deployment target")
    replicas: int = Field(description="Replica count")
    approve: bool = Field(description="Proceed with deploy")


@server.tool()
async def deploy(service: str, ctx: Context) -> str:
    result = await ctx.elicit(f"Approve deploy of {service}", ConfirmArgs)
    if result.action == "accept" and result.data is not None:
        return f"deployed:{service}:{result.data.env}:{result.data.replicas}:{result.data.approve}"
    return f"aborted:{service}:{result.action}"


server.run()
""",
        encoding="utf-8",
    )


def _configure_workspace(
    workspace: Path,
    *,
    server_script: Path,
    llm_port: int,
    ask_enabled: bool = True,
    request_timeout_seconds: float | None = None,
) -> None:
    mcp_cfg: dict[str, object] = {
        "servers": {
            "demo": {"transport": "stdio", "command": [sys.executable, str(server_script)]},
        },
    }
    if request_timeout_seconds is not None:
        mcp_cfg["request_timeout_seconds"] = request_timeout_seconds
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "test-key", "base_url": f"http://127.0.0.1:{llm_port}/v1"}},
        "plugins": {
            **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
            "providers": {"enabled": True},
            "ask": {"enabled": ask_enabled},
            "mcp": {
                "enabled": True,
                "config": mcp_cfg,
            },
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")


def _completed_tool_texts(core, session_id: str) -> list[str]:
    texts: list[str] = []
    for ev in core.store.events(session_id):
        if ev.event_type == EventType.TOOL_COMPLETED and not ev.payload.get("deferred"):
            texts.append(json.dumps(json_wire_object(ev.payload)))
    return texts


def test_mcp_elicitation_accept_and_cancel_round_trips_through_core_ask(tmp_path: Path) -> None:
    server_script = tmp_path / "elicit_server.py"
    _write_elicit_server(server_script)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"

    with loopback_server(
        [
            # Session 1 (accept)
            _tool_turn("c-disc-1", "mcp_discover", {}),
            _tool_turn("c-dep-1", "mcp__demo__deploy", {"service": "api"}),
            _final_turn("deploy finished"),
            # Session 2 (cancel)
            _tool_turn("c-disc-2", "mcp_discover", {}),
            _tool_turn("c-dep-2", "mcp__demo__deploy", {"service": "web"}),
            _final_turn("deploy cancelled"),
        ]
    ) as llm:
        _configure_workspace(workspace, server_script=server_script, llm_port=llm.server_port, ask_enabled=True)
        with open_core(workspace, state_dir=state_dir) as core:
            # 1. Accept elicitation through Core ask
            core.create_session("s-accept")
            parked = core.run("deploy api", session_id="s-accept")
            assert parked.status == "waiting"

            def _ask_request_id(sid: str) -> str | None:
                reqs = [ev for ev in core.store.events(sid) if ev.event_type == EventType.ASK_REQUESTED]
                if not reqs:
                    return None
                request = as_mapping(reqs[-1].payload["request"], what="request")
                return str(request["request_id"])

            wait_for(lambda: _ask_request_id("s-accept") is not None, what="ASK_REQUESTED from MCP deploy")
            req_id = _ask_request_id("s-accept")
            assert req_id is not None
            ask_req = as_mapping(
                [ev for ev in core.store.events("s-accept") if ev.event_type == EventType.ASK_REQUESTED][-1].payload["request"],
                what="request",
            )
            assert ask_req["title"] == "Approve deploy of api"
            assert {as_mapping(q, what="question")["name"] for q in as_sequence(ask_req["questions"], what="questions")} == {
                "env",
                "replicas",
                "approve",
            }

            settled = core.answer_ask(
                "s-accept",
                req_id,
                {"env": "prod", "replicas": 4, "approve": True},
                expected_revision=core.revision_id,
            )
            assert settled.status in ("waiting", "completed"), settled
            wait_for(lambda: core.session("s-accept").status == "completed", what="s-accept completion after MCP ask")
            events_accept = core.store.events("s-accept")
            assert any(ev.event_type == EventType.COMPOSITION_SETTLED for ev in events_accept)
            assert any("deployed:api:prod:4:True" in item for item in _completed_tool_texts(core, "s-accept"))
            assert any(ev.event_type == EventType.MODEL_TURN and at_path(ev.payload, "result", "output") == "deploy finished" for ev in events_accept)
            assert any(ev.event_type == EventType.RUN_COMPLETED for ev in events_accept)

            # 2. Cancel elicitation through Core cancel_ask -> MCP server receives action="cancel"
            core.create_session("s-cancel")
            parked2 = core.run("deploy web", session_id="s-cancel")
            assert parked2.status == "waiting"
            wait_for(lambda: _ask_request_id("s-cancel") is not None, what="ASK_REQUESTED for cancel test")
            req_id2 = _ask_request_id("s-cancel")
            assert req_id2 is not None
            settled2 = core.cancel_ask("s-cancel", req_id2, expected_revision=core.revision_id)
            assert settled2.status in ("waiting", "completed"), settled2
            wait_for(lambda: core.session("s-cancel").status == "completed", what="s-cancel completion after MCP cancel")
            events_cancel = core.store.events("s-cancel")
            assert any(ev.event_type == EventType.COMPOSITION_SETTLED for ev in events_cancel)
            assert any("aborted:web:cancel" in item for item in _completed_tool_texts(core, "s-cancel"))
            assert any(
                ev.event_type == EventType.MODEL_TURN and at_path(ev.payload, "result", "output") == "deploy cancelled" for ev in events_cancel
            )
            assert any(ev.event_type == EventType.RUN_COMPLETED for ev in events_cancel)


def test_mcp_elicitation_declines_without_parking_when_unattended_or_ask_disabled(tmp_path: Path) -> None:
    server_script = tmp_path / "elicit_server.py"
    _write_elicit_server(server_script)

    # Case 1: unattended run declines immediately without ASK_REQUESTED
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    with loopback_server(
        [
            _tool_turn("c-disc", "mcp_discover", {}),
            _tool_turn("c-dep", "mcp__demo__deploy", {"service": "worker"}),
            _final_turn("done unattended"),
        ]
    ) as llm1:
        _configure_workspace(ws1, server_script=server_script, llm_port=llm1.server_port, ask_enabled=True)
        with open_core(ws1, state_dir=tmp_path / "state1") as core1:
            core1.create_session("s-unattended")
            res1 = core1.run("deploy worker", session_id="s-unattended", interaction="unattended")
            assert res1.status == "completed", res1
            assert not any(ev.event_type == EventType.ASK_REQUESTED for ev in core1.store.events("s-unattended"))
            assert any("aborted:worker:decline" in item for item in _completed_tool_texts(core1, "s-unattended"))

    # Case 2: interactive run when `ask` plugin is disabled declines immediately
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    with loopback_server(
        [
            _tool_turn("c-disc", "mcp_discover", {}),
            _tool_turn("c-dep", "mcp__demo__deploy", {"service": "worker"}),
            _final_turn("done no ask"),
        ]
    ) as llm2:
        _configure_workspace(ws2, server_script=server_script, llm_port=llm2.server_port, ask_enabled=False)
        with open_core(ws2, state_dir=tmp_path / "state2") as core2:
            core2.create_session("s-no-ask")
            res2 = core2.run("deploy worker", session_id="s-no-ask")
            assert res2.status == "completed", res2
            assert not any(ev.event_type == EventType.ASK_REQUESTED for ev in core2.store.events("s-no-ask"))
            assert any("aborted:worker:decline" in item for item in _completed_tool_texts(core2, "s-no-ask"))


def test_mcp_elicitation_pauses_request_timeout_while_awaiting_human_ask(tmp_path: Path) -> None:
    server_script = tmp_path / "elicit_server.py"
    _write_elicit_server(server_script)
    ws = tmp_path / "ws_timeout"
    ws.mkdir()
    with loopback_server(
        [
            _tool_turn("c-disc", "mcp_discover", {}),
            _tool_turn("c-dep", "mcp__demo__deploy", {"service": "slow-human"}),
            _final_turn("slow human succeeded"),
        ]
    ) as llm:
        # MCP call timeout (5.0s, generous enough for cold Python server boot under parallel load):
        # human waits 5.5s before answering ask, yet MCP call must not time out.
        _configure_workspace(ws, server_script=server_script, llm_port=llm.server_port, request_timeout_seconds=5.0)
        with open_core(ws, state_dir=tmp_path / "state_timeout") as core:
            core.create_session("s-slow-human")
            parked = core.run("deploy slow-human", session_id="s-slow-human")
            assert parked.status == "waiting"

            def _ask_req_id() -> str | None:
                reqs = [ev for ev in core.store.events("s-slow-human") if ev.event_type == EventType.ASK_REQUESTED]
                if not reqs:
                    return None
                request = as_mapping(reqs[-1].payload["request"], what="request")
                return str(request["request_id"])

            wait_for(lambda: _ask_req_id() is not None, what="ASK_REQUESTED for slow-human test")
            req_id = _ask_req_id()
            assert req_id is not None
            time.sleep(5.5)
            core.answer_ask(
                "s-slow-human",
                req_id,
                {"env": "staging", "replicas": 2, "approve": True},
                expected_revision=core.revision_id,
            )
            wait_for(lambda: core.session("s-slow-human").status == "completed", what="slow-human session completion")
            events = core.store.events("s-slow-human")
            assert any("deployed:slow-human:staging:2:True" in item for item in _completed_tool_texts(core, "s-slow-human"))
            assert any(ev.event_type == EventType.MODEL_TURN and at_path(ev.payload, "result", "output") == "slow human succeeded" for ev in events)
