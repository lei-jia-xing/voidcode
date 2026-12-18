"""Tests for child waiting-gate differentiation (ask vs approval) and switch_session navigation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.polling import wait_for
from tests.fixtures.tui_stubs import StubClient, StubTerminal, settle_app
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SessionStatus, StoreConflict
from voidcode.plugins.subagents.monitor import MONITOR_COMMAND, SubagentStatusView
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.services import DescendantNode
from voidcode.sdk.testing import MemoryResourceReaderServices
from voidcode.sdk.views import MarkdownViewData, ViewAction
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveMarkdown


def _tool_call_reply(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        },
        finish="tool_calls",
    )


def test_subagent_waiting_gates_distinguish_ask_and_approval_end_to_end(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"

    def handler(payload: Mapping[str, object], _index: int) -> dict[str, object]:
        messages = payload.get("messages")
        assert isinstance(messages, list)
        user_text = "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, Mapping) and m.get("role") == "user")
        tool_msgs = [m for m in messages if isinstance(m, Mapping) and m.get("role") == "tool"]

        if "CHILD_ASK_CASE" in user_text:
            if not tool_msgs:
                return _tool_call_reply(
                    "ask-1",
                    "ask",
                    {
                        "title": "Pick target",
                        "questions": [{"kind": "field", "name": "target", "label": "Target", "required": True}],
                    },
                )
            return openai_response(message={"role": "assistant", "content": f"Answered: {tool_msgs[-1].get('content')}"}, finish="stop")

        if "CHILD_FAST_CASE" in user_text:
            return openai_response(message={"role": "assistant", "content": "Fast sibling done"}, finish="stop")

        if "CHILD_APPROVAL_CASE" in user_text:
            if not tool_msgs:
                return _tool_call_reply("wr-1", "write", {"path": "note.txt", "content": "hello"})
            return openai_response(message={"role": "assistant", "content": "Wrote note.txt"}, finish="stop")

        if "SPAWN_ASK_PARENT" in user_text:
            if len(tool_msgs) == 0:
                return _tool_call_reply(
                    "p-spawn-1",
                    "task",
                    {"prompt": "CHILD_ASK_CASE", "label": "ask-worker"},
                )
            if len(tool_msgs) == 1:
                return _tool_call_reply(
                    "p-spawn-fast",
                    "task",
                    {"prompt": "CHILD_FAST_CASE", "label": "fast-worker"},
                )
            if len(tool_msgs) == 2:
                return _tool_call_reply("p-wait-1", "wait", {})
            return openai_response(message={"role": "assistant", "content": f"Parent observed: {tool_msgs[-1].get('content')}"}, finish="stop")

        if "SPAWN_APPROVAL_PARENT" in user_text:
            if len(tool_msgs) == 0:
                return _tool_call_reply(
                    "p-spawn-2",
                    "task",
                    {"prompt": "CHILD_APPROVAL_CASE", "label": "write-worker"},
                )
            return openai_response(message={"role": "assistant", "content": "Spawned write-worker"}, finish="stop")

        return openai_response(message={"role": "assistant", "content": "done"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        monkeypatch.setenv("ENDPOINT_API_KEY", "test-key")
        monkeypatch.setenv("ENDPOINT_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/test-model"},
                    "policy": {"approval_mode": "ask"},
                    "providers": {"endpoint": {"base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=state) as core:
            # 1. Child parks on ask while fast sibling completes: wait reports ask-worker pending with waiting_kind='ask'.
            parent1 = core.create_session("parent-ask")
            run1 = core.run("SPAWN_ASK_PARENT", session_id=parent1.session_id, max_steps=6)
            while run1.status == "waiting" and run1.pending_approval is not None:
                run1 = core.resume(
                    parent1.session_id,
                    ResumeSpec(approval_request_id=str(run1.pending_approval["request_id"]), decision="allow", max_steps=6),
                )
            assert run1.status == "completed"
            assert run1.output is not None and "waiting on ask" in run1.output
            assert "Pick target" in run1.output

            def _ask_child_node() -> DescendantNode | None:
                for node in core.delegation.list_descendants(parent1.session_id):
                    if node.label == "ask-worker" and node.status == SessionStatus.WAITING.value:
                        return node
                return None

            wait_for(lambda: _ask_child_node() is not None, what="ask-worker waiting on ask", timeout=5.0)
            ask_child = _ask_child_node()
            assert ask_child is not None
            assert ask_child.waiting_kind == "ask"
            assert ask_child.awaiting_approval is False
            assert ask_child.pending_title == "Pick target"
            assert ask_child.pending_request_id is not None

            # Inspecting directly via task(operation="output", timeout=0.05) also surfaces waiting_kind='ask'.
            out_snap = core.delegation.join_child(parent1.session_id, ask_child.session_id, timeout_seconds=0.05)
            assert out_snap.status == "waiting"
            assert out_snap.waiting_kind == "ask"
            assert out_snap.pending_title == "Pick target"
            assert out_snap.pending_request_id == ask_child.pending_request_id

            detail_res = core.command_input(
                parent1.session_id,
                MONITOR_COMMAND,
                arguments={"target_session_id": ask_child.session_id},
                expected_revision=core.revision_id,
            )
            assert detail_res.presentation is not None
            md = MarkdownViewData.from_payload(detail_res.presentation.data)
            assert "parked waiting for an ask answer" in md.content
            switch_action = next(a for a in md.actions if a.kind == "switch_session")
            assert switch_action.label == "Open child to answer"
            assert dict(switch_action.arguments) == {"session_id": ask_child.session_id}

            parked = core.store.checkpoint(ask_child.session_id)
            assert parked is not None and parked.payload["root_id"] == core.captured_child_root_id(ask_child.session_id)
            with monkeypatch.context() as patch:
                patch.setattr(core, "captured_child_root_id", lambda session_id: "foreign-root")
                with pytest.raises(StoreConflict, match="captured birth authorization"):
                    core.answer_ask(ask_child.session_id, ask_child.pending_request_id, {"target": "prod"}, expected_revision=core.revision_id)
            assert core.store.checkpoint(ask_child.session_id) == parked

            # Answering the child's ask unblocks and completes the child cleanly.
            ans = core.answer_ask(
                ask_child.session_id,
                ask_child.pending_request_id,
                {"target": "prod"},
                expected_revision=core.revision_id,
            )
            assert ans.status == "completed"
            assert ans.output is not None and "prod" in ans.output

            # 2. Child parks on approval: wait/descendants see waiting_kind='approval' + awaiting_approval=True.
            parent2 = core.create_session("parent-approval")
            run2 = core.run("SPAWN_APPROVAL_PARENT", session_id=parent2.session_id, max_steps=6)
            while run2.status == "waiting" and run2.pending_approval is not None:
                run2 = core.resume(
                    parent2.session_id,
                    ResumeSpec(approval_request_id=str(run2.pending_approval["request_id"]), decision="allow", max_steps=6),
                )
            assert run2.status == "completed"

            def _approval_child_node() -> DescendantNode | None:
                nodes = core.delegation.list_descendants(parent2.session_id)
                if nodes and nodes[0].status == SessionStatus.WAITING.value:
                    return nodes[0]
                return None

            wait_for(lambda: _approval_child_node() is not None, what="write-worker waiting on approval", timeout=5.0)
            approval_child = _approval_child_node()
            assert approval_child is not None
            assert approval_child.waiting_kind == "approval"
            assert approval_child.awaiting_approval is True
            assert approval_child.pending_title == "write"
            assert approval_child.pending_request_id is not None

            detail_res2 = core.command_input(
                parent2.session_id,
                MONITOR_COMMAND,
                arguments={"target_session_id": approval_child.session_id},
                expected_revision=core.revision_id,
            )
            assert detail_res2.presentation is not None
            md2 = MarkdownViewData.from_payload(detail_res2.presentation.data)
            assert "parked waiting for approval (write)" in md2.content
            switch_action2 = next(a for a in md2.actions if a.kind == "switch_session")
            assert switch_action2.label == "Open child to approve"
            assert dict(switch_action2.arguments) == {"session_id": approval_child.session_id}

            spec = ResumeSpec(approval_request_id=approval_child.pending_request_id, decision="allow", max_steps=6)
            parked = core.store.checkpoint(approval_child.session_id)
            assert parked is not None and parked.payload["root_id"] == core.captured_child_root_id(approval_child.session_id)
            with monkeypatch.context() as patch:
                patch.setattr(core, "captured_child_root_id", lambda session_id: "foreign-root")
                with pytest.raises(StoreConflict, match="captured birth authorization"):
                    core.resume(approval_child.session_id, spec)
            assert core.store.checkpoint(approval_child.session_id) == parked
            assert not (ws / "note.txt").exists()
            assert core.resume(approval_child.session_id, spec).status == "completed"
            assert (ws / "note.txt").read_text() == "hello"


def test_subagent_status_view_and_tui_switch_session_action() -> None:
    class _Services(MemoryResourceReaderServices):
        def list_descendants(self) -> tuple[DescendantNode, ...]:
            return (
                DescendantNode(
                    session_id="child-ask-1",
                    parent_session_id="root-1",
                    depth=1,
                    status="waiting",
                    run_id="run-a",
                    label="Clarifier",
                    waiting_kind="ask",
                    pending_request_id="req-1",
                    pending_title="Need environment",
                ),
            )

    view = SubagentStatusView().render("root-1", _Services())  # type: ignore[arg-type]
    assert view.live is True
    assert " · ask" in str(view.data)

    action = ViewAction(label="Open child to answer", kind="switch_session", arguments={"session_id": "child-ask-1"})
    assert action.as_payload()["kind"] == "switch_session"

    client = StubClient()
    app = CoreTuiApp(client, session_id="root-1", terminal=StubTerminal(width=90, height=24))
    md = MarkdownViewData(content="Child parked on ask", actions=(action,))
    app.state.overlays.show(InteractiveMarkdown(md, revision_id="rev-1", title="Subagent"))
    app._handle_overlay_key(Key("enter"))
    settle_app(app)

    assert app.state.session_id == "child-ask-1"
    assert app.state.overlays.active is None
