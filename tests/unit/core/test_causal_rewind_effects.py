"""Unit tests for state history, plugin prepare_fork hooks, root rewind planning, and branch isolation."""

from __future__ import annotations

import json
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
import uvicorn

from tests.fixtures.core_factory import discard_core, loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.cli import main as cli_main
from voidcode.core.engine._rewind import validate_prefix_batch_boundary
from voidcode.core.events import EventType
from voidcode.core.storage.store import (
    CheckpointKind,
    EventDraft,
    ForkPreparedStateSpec,
    SessionStatus,
    StagedStateUpdate,
    StoredEvent,
)
from voidcode.plugins.compaction import SCHEMA_VERSION as COMPACTION_SCHEMA_VERSION
from voidcode.plugins.compaction.compaction_plugin import prepare_compaction_fork
from voidcode.plugins.eval import prepare_eval_fork
from voidcode.plugins.goal.lifecycle import prepare_goal_fork
from voidcode.plugins.goal.state import ActiveWindow, GoalState
from voidcode.plugins.plan.plan_plugin import SCHEMA_VERSION as PLAN_SCHEMA_VERSION
from voidcode.plugins.plan.plan_plugin import prepare_plan_fork
from voidcode.plugins.subagents.constants import SCHEMA_VERSION as SUBAGENTS_SCHEMA_VERSION
from voidcode.plugins.subagents.lifecycle import prepare_subagents_fork
from voidcode.plugins.todo import SCHEMA_VERSION as TODO_SCHEMA_VERSION
from voidcode.plugins.todo.context import prepare_todo_fork
from voidcode.projections.trace import TraceProjector
from voidcode.projections.usage import UsageProjector
from voidcode.sdk.codec import encode_provider_result, encode_tool_call
from voidcode.sdk.plugin import SessionForkContext
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.tools import ToolCall, ToolEffect
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient

PLUGIN_ID = "rewind-effects-fixture"


def _setup_core(tmp_path: Path):
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="ok")
    workspace = tmp_path / "workspace"
    replies = [openai_response(message={"role": "assistant", "content": "done"}, finish="stop")]
    with loopback_server(replies) as server:
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        return open_core_for_test(tmp_path), workspace


def test_session_state_history_is_immutable_and_restores_point_in_time(tmp_path: Path) -> None:
    core, _workspace = _setup_core(tmp_path)
    rev = core.command_catalog().revision_id
    sid = core.create_session("sess-state-hist").session_id

    core.store.commit_staged(
        sid,
        run_id="run-1",
        revision_id=rev,
        events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),),
        status=SessionStatus.IDLE,
        staged_state=(
            StagedStateUpdate(
                owner="todo",
                scope="session",
                scope_key=sid,
                payload={"schema_version": 1, "step": "v1"},
                expected_version=0,
                schema_version=1,
                revision_id=rev,
            ),
        ),
    )
    core.store.commit_staged(
        sid,
        run_id="run-2",
        revision_id=rev,
        events=(
            EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 2"}),
            EventDraft(EventType.MODEL_TURN, "model", "model", {"content": "reply 2"}),
        ),
        status=SessionStatus.IDLE,
        staged_state=(
            StagedStateUpdate(
                owner="todo",
                scope="session",
                scope_key=sid,
                payload={"schema_version": 1, "step": "v2"},
                expected_version=1,
                schema_version=1,
                revision_id=rev,
            ),
        ),
    )

    assert core.store.session_states_at(sid, 0) == ()
    at_1 = core.store.session_states_at(sid, 1)
    assert len(at_1) == 1
    assert at_1[0].at_sequence == 1
    assert at_1[0].payload == {"schema_version": 1, "step": "v1"}
    at_3 = core.store.session_states_at(sid, 3)
    assert len(at_3) == 1
    assert at_3[0].at_sequence == 3
    assert at_3[0].payload == {"schema_version": 1, "step": "v2"}

    for sql in (
        "UPDATE session_state_history SET payload_json = '{}' WHERE session_id = ?",
        "DELETE FROM session_state_history WHERE session_id = ?",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            core.store._connection.execute(sql, (sid,))  # noqa: SLF001


def test_fork_session_prefix_copies_root_only_with_prepared_states(tmp_path: Path) -> None:
    core, workspace = _setup_core(tmp_path)
    rev = core.command_catalog().revision_id
    parent = core.create_session("parent-orig").session_id
    child_id = "child-orig-1"
    child_rec = core.store.create_child_session(
        child_id,
        str(workspace),
        rev,
        parent_session_id=parent,
        root_session_id=parent,
        depth=1,
        birth={"root_id": "root-act-1", "label": "worker"},
    )
    core.store.commit_staged(
        child_rec.session_id,
        run_id="spawn-run",
        revision_id=rev,
        events=(
            EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "do turn 1"}),
            EventDraft(EventType.RUN_COMPLETED, "core", "core", {"result": "ok"}),
        ),
        status=SessionStatus.COMPLETED,
        checkpoint_kind=CheckpointKind.TERMINAL,
    )
    core.store.commit_staged(
        parent,
        run_id="parent-run-1",
        revision_id=rev,
        events=(
            EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),
            EventDraft(EventType.CHILD_SPAWNED, "core", "plugin", {"child_session_id": child_id, "label": "worker"}),
        ),
        status=SessionStatus.IDLE,
    )

    fork_root = "parent-fork"
    forked = core.store.fork_session_prefix(
        source_session_id=parent,
        new_session_id=fork_root,
        workspace=str(workspace),
        revision_id=rev,
        through_sequence=2,
        rewound_user_sequence=1,
        turn_count=1,
        expected_last_event_sequence=2,
        prepared_states=(ForkPreparedStateSpec(owner="todo", schema_version=1, revision_id=rev, payload={"schema_version": 1, "items": ["keep"]}),),
    )
    assert forked.session_id == fork_root
    assert forked.parent_session_id is None
    assert forked.root_session_id == fork_root
    assert forked.depth == 0
    assert core.store.descendant_sessions(fork_root) == ()
    assert core.store.descendant_sessions(parent)[0].session_id == child_id
    assert core.store.plugin_state("todo", "session", fork_root)[0] == {"schema_version": 1, "items": ("keep",)}


def test_prepare_fork_hooks_across_all_stateful_plugins() -> None:
    ctx = SessionForkContext(
        source_session_id="src-root",
        target_session_id="tgt-root",
        through_sequence=10,
    )

    # 1. subagents drops delegation state so forks never inherit pre-rewind children
    sub_state = {
        "schema_version": SUBAGENTS_SCHEMA_VERSION,
        "children": {"child-old": {"label": "old", "group_id": "g1", "subagent_type": None, "result_schema": None}},
        "groups": {"g1": ["child-old"]},
    }
    assert prepare_subagents_fork(sub_state, ctx) is None

    # 2. eval
    assert prepare_eval_fork({"namespaces": {"default": {"x": 7}}}, ctx) == {"namespaces": {"default": {"x": 7}}}

    # 3. goal
    goal_state = GoalState(
        goal_id="g1",
        status="active",
        objective="Deliver",
        created_at=1,
        updated_at=2,
        active_windows=(ActiveWindow(start_sequence=2, end_sequence=None),),
    ).to_dict()
    goal_forked = GoalState.from_dict(prepare_goal_fork(goal_state, ctx))
    assert goal_forked is not None
    assert goal_forked.status == "paused"
    assert goal_forked.active_windows[0].end_sequence == 10

    # 4. plan
    plan_state = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "phase": "drafting",
        "focus": None,
        "plan_uri": "local://plan.md",
        "approval_note": None,
    }
    assert prepare_plan_fork(plan_state, ctx) == plan_state

    # 5. todo
    todo_rem = {
        "attempts": 2,
        "awaiting_progress": True,
        "progress_watermark": 5,
        "mutations": 0,
        "mutation_baseline": 0,
        "cycle_run_id": "r1",
    }
    mid_rem = {
        "attempts": 1,
        "awaiting_progress": False,
        "progress_watermark": 0,
        "mutations": 1,
        "mutation_baseline": 0,
        "cycle_run_id": "r1",
    }
    todo_state = {
        "schema_version": TODO_SCHEMA_VERSION,
        "revision": 3,
        "phases": [],
        "reminders": {
            "todo": todo_rem,
            "todo_mid_run": mid_rem,
            "invocations": 4,
            "cycle_run_id": "r1",
        },
    }
    todo_forked = prepare_todo_fork(todo_state, ctx)
    assert todo_forked["revision"] == 3
    reminders = todo_forked["reminders"]
    assert isinstance(reminders, Mapping)
    assert reminders["invocations"] == 0
    assert reminders["cycle_run_id"] is None

    # 6. compaction
    pre = {
        "superseded_reads_pruned": 0,
        "cache_protected_skips": 0,
        "shaken_results": 0,
        "shaken_blocks": 0,
        "pruned_tokens_saved": 0,
        "shaken_tokens_saved": 0,
        "estimated_tokens_saved": 0,
    }
    comp_within = {
        "schema_version": COMPACTION_SCHEMA_VERSION,
        "cursor_sequence": 10,
        "last_projection": {
            "covered_from_sequence": 1,
            "covered_to_sequence": 8,
            "covered_bytes": 100,
            "dropped_bytes": 50,
            "summary_kind": "model",
            "covered_events": 4,
            "replacement_bytes": 50,
            "reason": "manual",
            "pre_prune": pre,
        },
        "cumulative": {
            "compaction_count": 1,
            "manual_count": 1,
            "threshold_count": 0,
            "covered_bytes": 100,
            "dropped_bytes": 50,
            "replacement_bytes": 50,
            "pre_prune": pre,
        },
    }
    assert prepare_compaction_fork(comp_within, ctx)["last_projection"] is not None
    comp_past = {**comp_within, "last_projection": {**comp_within["last_projection"], "covered_to_sequence": 15}}
    assert prepare_compaction_fork(comp_past, ctx)["last_projection"] is None


def test_rewind_only_advances_at_complete_ordered_batches() -> None:
    def event(seq: int, kind: EventType, **payload: object) -> StoredEvent:
        return StoredEvent("s", seq, "run", kind, "core", "core", "rev", payload)

    first = ToolCall("lookup", {"paths": ["a", "b"]}, "one")
    second = ToolCall("lookup", {"paths": ["c"]}, "two")
    turn = encode_provider_result(ProviderTurnResult(tool_calls=(first, second), done_reason="tool_calls"))
    prefix = [
        event(1, EventType.CHILD_RESERVED),
        event(2, EventType.TOOL_COMPLETED, deferred=True),
        event(3, EventType.MODEL_TURN, result=turn),
        event(4, EventType.TOOL_COMPLETED, batch_sequence=3, call=encode_tool_call(first)),
        event(5, EventType.TOOL_COMPLETED, deferred=True),
    ]
    finished = [*prefix, event(6, EventType.TOOL_INTERRUPTED, batch_sequence=3, call=encode_tool_call(second))]
    validate_prefix_batch_boundary(finished)
    with pytest.raises(ValueError, match="middle of an unfinished"):
        validate_prefix_batch_boundary(prefix)
    for bad, reason in (
        (event(6, EventType.MODEL_TURN, result=turn), "unfinished native tool batch"),
        (event(6, EventType.TOOL_COMPLETED, batch_sequence=1), "crossed batch boundary"),
        (event(6, EventType.TOOL_COMPLETED, batch_sequence=3, call=encode_tool_call(first)), "mismatched its batch call"),
    ):
        with pytest.raises(ValueError, match=reason):
            validate_prefix_batch_boundary([*prefix, bad])

    with pytest.raises(ValueError, match="must be an object"):
        validate_prefix_batch_boundary([event(1, EventType.MODEL_TURN, result=[])])


def test_rewind_preserves_source_active_work_with_reminder_rpc_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="ok")
    workspace = tmp_path / "workspace"
    replies = [
        openai_response(message={"role": "assistant", "content": "turn 1 done"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "turn 2 done"}, finish="stop"),
    ]

    with loopback_server(replies) as server:
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        sid = core.create_session("sess-rpc-plan").session_id
        assert core.run("first", session_id=sid).status == "completed"
        assert core.run("second", session_id=sid).status == "completed"

        points = core.rewind_points(sid)
        assert len(points) == 2

        proc_handle = core.plugin_runtime.processes.spawn(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            workspace=workspace,
            owner=PLUGIN_ID,
            session_id=sid,
            cwd=workspace,
            env={},
            stdin=False,
            stdout_path=tmp_path / "proc.out",
            stderr_path=tmp_path / "proc.err",
            spawn_sequence=points[1].sequence,
        )
        svc_handle = core.plugin_runtime.processes.spawn(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            workspace=workspace,
            owner=PLUGIN_ID,
            session_id=sid,
            cwd=workspace,
            env={},
            stdin=True,
            stdout_path=tmp_path / "svc.out",
            stderr_path=tmp_path / "svc.err",
            service=True,
            query_service=False,
            spawn_sequence=points[1].sequence,
        )
        proc_id = proc_handle.process_id
        svc_id = svc_handle.process_id
        try:
            # Archive/default listing still sees both background jobs and non-query services.
            assert set(core.plugin_runtime.processes.running_session_processes(sid)) == {proc_id, svc_id}
            assert core.plugin_runtime.processes.running_session_processes(sid, include_services=False) == (proc_id,)

            plan = core.rewind_plan(sid, before_sequence=points[1].sequence)
            assert plan.through_sequence == points[1].through_sequence
            assert plan.effects.source_active_processes == (proc_id,)
            assert plan.effects.has_side_effects() is True

            # Rewind must NOT cancel the source branch's running background process; it only reminds.
            receipt = core.rewind_session(sid, before_sequence=points[1].sequence)
            assert receipt.effects is not None
            assert receipt.effects.source_active_processes == (proc_id,)
            assert set(core.plugin_runtime.processes.running_session_processes(sid)) == {proc_id, svc_id}

            from voidcode._cli_render import render_session_mutation_human

            plan_text = render_session_mutation_human("rewind_plan", plan.as_payload(), color=False)
            assert "still has active work" in plan_text
            assert "0 subagent(s), 1 process(es)" in plan_text
            rewind_text = render_session_mutation_human("rewind", receipt.as_payload(), color=False)
            assert "still has active work" in rewind_text
            assert "0 subagent(s), 1 process(es)" in rewind_text
        finally:
            core.plugin_runtime.processes.cancel(proc_id, owner=PLUGIN_ID, session_id=sid)
            core.plugin_runtime.processes.cancel(svc_id, owner=PLUGIN_ID, session_id=sid)

        core.close()
        discard_core(core)

        state_dir = tmp_path / "state"
        app = create_core_app(workspace=workspace, state_dir=state_dir, bearer_token="tok")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15.0
            while not srv.started and time.monotonic() < deadline:
                time.sleep(0.02)
            with CoreRpcClient(f"http://127.0.0.1:{port}", token="tok") as rpc:
                rpc_plan = rpc.rewind_plan(sid, before_sequence=points[1].sequence)
                assert rpc_plan.through_sequence == plan.through_sequence
                assert rpc_plan.rewound_user_sequence == points[1].sequence
                rpc_fork = rpc.rewind(sid, before_sequence=points[1].sequence, new_session_id="rpc-forked-1")
                assert rpc_fork.session.forked_from_session_id == sid
                assert rpc_fork.session.forked_through_sequence == points[1].through_sequence
                rpc_rows = {row.session_id: row for row in rpc.list_sessions()}
                assert rpc_rows[sid].forked_from_session_id is None
                assert rpc_rows["rpc-forked-1"].forked_from_session_id == sid
                assert rpc_rows["rpc-forked-1"].forked_through_sequence == points[1].through_sequence
                assert rpc.get_session("rpc-forked-1").forked_from_session_id == sid
        finally:
            srv.should_exit = True
            thread.join(timeout=10.0)

        capsys.readouterr()
        assert (
            cli_main(
                [
                    "--workspace",
                    str(workspace),
                    "--state-dir",
                    str(state_dir),
                    "session",
                    "rewind",
                    sid,
                    "--before-sequence",
                    str(points[1].sequence),
                    "--plan",
                ]
            )
            == 0
        )
        cli_payload = json.loads(capsys.readouterr().out)
        assert cli_payload["through_sequence"] == points[1].through_sequence
        assert cli_payload["session_id"] == sid
        assert "forked_children" not in cli_payload["effects"]
        assert "cancelled_processes" not in cli_payload["effects"]
        assert "source_active_processes" in cli_payload["effects"]

        # Removed CLI flag is rejected visibly.
        with pytest.raises(SystemExit) as exc_info:
            cli_main(
                [
                    "--workspace",
                    str(workspace),
                    "--state-dir",
                    str(state_dir),
                    "session",
                    "rewind",
                    sid,
                    "--no-cancel-active",
                ]
            )
        assert exc_info.value.code == 2
        capsys.readouterr()

        assert cli_main(["--workspace", str(workspace), "--state-dir", str(state_dir), "session", "list"]) == 0
        sessions_payload = json.loads(capsys.readouterr().out)["sessions"]
        by_sid = {item["session_id"]: item for item in sessions_payload}
        assert "forked_from_session_id" not in by_sid[sid]
        assert by_sid["rpc-forked-1"]["forked_from_session_id"] == sid
        assert by_sid["rpc-forked-1"]["forked_through_sequence"] == points[1].through_sequence


def test_rewind_plan_separates_read_only_network_queries_from_irreversible_effects(tmp_path: Path) -> None:
    """READ+NETWORK tools report under external_reads rather than irreversible_effects."""
    from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core

    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    core = Core(
        workspace=workspace,
        state_dir=tmp_path / "state",
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=ExecutionConfig(policy=ExecutionPolicy()),
        plugins=(),
        revision_id="rev-net",
        revision_payload={},
        auto_drain=False,
    )
    try:
        sid = core.create_session("net-taxonomy").session_id
        rec = core.store.commit_staged(
            sid,
            expected_sequence=0,
            run_id="r1",
            revision_id="rev-net",
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),),
            status=SessionStatus.COMPLETED,
        )

        def _tool_event(tool_name: str, effects: tuple[ToolEffect, ...]) -> EventDraft:
            return EventDraft(
                EventType.TOOL_COMPLETED,
                "core",
                "tool",
                {
                    "call": {"tool_name": tool_name, "arguments": {}, "call_id": f"c-{tool_name}"},
                    "result": {"status": "ok", "output": "ok", "tool_name": tool_name},
                    "fact_metadata": {"effects": [eff.value for eff in effects]},
                },
            )

        core.store.commit_staged(
            sid,
            expected_sequence=rec.last_event_sequence,
            run_id="r2",
            revision_id="rev-net",
            events=(
                EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 2 network"}),
                _tool_event("web_search", (ToolEffect.READ, ToolEffect.NETWORK)),
                _tool_event("web_fetch", (ToolEffect.READ, ToolEffect.NETWORK)),
                _tool_event("mcp_write", (ToolEffect.WRITE, ToolEffect.NETWORK)),
                _tool_event("bare_net", (ToolEffect.NETWORK,)),
            ),
            status=SessionStatus.COMPLETED,
        )

        plan = core.rewind_plan(sid, before_sequence=2)
        ext_map = {(e.tool_name, e.effects): e.count for e in plan.effects.irreversible_effects}
        reads_map = {(e.tool_name, e.effects): e.count for e in plan.effects.external_reads}
        assert ext_map == {("bare_net", ("network",)): 1, ("mcp_write", ("network",)): 1}
        assert reads_map == {("web_fetch", ("network_read",)): 1, ("web_search", ("network_read",)): 1}

        receipt = core.rewind_session(sid, before_sequence=2, new_session_id="net-fork")
        assert receipt.effects is not None
        assert {(e.tool_name, e.effects): e.count for e in receipt.effects.external_reads} == reads_map
        assert {(e.tool_name, e.effects): e.count for e in receipt.effects.irreversible_effects} == ext_map

        s2 = core.create_session("read-only-net").session_id
        core.store.commit_staged(
            s2,
            expected_sequence=0,
            run_id="r-ro",
            revision_id="rev-net",
            events=(
                EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "search only"}),
                _tool_event("web_search", (ToolEffect.READ, ToolEffect.NETWORK)),
            ),
            status=SessionStatus.COMPLETED,
        )
        ro_plan = core.rewind_plan(s2, before_sequence=1)
        assert ro_plan.effects.irreversible_effects == ()
        assert [(e.tool_name, e.effects) for e in ro_plan.effects.external_reads] == [("web_search", ("network_read",))]
        assert ro_plan.effects.has_side_effects() is False
    finally:
        core.close()


def test_fork_isolates_pre_rewind_keyed_child_and_blocks_history_reads(tmp_path: Path) -> None:
    """Option B + 3A: forked parent cannot resolve, control, cancel, or read history of source branch children."""
    from voidcode.core.services import RuntimeServices

    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    core = open_core_for_test(tmp_path)
    try:
        root_rec = core.create_session("wf-root")
        root = root_rec.session_id
        rev = root_rec.active_revision_id
        core.store.commit_staged(
            root,
            expected_sequence=0,
            run_id="r1",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),),
            status=SessionStatus.COMPLETED,
        )
        c1_id = core.delegation.keyed_child_id(root, "workflows", "wf:run-1:a")  # noqa: SLF001
        core.store.create_child_session(
            c1_id,
            str(workspace),
            rev,
            parent_session_id=root,
            root_session_id=root,
            depth=1,
            birth={
                "child_session_id": c1_id,
                "parent_session_id": root,
                "root_id": "root-act-1",
                "root_action_budget": None,
                "label": "workflows:a",
                "depth": 1,
                "tool_allowlist": None,
                "notify_on_completion": False,
                "readonly": False,
                "prompt": "do a",
                "max_steps": None,
                "spawn_owner": "workflows",
                "idempotency_key": "wf:run-1:a",
                "spec_hash": "0" * 64,
            },
        )
        core.store.commit_staged(
            c1_id,
            expected_sequence=1,
            run_id="cr1",
            revision_id=rev,
            events=(
                EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "do a"}),
                EventDraft(EventType.RUN_COMPLETED, "core", "core", {"output": "clean-a"}),
            ),
            status=SessionStatus.COMPLETED,
        )
        core.store.commit_staged(
            root,
            expected_sequence=1,
            run_id="r1",
            revision_id=rev,
            events=(
                EventDraft(
                    EventType.CHILD_SPAWNED,
                    "core",
                    "plugin",
                    {
                        "child_session_id": c1_id,
                        "root_id": "root-act-1",
                        "label": "workflows:a",
                        "depth": 1,
                        "notify_on_completion": False,
                        "spawn_owner": "workflows",
                        "idempotency_key": "wf:run-1:a",
                        "spec_hash": "0" * 64,
                    },
                ),
                EventDraft(
                    EventType.CHILD_FINISHED,
                    "core",
                    "core",
                    {
                        "child_session_id": c1_id,
                        "run_id": "cr1",
                        "status": "completed",
                        "output": "clean-a",
                        "error": None,
                        "label": "workflows:a",
                    },
                ),
            ),
            status=SessionStatus.COMPLETED,
        )
        core.store.commit_staged(
            root,
            expected_sequence=3,
            run_id="r2",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 2 wrong"}),),
            status=SessionStatus.COMPLETED,
        )

        # Rewind root back before Turn 2 (sequence 4 -> through_sequence 3).
        receipt = core.rewind_session(root, before_sequence=4, new_session_id="wf-fork")
        assert receipt.through_sequence == 3

        # Fork must NOT resolve old keyed child or expose it via descendants/snapshots.
        assert core.delegation.find_keyed_child("wf-fork", "workflows", "wf:run-1:a") is None  # noqa: SLF001
        assert core.delegation.read_child_snapshot("wf-fork", c1_id) is None  # noqa: SLF001
        assert core.delegation.list_descendants("wf-fork") == ()  # noqa: SLF001

        # Source parent retains full read-only access to its own child.
        source_lease = core.plugin_runtime._open_lease(  # noqa: SLF001
            owner="workflows",
            session_id=root,
            run_id="r-src",
            invocation_id="inv-src",
            readonly=True,
            actor="plugin",
        )
        try:
            page = RuntimeServices(core.plugin_runtime, source_lease).read_child_history(c1_id)
            assert "do a" in page.text
        finally:
            core.plugin_runtime._revoke_lease(source_lease)  # noqa: SLF001

        # Fork MUST be denied read_child_history, wait_children, acknowledge_child_completion, and cancel_descendant_subtree.
        fork_lease = core.plugin_runtime._open_lease(  # noqa: SLF001
            owner="workflows",
            session_id="wf-fork",
            run_id="r-fork",
            invocation_id="inv-fork",
            readonly=False,
            actor="plugin",
        )
        try:
            fork_services = RuntimeServices(core.plugin_runtime, fork_lease)
            with pytest.raises(PermissionError, match="descendants"):
                fork_services.read_child_history(c1_id)
            with pytest.raises(PermissionError, match="pre-rewind branch"):
                fork_services.wait_children((c1_id,))
            with pytest.raises(PermissionError, match="pre-rewind branch"):
                fork_services.acknowledge_child_completion(c1_id, "cr1")
        finally:
            core.plugin_runtime._revoke_lease(fork_lease)  # noqa: SLF001

        with pytest.raises(PermissionError, match="not a descendant"):
            core.delegation.cancel_descendant_subtree("wf-fork", c1_id, expected_run_id="cr1", reason="cleanup")  # noqa: SLF001

        # Trace on the fork must omit pre-rewind source child spans even though CHILD_SPAWNED was copied.
        fork_trace = core.reports.trace("wf-fork", include_children=True)

        def _all_span_sessions(spans: tuple[object, ...]) -> set[str]:
            found: set[str] = set()
            for span in spans:
                sid = getattr(span, "session_id", None)
                cid = getattr(span, "child_session_id", None)
                if isinstance(sid, str):
                    found.add(sid)
                if isinstance(cid, str):
                    found.add(cid)
                found.update(_all_span_sessions(getattr(span, "children", ())))
            return found

        assert c1_id not in _all_span_sessions(fork_trace.spans)

        # Grandchildren on a pre-rewind branch also get the clear pre-rewind ownership error.
        gc1_id = "gc-pre-rewind"
        core.store.create_child_session(
            gc1_id,
            str(workspace),
            rev,
            parent_session_id=c1_id,
            root_session_id=root,
            depth=2,
            birth={
                "child_session_id": gc1_id,
                "parent_session_id": c1_id,
                "root_id": "root-act-1",
                "root_action_budget": None,
                "label": "grandchild",
                "depth": 2,
                "tool_allowlist": None,
                "notify_on_completion": False,
                "readonly": False,
                "prompt": "do gc",
                "max_steps": None,
            },
        )
        with pytest.raises(PermissionError, match=rf"pre-rewind branch \({root!r}\)"):
            core.send_child("wf-fork", gc1_id, "must fail with pre-rewind message")

        # Late running child on source branch is reported via source_active_children, never cancelled.
        core.store.commit_staged(
            c1_id,
            expected_sequence=core.store.session(c1_id).last_event_sequence,
            run_id="cr-active",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "keep running"}),),
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"root_id": "root-act-1", "initial_root_budget": None},
            status=SessionStatus.WAITING,
        )
        active_plan = core.rewind_plan(root, before_sequence=4)
        assert active_plan.effects.source_active_children == (c1_id,)
        hop2 = core.rewind_session(root, before_sequence=4, new_session_id="wf-fork-2")
        assert hop2.effects is not None and hop2.effects.source_active_children == (c1_id,)
        assert core.store.session(c1_id).status is SessionStatus.WAITING
    finally:
        core.close()


def test_live_child_completion_and_approval_on_source_never_wake_fork(tmp_path: Path) -> None:
    """Resolving a parked child approval and emitting CHILD_FINISHED on the source branch never wakes a fork."""
    from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
    from voidcode.config import dumps_toml
    from voidcode.sdk._client_run_models import ResumeSpec

    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        blob = json.dumps(msgs)
        if "need-approval-child" in blob and "approval-call-1" not in blob:
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "approval-call-1",
                            "type": "function",
                            "function": {"name": "shell_exec", "arguments": json.dumps({"command": "echo source-child-ok"})},
                        }
                    ],
                },
                finish="tool_calls",
            )
        return openai_response(message={"role": "assistant", "content": "finished"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        plugins = {name: {"enabled": name in {"providers", "exec"}} for name in BUNDLED_PLUGIN_IDS}
        cfg = {
            "schema_version": 1,
            "model": {"model": "endpoint/test-model"},
            "policy": {"approval_mode": "ask", "read_only": False},
            "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": plugins,
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
        core = open_core(workspace, state_dir=state_dir)
        try:
            parent_id = core.create_session("src-parent").session_id
            assert core.run("turn 1", session_id=parent_id).status == "completed"
            child_id = core.spawn_child(parent_id, "need-approval-child", notify_on_completion=True)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if core.session(child_id).status is SessionStatus.WAITING:
                    break
                time.sleep(0.02)
            assert core.session(child_id).status is SessionStatus.WAITING
            approval_events = core.store.events_by_types(child_id, (EventType.APPROVAL_REQUESTED,))
            assert approval_events
            approval_req_id = str(approval_events[-1].payload["request_id"])

            # Rewind parent while child is parked at approval gate -> fork stays completely isolated.
            plan = core.rewind_plan(parent_id, before_sequence=core.rewind_points(parent_id)[0].sequence)
            assert plan.effects.source_active_children == (child_id,)
            fork_id = core.rewind_session(parent_id, before_sequence=core.rewind_points(parent_id)[0].sequence).session.session_id
            fork_tip = core.session(fork_id).last_event_sequence

            # Approve child on source branch -> child completes and delivers CHILD_FINISHED notice to parent only.
            resumed = core.resume(child_id, ResumeSpec(approval_request_id=approval_req_id, decision="allow"))
            assert resumed.status == "completed"
            core.delegation.publish_child_terminal(  # noqa: SLF001
                parent_id,
                child_id,
                run_id=resumed.run_id,
                status="completed",
                output=resumed.output,
                error=resumed.error,
                stop_cause=resumed.stop_cause,
                label="",
                notify=True,
                deliver=True,
            )

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if core.store.events_by_types(parent_id, (EventType.CHILD_FINISHED,)) and core.store.events_by_types(
                    parent_id, (EventType.CONTINUATION_STARTED,)
                ):
                    break
                time.sleep(0.02)
            assert core.store.events_by_types(parent_id, (EventType.CHILD_FINISHED,))
            assert core.store.events_by_types(parent_id, (EventType.CONTINUATION_STARTED,))
            assert core.session(fork_id).status is SessionStatus.IDLE
            assert core.session(fork_id).last_event_sequence == fork_tip
            assert core.store.events_by_types(fork_id, (EventType.CHILD_FINISHED,)) == ()
            assert core.store.events_by_types(fork_id, (EventType.CONTINUATION_STARTED,)) == ()
            assert core.store.pending_continuations(fork_id) == ()
            assert core.store.claimed_continuations(fork_id) == ()
        finally:
            core.close()
