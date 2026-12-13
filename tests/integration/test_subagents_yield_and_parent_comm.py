"""Real-Core integration tests for accepted-yield completion, agent:// JSON paths, send_parent, and wait cycles."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, register_core
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.events import EventType
from voidcode.sdk.services import ChildWaitCycleError

_SUBAGENTS_ROOT = Path(__file__).resolve().parents[2] / "src" / "voidcode" / "plugins" / "subagents"


def _open_minimal_subagents_core(tmp_path: Path, server: OpenAILoopbackServer) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {
            "endpoint": {
                "api_key": "loopback-key",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            }
        },
        "plugins": {
            **bundled_plugin_config(),
            "providers": {"enabled": True},
            "files": {"enabled": True},
            "subagents": {"path": str(_SUBAGENTS_ROOT), "enabled": True},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
    return register_core(open_core(workspace, state_dir=state_dir))


def _call(call_id: str, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(dict(arguments))}}


def _tool_names(request: Mapping[str, object]) -> list[str]:
    tools = request.get("tools")
    if not isinstance(tools, list):
        return []
    return [str(entry["function"]["name"]) for entry in tools if isinstance(entry, dict) and isinstance(entry.get("function"), dict)]


def _last_role_text(messages: object, role: str) -> str:
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, Mapping) and msg.get("role") == role:
            return str(msg.get("content") or "")
    return ""


def _has_tool_result(messages: object, call_id: str) -> bool:
    if not isinstance(messages, list):
        return False
    return any(isinstance(msg, Mapping) and msg.get("role") == "tool" and msg.get("tool_call_id") == call_id for msg in messages)


def _extract_agent_id(content: str) -> str:
    for line in content.splitlines():
        if "agent://" in line:
            return line.split("agent://", 1)[1].split()[0].rstrip(".,)")
    raise AssertionError(f"no agent:// uri in tool output: {content}")


def test_child_submit_result_completes_run_normally_and_serves_agent_json_path(tmp_path: Path) -> None:
    sample = tmp_path / "workspace" / "note.txt"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("alpha\n", encoding="utf-8")

    schema = {
        "type": "object",
        "properties": {"findings": {"type": "array", "items": {"type": "object"}}, "summary": {"type": "string"}},
        "required": ["findings", "summary"],
        "additionalProperties": False,
    }
    captured_child_id: list[str] = []
    seen_tools_by_role: dict[str, list[str]] = {}

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object] | None:
        tools = _tool_names(payload)
        msgs = payload.get("messages")
        assert isinstance(msgs, list)
        user_msg = _last_role_text(msgs, "user")

        # Child turn vs parent turn disambiguated cleanly by tool visibility
        if "submit_result" in tools:
            seen_tools_by_role["child"] = tools
            if not _has_tool_result(msgs, "child-bad-submit"):
                return openai_response(
                    message={
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [_call("child-bad-submit", "submit_result", {"result": {"findings": []}})],
                    },
                    finish="tool_calls",
                )
            # Bundle submit_result alongside trailing read to prove trailing calls settle safely
            # and NO extra provider turn happens after submit_result commits.
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        _call(
                            "child-good-submit",
                            "submit_result",
                            {"result": {"findings": [{"file": "note.txt", "line": 1}], "summary": "verified"}},
                        ),
                        _call("child-trailing-read", "read", {"path": "note.txt"}),
                    ],
                },
                finish="tool_calls",
            )

        seen_tools_by_role["parent"] = tools
        if not _has_tool_result(msgs, "parent-spawn"):
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        _call(
                            "parent-spawn",
                            "task",
                            {"prompt": "inspect note.txt", "result_schema": schema, "run_in_background": False},
                        )
                    ],
                },
                finish="tool_calls",
            )
        # Inspect parent tool body to grab child_id and read agent://<child>/findings/0/file
        spawn_tool_msg = next(m for m in msgs if isinstance(m, Mapping) and m.get("tool_call_id") == "parent-spawn")
        child_id = _extract_agent_id(str(spawn_tool_msg["content"]))
        captured_child_id[:] = [child_id]
        if not _has_tool_result(msgs, "parent-read-subpath"):
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call("parent-read-subpath", "read", {"path": f"agent://{child_id}/findings/0/file"})],
                },
                finish="tool_calls",
            )
        sub_msg = next(m for m in msgs if isinstance(m, Mapping) and m.get("tool_call_id") == "parent-read-subpath")
        assert "note.txt" in str(sub_msg["content"])
        _ = user_msg
        return openai_response(message={"role": "assistant", "content": "parent completed"}, finish="stop")

    with loopback_server() as server:
        server.before_reply = _route
        core = _open_minimal_subagents_core(tmp_path, server)
        parent = core.create_session("parent-yield")
        result = core.run("delegate structured check", session_id=parent.session_id)

        assert result.status == "completed", result.error
        assert "submit_result" not in seen_tools_by_role["parent"]
        assert "send_parent" not in seen_tools_by_role["parent"]
        assert {"submit_result", "send_parent"} <= set(seen_tools_by_role["child"])

        child_id = captured_child_id[0]
        child_events = core.store.events(child_id)
        assert any(ev.event_type == EventType.CHILD_YIELDED for ev in child_events)
        completed_ev = next(ev for ev in reversed(child_events) if ev.event_type == EventType.RUN_COMPLETED)
        assert completed_ev.payload.get("accepted_yield") is True

        child_turns = [ev for ev in child_events if ev.event_type == EventType.MODEL_TURN]
        assert len(child_turns) == 2, "child must complete immediately on submit_result without a 3rd LLM turn"

        # Follow-up send_child against same child remains valid (trailing batch calls were paired cleanly).
        snapshot = core.delegation.read_child_snapshot(parent.session_id, child_id)
        assert snapshot is not None
        assert snapshot.terminal_run is not None and snapshot.terminal_run.accepted_yield is True
        assert snapshot.latest_outcome is not None and snapshot.latest_outcome.accepted_yield is True


def test_send_parent_progress_and_wait_cycle_detection_and_stalled_waiter(tmp_path: Path) -> None:
    progress_gate = threading.Event()
    await_gate = threading.Event()
    phase: dict[str, str] = {"mode": "progress"}

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object] | None:
        tools = _tool_names(payload)
        msgs = payload.get("messages")
        assert isinstance(msgs, list)

        if "send_parent" in tools:
            if phase["mode"] == "progress":
                if not _has_tool_result(msgs, "c-prog"):
                    progress_gate.wait(timeout=5)
                    return openai_response(
                        message={
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [_call("c-prog", "send_parent", {"message": "halfway there", "progress": True})],
                        },
                        finish="tool_calls",
                    )
                return openai_response(
                    message={
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [_call("c-done", "submit_result", {"result": "progress-complete"})],
                    },
                    finish="tool_calls",
                )
            # Cycle mode: ask parent and wait for follow-up reply.
            if not _has_tool_result(msgs, "c-ask"):
                await_gate.wait(timeout=5)
                return openai_response(
                    message={
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [_call("c-ask", "send_parent", {"message": "Should I proceed?", "await_reply": True})],
                    },
                    finish="tool_calls",
                )
            # After parent replies via send_child, complete with submit_result
            if any("Follow-up from your parent" in str(m.get("content", "")) for m in msgs if isinstance(m, Mapping)):
                return openai_response(
                    message={
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [_call("c-finish", "submit_result", {"result": "answered-and-done"})],
                    },
                    finish="tool_calls",
                )
            return openai_response(message={"role": "assistant", "content": "waiting for parent"}, finish="stop")

        # Parent logic
        if phase["mode"] == "progress":
            if not _has_tool_result(msgs, "p-spawn-1"):
                return openai_response(
                    message={
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [_call("p-spawn-1", "task", {"prompt": "bg progress child", "run_in_background": True})],
                    },
                    finish="tool_calls",
                )
            if not _has_tool_result(msgs, "p-wait-1"):
                progress_gate.set()
                return openai_response(
                    message={"role": "assistant", "content": None, "tool_calls": [_call("p-wait-1", "wait", {})]},
                    finish="tool_calls",
                )
            wait_msg = next(m for m in msgs if isinstance(m, Mapping) and m.get("tool_call_id") == "p-wait-1")
            assert "progress-complete" in str(wait_msg["content"])
            return openai_response(message={"role": "assistant", "content": "progress child ok"}, finish="stop")

        # Cycle phase: spawn child, trigger cycle detection on wait, then reply.
        if not _has_tool_result(msgs, "p-spawn-2"):
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call("p-spawn-2", "task", {"prompt": "cycle child", "run_in_background": True})],
                },
                finish="tool_calls",
            )
        if not _has_tool_result(msgs, "p-wait-cycle"):
            await_gate.set()
            return openai_response(
                message={"role": "assistant", "content": None, "tool_calls": [_call("p-wait-cycle", "wait", {})]},
                finish="tool_calls",
            )
        wait_err = next(m for m in msgs if isinstance(m, Mapping) and m.get("tool_call_id") == "p-wait-cycle")
        assert "blocking wait cycle detected" in str(wait_err["content"])
        if not _has_tool_result(msgs, "p-send-reply"):
            # First try ending without replying -> stalled waiter triggers ONE steering nudge!
            if not any("Stalled child notice" in str(m.get("content", "")) for m in msgs if isinstance(m, Mapping)):
                return openai_response(message={"role": "assistant", "content": "oops ending early"}, finish="stop")
            # Now reply via task(operation='send') using the child_id mentioned in the stalled notice
            notice_text = _last_role_text(msgs, "system")
            spawn_msg = next(m for m in msgs if isinstance(m, Mapping) and m.get("tool_call_id") == "p-spawn-2")
            child_id = _extract_agent_id(str(spawn_msg["content"]))
            assert child_id in notice_text
            assert "task(operation=" not in notice_text
            assert "Should I proceed?" not in notice_text
            assert any("Should I proceed?" in str(m.get("content")) for m in msgs if isinstance(m, Mapping) and m.get("role") == "user")
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call("p-send-reply", "task", {"operation": "send", "task_id": child_id, "prompt": "Proceed now"})],
                },
                finish="tool_calls",
            )
        if not _has_tool_result(msgs, "p-wait-final"):
            return openai_response(
                message={"role": "assistant", "content": None, "tool_calls": [_call("p-wait-final", "wait", {})]},
                finish="tool_calls",
            )
        return openai_response(message={"role": "assistant", "content": "cycle resolved"}, finish="stop")

    with loopback_server() as server:
        server.before_reply = _route
        core = _open_minimal_subagents_core(tmp_path, server)

        # 1. ?progress does NOT trip wait_children cycle guard
        p1 = core.create_session("p-progress")
        r1 = core.run("run progress child", session_id=p1.session_id)
        assert r1.status == "completed" and r1.output == "progress child ok"

        # 2. await_reply=True wakes wait_children immediately with cycle error, stalled waiter nudges once, send clears it
        phase["mode"] = "cycle"
        p2 = core.create_session("p-cycle")
        r2 = core.run("run cycle child", session_id=p2.session_id)
        assert r2.status == "completed" and r2.output == "cycle resolved"

        # 3. Direct Core send_parent lineage refusal + ChildWaitCycleError propagation
        root = core.create_session("root-direct")
        with pytest.raises(PermissionError, match="delegated child session"):
            core.send_parent(root.session_id, "hello")
        child = core.spawn_child(root.session_id, "quiet")
        core.delegation.send_parent(child, "question", await_reply=True)
        with pytest.raises(ChildWaitCycleError):
            core.delegation.wait_children(root.session_id, (child,))
