"""C3/C12 acceptance: core-owned child lifecycle and per-session tool visibility."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import DEACTIVATE_TOOL, DELEGATE_TOOL, PROBE_TOOL, write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.core.engine import Core
from voidcode.core.events import CHILD_MESSAGE_OWNER, EventType
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import ChildWaitCycleError

PLUGIN_ID = "reload-fixture"


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "delegation reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _tools_in_request(request: dict[str, object]) -> set[str]:
    tools = request.get("tools")
    assert isinstance(tools, list)
    return {str(tool["function"]["name"]) for tool in tools if isinstance(tool, dict)}


def _tool_outputs(core: Core, session_id: str) -> list[str]:
    outputs = []
    for event in core.events_after(session_id):
        if event.event_type != "core.tool_completed":
            continue
        result = event.payload.get("result")
        if isinstance(result, Mapping):
            output = result.get("output")
            if isinstance(output, Mapping) and isinstance(output.get("text"), str):
                outputs.append(str(output["text"]))
    return outputs


def test_delegated_children_run_and_join_with_a_narrowed_tool_scope(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", delegating=True)
    replies = [
        # Parent: spawn two children, each limited to the probe tool.
        _turn(_call("delegate-1", DELEGATE_TOOL, prompts=["child one", "child two"], allowlist=[PROBE_TOOL])),
        # Any order across the two concurrent children: probe, done, probe, done.
        _turn(_call("probe-a", PROBE_TOOL)),
        _turn(output="child finished"),
        _turn(_call("probe-b", PROBE_TOOL)),
        _turn(output="child finished"),
        # Parent continues after both joins.
        _turn(output="parent done"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("parent")
        result = core.run("delegate the work", session_id="parent")
        assert result.status == "completed"
        assert result.output == "parent done"

        delegated = json.loads(_tool_outputs(core, "parent")[-1])
        children = delegated["children"]
        assert len(children) == 2
        assert [child["status"] for child in children] == ["completed", "completed"]
        assert all(child["child_session_id"] for child in children)

        # Each child got its own durable session, linked to the parent, with the narrowed scope.
        for child in children:
            record = core.session(child["child_session_id"])
            assert record.parent_session_id == "parent"
            assert record.depth == 1
            assert record.root_session_id == "parent"
            assert record.tool_allowlist == (PROBE_TOOL,)

        # The child dispatches advertised exactly the allowlisted tool.
        child_requests = [request for request in server.requests[1:5]]
        for request in child_requests:
            assert _tools_in_request(request) == {PROBE_TOOL}

        spawned = [event for event in core.events_after("parent") if event.event_type == "core.child_spawned"]
        finished = [event for event in core.events_after("parent") if event.event_type == "core.child_finished"]
        assert len(spawned) == 2
        assert len(finished) == 2


def test_unanswered_child_messages_are_not_limited_by_unrelated_pending_work(tmp_path: Path) -> None:
    core = open_core_for_test(tmp_path, auto_drain=False)
    core.create_session("parent")
    core.store.create_child_session(
        "waiting",
        str(tmp_path / "workspace"),
        core.revision_id,
        parent_session_id="parent",
        root_session_id="parent",
        depth=1,
        birth={"root_id": "root", "root_action_budget": None},
    )

    def enqueue(message: str, child: str, *, owner: str = CHILD_MESSAGE_OWNER, question: bool = False) -> None:
        core.store.enqueue_continuation(
            message,
            owner,
            "parent",
            "core",
            "run",
            core.revision_id,
            {"kind": "child_parent_message", "child_session_id": child, "await_reply": question},
            root_id="root",
        )

    for index in range(101):
        enqueue(f"progress-{index}", "reporter")
    enqueue("foreign", "other", owner="plugin", question=True)
    enqueue("question", "waiting", question=True)
    assert core.delegation.unresolved_parent_awaits("parent") == {"waiting": "question"}


def test_child_limits_and_scope_are_enforced_by_the_core(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", delegating=True)
    # The chain quota owner is policy.max_root_children (default 4); _configure leaves
    # it unset, so size the provider script to the admitted default.
    budget = 4
    # Every spawned child auto-drives exactly one provider turn: supply one final
    # reply per child the quota admits, then join each child before the server
    # exits so no child thread outlives its provider or the store.
    replies = [_turn(output=f"child {index} done") for index in range(budget)]
    with loopback_server(replies) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        assert core.config.max_root_children == budget
        core.create_session("root")
        session = core.session("root")
        children: list[str] = []

        # A tool outside the admitted catalog cannot be requested.
        with pytest.raises(ValueError, match="names an unknown tool"):
            core.spawn_child("root", "child", tool_allowlist=("no_such_tool",))
        # Narrowing inside a child is allowed; widening is refused.
        child = core.spawn_child("root", "scoped child", tool_allowlist=(PROBE_TOOL,))
        children.append(child)
        with pytest.raises(ValueError, match="widens the parent scope"):
            core.spawn_child(child, "grandchild", tool_allowlist=(PROBE_TOOL, DEACTIVATE_TOOL))
        record = core.session(child)
        assert record.depth == 1
        assert record.root_session_id == "root"
        assert session.depth == 0

        # The chain's child quota is finite and counts every child of the root chain.
        while len(core.store.descendant_sessions("root")) < budget:
            children.append(core.spawn_child("root", "budget child"))
        with pytest.raises(ValueError, match="spawn budget exhausted"):
            core.spawn_child("root", "one too many")

        # Join every driven child while the provider is still listening: each must
        # reach its terminal state, and the join consumes its published fact.
        assert len(children) == budget
        for child_id in children:
            outcome = core.join_child("root", child_id, timeout_seconds=60.0)
            assert outcome.status == "completed", outcome.as_payload()
        assert len(server.requests) == budget


def test_child_cannot_call_a_tool_outside_its_scope(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", delegating=True)
    replies = [
        _turn(_call("delegate-1", DELEGATE_TOOL, prompts=["do something"], allowlist=[PROBE_TOOL])),
        # The child tries a tool it is not allowed to see.
        _turn(_call("note-1", DEACTIVATE_TOOL)),
        _turn(output="child finished"),
        _turn(output="parent done"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("parent")
        assert core.run("delegate", session_id="parent").status == "completed"
        children = [record for record in core.store.sessions(workspace=str(core.workspace)) if record.parent_session_id == "parent"]
        assert len(children) == 1
        child_events = list(core.events_after(children[0].session_id))
        denied = [
            event
            for event in child_events
            if event.event_type == "core.tool_completed" and "profile scope" in json.dumps(json_wire_object(event.payload))
        ]
        assert denied, "the out-of-scope call must be denied inside the child"


def test_child_question_and_reply_survive_restart(tmp_path: Path) -> None:
    import threading

    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1")
    block_cancel_child = threading.Event()
    child_in_provider = threading.Event()

    def _reply(payload: dict[str, object], _idx: int) -> dict[str, object]:
        if "block-for-cancel" in json.dumps(payload):
            child_in_provider.set()
            block_cancel_child.wait(timeout=5.0)
        return _turn(output="child waiting")

    with loopback_server() as server:
        server.before_reply = _reply
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path, auto_drain=False)
        core.create_session("parent")
        child = core.spawn_child("parent", "initial work")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"

        # 1. Two questions arrive while parent has not claimed them yet; one reply answers both.
        q1 = core.send_parent(child, "Question 1?", await_reply=True)
        q2 = core.send_parent(child, "Question 2?", await_reply=True)
        assert core.delegation.unresolved_parent_awaits("parent") == {child: q2.message_id}
        with pytest.raises(ChildWaitCycleError):
            core.delegation.wait_children("parent", (child,))

        core.send_child("parent", child, "Proceed with both")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"
        assert core.delegation.unresolved_parent_awaits("parent") == {}

        # Restart before parent claims the old pending questions: neither may reappear.
        core.close()
        restarted = open_core_for_test(tmp_path, auto_drain=False)
        assert restarted.delegation.unresolved_parent_awaits("parent") == {}
        assert q1.message_id != q2.message_id

        # 2. A question claimed into parent history (no longer pending) still survives restart until answered.
        q3 = restarted.send_parent(child, "Question 3?", await_reply=True)
        restarted.store.claim_and_start_continuation(
            "parent",
            "parent-run-1",
            "turn-1",
            revision_id=restarted.revision_id,
            continuation_id=q3.message_id,
            caller_chain=frozenset({"parent"}),
        )
        assert restarted.delegation.unresolved_parent_awaits("parent") == {child: q3.message_id}

        restarted.close()
        restarted2 = open_core_for_test(tmp_path, auto_drain=False)
        assert restarted2.delegation.unresolved_parent_awaits("parent") == {child: q3.message_id}
        with pytest.raises(ChildWaitCycleError):
            restarted2.delegation.wait_children("parent", (child,))

        # 3. Cancelling a running child clears its unanswered question durably across restart.
        running_child = restarted2.spawn_child("parent", "block-for-cancel")
        assert child_in_provider.wait(timeout=5.0)
        q4 = restarted2.send_parent(running_child, "Question 4?", await_reply=True)
        assert restarted2.delegation.unresolved_parent_awaits("parent")[running_child] == q4.message_id
        assert restarted2.cancel_child("parent", running_child, reason="abort child") is True
        block_cancel_child.set()
        assert restarted2.join_child("parent", running_child, timeout_seconds=10.0).status == "cancelled"
        assert running_child not in restarted2.delegation.unresolved_parent_awaits("parent")
        restarted2.close()
        restarted3 = open_core_for_test(tmp_path, auto_drain=False)
        assert running_child not in restarted3.delegation.unresolved_parent_awaits("parent")


def test_child_questions_are_isolated_from_rewound_forks(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1")
    with loopback_server() as server:
        server.before_reply = lambda _payload, _idx: _turn(output="ok")
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path, auto_drain=False)
        core.create_session("parent")

        # Turn 1: parent runs, spawns child, child asks q1, and q1 is committed onto parent history.
        assert core.run("turn 1", session_id="parent").status == "completed"
        child = core.spawn_child("parent", "child work")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"
        q1 = core.send_parent(child, "Need parent choice", await_reply=True)
        core.drain_continuations("parent", limit=1, continuation_id=q1.message_id)
        assert core.delegation.unresolved_parent_awaits("parent") == {child: q1.message_id}

        # Turn 2: parent runs turn 2 while q1 is still pending, then replies later.
        assert core.run("turn 2", session_id="parent").status == "completed"
        turn2_user_seq = [
            ev.sequence for ev in core.events_after("parent") if ev.event_type == EventType.USER_MESSAGE and ev.payload.get("content") == "turn 2"
        ][0]
        core.send_child("parent", child, "Use option A")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"
        assert core.delegation.unresolved_parent_awaits("parent") == {}

        # Rewind before Turn 2: copied events contain q1, yet fork must NOT inherit q1 or control old child.
        before_reply_fork = core.rewind_session("parent", before_sequence=turn2_user_seq)
        fork_id = before_reply_fork.session.session_id
        assert core.delegation.unresolved_parent_awaits(fork_id) == {}
        with pytest.raises(PermissionError, match="pre-rewind branch"):
            core.send_child(fork_id, child, "Use option B")
        with pytest.raises(PermissionError, match="pre-rewind branch"):
            core.delegation.wait_children(fork_id, (child,))

        # Double rewind from fork_id keeps pre-rewind branch child isolation intact.
        turn1_seq = core.rewind_points(fork_id)[0].sequence
        hop2_fork = core.rewind_session(fork_id, before_sequence=turn1_seq)
        assert core.delegation.unresolved_parent_awaits(hop2_fork.session.session_id) == {}
        with pytest.raises(PermissionError, match="pre-rewind branch"):
            core.send_child(hop2_fork.session.session_id, child, "Still isolated")

        # Late question from source child only belongs to source parent, never wakes forks across restart.
        q2 = core.send_parent(child, "Late question on source branch", await_reply=True)
        core.drain_continuations("parent", limit=1, continuation_id=q2.message_id)
        assert core.delegation.unresolved_parent_awaits("parent") == {child: q2.message_id}
        assert core.delegation.unresolved_parent_awaits(fork_id) == {}
        assert core.delegation.unresolved_parent_awaits(hop2_fork.session.session_id) == {}

        core.close()
        restarted = open_core_for_test(tmp_path, auto_drain=False)
        assert restarted.delegation.unresolved_parent_awaits("parent") == {child: q2.message_id}
        assert restarted.delegation.unresolved_parent_awaits(fork_id) == {}
        assert restarted.delegation.unresolved_parent_awaits(hop2_fork.session.session_id) == {}


def test_child_question_resolution_has_no_in_process_cap(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1")
    with loopback_server() as server:
        server.before_reply = lambda _payload, _idx: _turn(output="ack")
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path, auto_drain=False)
        core.create_session("parent")
        child = core.spawn_child("parent", "high volume child")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"

        # Exceed the former 512 in-process cleared-message cap with unanswered pending continuations.
        for index in range(530):
            core.send_parent(child, f"question {index}", await_reply=True)
            if index % 50 == 49:
                core.send_child("parent", child, f"reply batch {index}")
                assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"
        core.send_child("parent", child, "final reply")
        assert core.join_child("parent", child, timeout_seconds=10.0).status == "completed"

        assert core.delegation.unresolved_parent_awaits("parent") == {}
        core.close()
        restarted = open_core_for_test(tmp_path, auto_drain=False)
        assert restarted.delegation.unresolved_parent_awaits("parent") == {}


def test_join_child_wakes_and_cancels_on_admission_guard(tmp_path: Path) -> None:
    from concurrent.futures import CancelledError

    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1")
    with loopback_server() as server:
        server.before_reply = lambda _payload, _idx: _turn(output="ack")
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path, auto_drain=False)
        core.create_session("parent")
        child = core.spawn_child("parent", "guarded child")
        with pytest.raises(CancelledError, match="cancelled"):
            core.join_child("parent", child, timeout_seconds=30.0, admission_guard=lambda: False)
