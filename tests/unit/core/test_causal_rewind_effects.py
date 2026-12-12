"""Unit tests for v8 state history, child bindings, plugin prepare_fork hooks, and causal rewind planning."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

from tests.fixtures.core_factory import discard_core, loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.cli import main as cli_main
from voidcode.core.engine._rewind_plan import _child_causal_cut, safe_prefix_cut
from voidcode.core.events import EventType
from voidcode.core.storage.store import (
    CheckpointKind,
    EventDraft,
    ForkChildSpec,
    ForkPreparedStateSpec,
    SessionStatus,
    StagedStateUpdate,
    StoredEvent,
)
from voidcode.plugins.compaction import SCHEMA_VERSION as COMPACTION_SCHEMA_VERSION
from voidcode.plugins.compaction.compaction_plugin import prepare_compaction_fork
from voidcode.plugins.cron import SCHEMA_VERSION as CRON_SCHEMA_VERSION
from voidcode.plugins.cron.lifecycle import prepare_cron_fork
from voidcode.plugins.eval import prepare_eval_fork
from voidcode.plugins.goal.lifecycle import prepare_goal_fork
from voidcode.plugins.goal.state import ActiveWindow, GoalState
from voidcode.plugins.plan.plan_plugin import SCHEMA_VERSION as PLAN_SCHEMA_VERSION
from voidcode.plugins.plan.plan_plugin import prepare_plan_fork
from voidcode.plugins.subagents.constants import SCHEMA_VERSION as SUBAGENTS_SCHEMA_VERSION
from voidcode.plugins.subagents.lifecycle import prepare_subagents_fork
from voidcode.plugins.todo import SCHEMA_VERSION as TODO_SCHEMA_VERSION
from voidcode.plugins.todo.context import prepare_todo_fork
from voidcode.plugins.workflows.lifecycle import prepare_workflows_fork
from voidcode.plugins.workflows.state import WorkflowNode, WorkflowRun, WorkflowState
from voidcode.private_snapshots import FilePrivateSnapshotStore
from voidcode.projections.trace import TraceProjector
from voidcode.projections.usage import UsageProjector
from voidcode.sdk.codec import encode_provider_result
from voidcode.sdk.plugin import ForkChildContext, SessionForkContext
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.tools import ToolCall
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

    # Seq 1: save version 1 of state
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
    # Seq 2..3: update to version 2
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

    # History triggers forbid UPDATE or DELETE
    for sql in (
        "UPDATE session_state_history SET payload_json = '{}' WHERE session_id = ?",
        "DELETE FROM session_state_history WHERE session_id = ?",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            core.store._connection.execute(sql, (sid,))  # noqa: SLF001


def test_fork_session_tree_records_child_bindings_and_prepared_states(tmp_path: Path) -> None:
    core, workspace = _setup_core(tmp_path)
    rev = core.command_catalog().revision_id
    parent = core.create_session("parent-orig").session_id
    child_logical = "child-logical-1"
    child_rec = core.store.create_child_session(
        child_logical,
        str(workspace),
        rev,
        parent_session_id=parent,
        root_session_id=parent,
        depth=1,
        birth={"root_id": "root-act-1", "label": "worker"},
    )
    child_rec = core.store.commit_staged(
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
            EventDraft(EventType.CHILD_SPAWNED, "core", "plugin", {"child_session_id": child_logical, "label": "worker"}),
        ),
        status=SessionStatus.IDLE,
    )

    fork_root = "parent-fork"
    fork_child = "child-physical-fork"
    forked = core.store.fork_session_tree(
        source_session_id=parent,
        new_session_id=fork_root,
        workspace=str(workspace),
        revision_id=rev,
        through_sequence=2,
        rewound_user_sequence=1,
        turn_count=1,
        expected_last_event_sequence=2,
        root_prepared_states=(
            ForkPreparedStateSpec(owner="todo", schema_version=1, revision_id=rev, payload={"schema_version": 1, "items": ["keep"]}),
        ),
        children=(
            ForkChildSpec(
                logical_child_id=child_logical,
                physical_child_id=fork_child,
                source_child_id=child_logical,
                parent_session_id=fork_root,
                root_session_id=fork_root,
                depth=1,
                through_sequence=child_rec.last_event_sequence,
                turn_count=1,
                status=SessionStatus.COMPLETED,
                expected_last_event_sequence=child_rec.last_event_sequence,
                last_run_id="spawn-run",
                prepared_states=(),
            ),
        ),
    )
    assert forked.session_id == fork_root
    assert core.store.resolve_child_binding(parent, child_logical) == child_logical
    assert core.store.resolve_child_binding(fork_root, child_logical) == fork_child
    assert core.store.logical_child_id(fork_root, fork_child) == child_logical
    assert core.store.resolve_descendant_binding(fork_root, child_logical) == (fork_root, fork_child)
    assert core.store.plugin_state("todo", "session", fork_root)[0] == {"schema_version": 1, "items": ("keep",)}


def test_prepare_fork_hooks_across_all_stateful_plugins() -> None:
    ctx = SessionForkContext(
        source_session_id="src-root",
        target_session_id="tgt-root",
        through_sequence=10,
        forked_children={
            "child-keep": ForkChildContext(
                logical_child_id="child-keep",
                physical_child_id="fork-child-keep",
                source_child_id="child-keep",
                through_sequence=4,
            )
        },
        is_child=False,
    )

    # 1. subagents
    sub_state = {
        "schema_version": SUBAGENTS_SCHEMA_VERSION,
        "children": {
            "child-keep": {"label": "keep", "group_id": "g1", "subagent_type": None, "result_schema": None},
            "child-drop": {"label": "drop", "group_id": "g1", "subagent_type": None, "result_schema": None},
            "child-drop2": {"label": "drop2", "group_id": "g2", "subagent_type": None, "result_schema": None},
        },
        "groups": {"g1": ["child-keep", "child-drop"], "g2": ["child-drop2"]},
    }
    sub_forked = prepare_subagents_fork(sub_state, ctx)
    sub_children = sub_forked["children"]
    assert isinstance(sub_children, Mapping)
    assert list(sub_children) == ["child-keep"]
    assert sub_forked["groups"] == {"g1": ["child-keep"]}

    # 2. cron
    cron_state = {
        "schema_version": CRON_SCHEMA_VERSION,
        "last_finished_sequence": 5,
        "schedules": {
            "s1": {
                "schedule_text": "every 5m",
                "kind": "every",
                "prompt": "ping",
                "enabled": True,
                "expires_at": 9999999999,
                "wakeup_id": "wk-99",
                "next_fire_at": 123456,
                "pending": None,
            }
        },
    }
    cron_forked = prepare_cron_fork(cron_state, ctx)
    schedules = cron_forked["schedules"]
    assert isinstance(schedules, Mapping)
    s1 = schedules["s1"]
    assert isinstance(s1, Mapping)
    assert s1["enabled"] is False
    assert s1["wakeup_id"] is None

    # 3. eval
    eval_forked = prepare_eval_fork({"namespaces": {"default": {"x": 7}}}, ctx)
    assert eval_forked == {"namespaces": {"default": {"x": 7}}}

    # 4. goal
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

    # 5. plan
    plan_state = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "phase": "drafting",
        "focus": None,
        "goal": "Draft",
        "steps": ["step 1"],
        "files": ["a.py"],
        "checks": ["pytest"],
        "open_questions": [],
        "approval_note": None,
    }
    assert prepare_plan_fork(plan_state, ctx) == plan_state

    # 6. todo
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
            "cursor_sequence": 9,
            "cycle_run_id": "r1",
        },
    }
    todo_forked = prepare_todo_fork(todo_state, ctx)
    assert todo_forked["revision"] == 3
    reminders = todo_forked["reminders"]
    assert isinstance(reminders, Mapping)
    assert reminders["invocations"] == 0
    assert reminders["cycle_run_id"] is None

    # 7. compaction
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

    # 8. workflows
    wf_run_active = WorkflowRun(
        run_id="wf-1",
        session_id="src-root",
        workflow="w",
        source_path="w.py",
        source_sha256="a" * 64,
        task="t",
        input_sha256="b" * 64,
        status="running",
        nodes=(WorkflowNode(key="n1", status="running"),),
    )
    wf_run_done = WorkflowRun(
        run_id="wf-2",
        session_id="src-root",
        workflow="w",
        source_path="w.py",
        source_sha256="a" * 64,
        task="t",
        input_sha256="b" * 64,
        status="completed",
    )
    wf_state = WorkflowState(MappingProxyType({"wf-1": wf_run_active, "wf-2": wf_run_done})).to_payload()
    wf_forked = WorkflowState.from_payload(prepare_workflows_fork(wf_state, ctx))
    assert wf_forked.runs["wf-1"].status == "parked"
    assert wf_forked.runs["wf-2"].status == "completed"


def test_child_causal_cut_and_safe_prefix_cut() -> None:
    def _ev(seq: int, et: EventType, payload: Mapping[str, object] | None = None) -> StoredEvent:
        return StoredEvent("child-1", seq, "run", et, "core", "core", "rev-1", payload or {})

    stop_turn: dict[str, object] = {"result": encode_provider_result(ProviderTurnResult(output="ok", done_reason="completed"))}
    batch_turn: dict[str, object] = {
        "result": encode_provider_result(
            ProviderTurnResult(
                tool_calls=(ToolCall(tool_name="echo", arguments={}, tool_call_id="c1"),),
                done_reason="tool_calls",
            )
        )
    }
    events = [
        _ev(1, EventType.CHILD_RESERVED),
        _ev(2, EventType.USER_MESSAGE),
        _ev(3, EventType.MODEL_TURN, stop_turn),
        _ev(4, EventType.RUN_COMPLETED),
        _ev(
            5,
            EventType.CONTINUATION_STARTED,
            {"payload": {"kind": "child_followup", "origin_parent_sequence": 14}},
        ),
        _ev(6, EventType.MODEL_TURN, stop_turn),
        _ev(7, EventType.RUN_COMPLETED),
    ]
    assert _child_causal_cut(events, parent_cut_sequence=10) == 4
    assert _child_causal_cut(events, parent_cut_sequence=20) == 7
    assert safe_prefix_cut(events, 4, minimum=1) == 4

    # Safe prefix cut retreats before an incomplete tool batch
    incomplete_batch_events = [
        _ev(1, EventType.USER_MESSAGE),
        _ev(2, EventType.MODEL_TURN, batch_turn),
        _ev(3, EventType.TOOL_INTENT),
    ]
    assert safe_prefix_cut(incomplete_batch_events, 3, minimum=0) == 1


def test_rewind_plan_cancel_active_guard_rpc_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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

        # Spawn a real background process launched in turn 2 (> points[1].through_sequence)
        import socket
        import sys
        import threading
        import time

        import uvicorn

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
        proc_id = proc_handle.process_id
        try:
            plan = core.rewind_plan(sid, before_sequence=points[1].sequence)
            assert plan.through_sequence == points[1].through_sequence
            assert plan.effects.cancelled_processes == (proc_id,)

            with pytest.raises(ValueError, match="cancel_active=True"):
                core.rewind_session(sid, before_sequence=points[1].sequence, cancel_active=False)

            # Commit with cancel_active=True -> auto-cancels live process
            receipt = core.rewind_session(sid, before_sequence=points[1].sequence, cancel_active=True)
            assert receipt.effects is not None
            assert receipt.effects.cancelled_processes == (proc_id,)
            assert core.plugin_runtime.processes.running_session_processes(sid) == ()
        finally:
            core.plugin_runtime.processes.cancel(proc_id, owner=PLUGIN_ID, session_id=sid)

        core.close()
        discard_core(core)

        # Verify RPC method session.rewind_plan over create_core_app + CoreRpcClient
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

        # CLI --plan prints JSON matching rewind_plan and sessions includes derived lineage
        capsys.readouterr()
        assert (
            cli_main(
                [
                    "--workspace",
                    str(workspace),
                    "--state-dir",
                    str(state_dir),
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

        capsys.readouterr()
        assert cli_main(["--workspace", str(workspace), "--state-dir", str(state_dir), "sessions"]) == 0
        sessions_payload = json.loads(capsys.readouterr().out)["sessions"]
        by_sid = {item["session_id"]: item for item in sessions_payload}
        assert "forked_from_session_id" not in by_sid[sid]
        assert by_sid["rpc-forked-1"]["forked_from_session_id"] == sid
        assert by_sid["rpc-forked-1"]["forked_through_sequence"] == points[1].through_sequence


def test_plugin_inspect_and_settle_fork_effects_lifecycle_and_contracts(tmp_path: Path) -> None:
    """Core invokes inspect_fork_effects read-only, settle_fork_effects post-commit, and validates contracts."""
    from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core
    from voidcode.core.plugins import PluginRuntime
    from voidcode.core.plugins._contracts import PluginSource

    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    state_dir = (tmp_path / "state").resolve()
    db_path = state_dir / "voidcode.db"
    log_path = tmp_path / "hook_calls.jsonl"

    hook_pkg = tmp_path / "hook_plugin"
    hook_pkg.mkdir()
    (hook_pkg / "__init__.py").write_text(
        f"""
from __future__ import annotations
import json
import sqlite3
from pathlib import Path
from voidcode.sdk._client_rewind_models import IrreversibleEffectSummary
from voidcode.sdk.plugin import Plugin, SessionForkContext

LOG_PATH = Path({str(log_path)!r})
DB_PATH = Path({str(db_path)!r})

def _append(entry: dict[str, object]) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def _fork_committed(target_sid: str) -> bool:
    if not DB_PATH.exists():
        return False
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (target_sid,)).fetchone()
        return row is not None
    finally:
        conn.close()

def _inspect(ctx: SessionForkContext) -> tuple[IrreversibleEffectSummary, ...]:
    _append({{"kind": "inspect", "target": ctx.target_session_id, "ws": str(ctx.workspace), "committed": _fork_committed(ctx.target_session_id)}})
    return (IrreversibleEffectSummary(session_id="ext-child", tool_name="fixture.res", effects=("preserved_resource",), count=1),)

def _settle(ctx: SessionForkContext) -> tuple[IrreversibleEffectSummary, ...]:
    _append({{"kind": "settle", "target": ctx.target_session_id, "ws": str(ctx.workspace), "committed": _fork_committed(ctx.target_session_id)}})
    return (
        IrreversibleEffectSummary(session_id="ext-child", tool_name="fixture.res", effects=("preserved_resource",), count=1),
        IrreversibleEffectSummary(session_id="ext-child", tool_name="fixture.res", effects=("post_commit_note",), count=1),
    )

def create_plugin(_config=None):
    return Plugin(inspect_fork_effects=_inspect, settle_fork_effects=_settle)
""",
        encoding="utf-8",
    )

    core = Core(
        workspace=workspace,
        state_dir=state_dir,
        private_snapshot_store=FilePrivateSnapshotStore(state_dir),
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=ExecutionConfig(policy=ExecutionPolicy()),
        plugins=(PluginSource(root=hook_pkg, plugin_id="fork-hooks-fixture", config={}),),
        revision_id="rev-hooks",
        revision_payload={},
        auto_drain=False,
    )
    try:
        s = core.create_session("hook-src")
        core.store.commit_staged(
            s.session_id,
            expected_sequence=0,
            run_id="r1",
            revision_id=s.active_revision_id,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),),
            status=SessionStatus.COMPLETED,
        )
        plan = core.rewind_plan(s.session_id, before_sequence=1)
        assert any(eff.effects == ("preserved_resource",) and eff.count == 1 for eff in plan.effects.irreversible_effects)

        receipt = core.rewind_session(s.session_id, before_sequence=1, new_session_id="hook-dst")
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]
        assert [rec["kind"] for rec in records] == ["inspect", "inspect", "settle"]
        assert records[0]["committed"] is False
        assert records[-1]["kind"] == "settle"
        assert records[-1]["target"] == "hook-dst"
        assert records[-1]["ws"] == str(workspace)
        assert records[-1]["committed"] is True  # settle_fork_effects runs AFTER fork_session_tree commits!
        assert receipt.effects is not None
        effects_map = {(e.tool_name, e.effects): e.count for e in receipt.effects.irreversible_effects}
        assert effects_map[("fixture.res", ("preserved_resource",))] == 1
        assert effects_map[("fixture.res", ("post_commit_note",))] == 1
    finally:
        core.close()

    # Contract validation: wrong arity or invalid return item fails visibly.
    bad_arity_pkg = tmp_path / "bad_arity_pkg"
    bad_arity_pkg.mkdir()
    (bad_arity_pkg / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\ndef create_plugin(_config=None):\n    return Plugin(inspect_fork_effects=lambda: ())\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="arity"):
        PluginRuntime(
            (PluginSource(root=bad_arity_pkg, plugin_id="bad-arity", config={}),),
            workspace=workspace,
            revision_id="rev-bad-arity",
        )

    bad_return_pkg = tmp_path / "bad_return_pkg"
    bad_return_pkg.mkdir()
    (bad_return_pkg / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\ndef create_plugin(_config=None):\n    return Plugin(inspect_fork_effects=lambda _ctx: ['bogus'])\n",
        encoding="utf-8",
    )
    with PluginRuntime(
        (PluginSource(root=bad_return_pkg, plugin_id="bad-return", config={}),),
        workspace=workspace,
        revision_id="rev-bad-ret",
    ) as bad_rt:
        with pytest.raises(RuntimeError, match="invalid summary item"):
            bad_rt.inspect_fork_effects(SessionForkContext("a", "b", 0))


def test_rewind_plan_separates_read_only_network_queries_from_irreversible_effects(tmp_path: Path) -> None:
    """READ+NETWORK tools report under external_reads rather than irreversible_effects."""
    from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core
    from voidcode.sdk.tools import ToolEffect

    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    core = Core(
        workspace=workspace,
        state_dir=tmp_path / "state",
        private_snapshot_store=FilePrivateSnapshotStore(tmp_path / "state"),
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
        # Turn 1 baseline user prompt
        rec = core.store.commit_staged(
            sid,
            expected_sequence=0,
            run_id="r1",
            revision_id="rev-net",
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 1"}),),
            status=SessionStatus.COMPLETED,
        )

        # Turn 2 contains: web_search (READ+NETWORK), web_fetch (READ+NETWORK),
        # mutating mcp_tool (WRITE+NETWORK), and bare_net (NETWORK without READ).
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

        # Before Turn 2: web_search & web_fetch live in external_reads; mcp_write & bare_net in irreversible_effects.
        plan = core.rewind_plan(sid, before_sequence=2)
        ext_map = {(e.tool_name, e.effects): e.count for e in plan.effects.irreversible_effects}
        reads_map = {(e.tool_name, e.effects): e.count for e in plan.effects.external_reads}
        assert ext_map == {("bare_net", ("network",)): 1, ("mcp_write", ("network",)): 1}
        assert reads_map == {("web_fetch", ("network_read",)): 1, ("web_search", ("network_read",)): 1}

        receipt = core.rewind_session(sid, before_sequence=2, new_session_id="net-fork")
        assert receipt.effects is not None
        assert {(e.tool_name, e.effects): e.count for e in receipt.effects.external_reads} == reads_map
        assert {(e.tool_name, e.effects): e.count for e in receipt.effects.irreversible_effects} == ext_map

        # Separate session with ONLY web_search -> has_side_effects() stays False!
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


def test_delegation_keyed_child_and_subtree_cancel_resolve_across_causal_fork(tmp_path: Path) -> None:
    """find_keyed_child and cancel_descendant_subtree work through session_child_bindings after fork."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    core = open_core_for_test(tmp_path)
    try:
        root_rec = core.create_session("wf-root")
        root = root_rec.session_id
        rev = root_rec.active_revision_id
        # Turn 1: keyed child `c1` spawned & completed under `root`.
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
        # Mistaken Turn 2: parent sends wrong follow-up to c1 (at seq 3 -> child sees origin_parent_sequence=3).
        core.store.commit_staged(
            root,
            expected_sequence=3,
            run_id="r2",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn 2 wrong"}),),
            status=SessionStatus.COMPLETED,
        )
        core.store.commit_staged(
            c1_id,
            expected_sequence=3,
            run_id="cr2",
            revision_id=rev,
            events=(
                EventDraft(
                    EventType.CONTINUATION_STARTED,
                    "core",
                    "core",
                    {
                        "continuation_id": "cont-bad",
                        "owner": "core.child_message",
                        "payload": {"kind": "child_followup", "origin_parent_sequence": 4},
                    },
                ),
                EventDraft(EventType.USER_MESSAGE, "core", "user", {"content": "wrong instruction"}),
                EventDraft(EventType.RUN_COMPLETED, "core", "core", {"output": "corrupted-a"}),
            ),
            status=SessionStatus.COMPLETED,
        )

        # Rewind root back before Turn 2 (sequence 4 -> through_sequence 3).
        receipt = core.rewind_session(root, before_sequence=4, new_session_id="wf-fork")
        assert receipt.through_sequence == 3
        assert receipt.effects is not None
        assert len(receipt.effects.forked_children) == 1
        fork_child_id = receipt.effects.forked_children[0].physical_child_id
        assert fork_child_id != c1_id

        # Keyed lookup on the forked parent must resolve to the preserved logical child id!
        found = core.delegation.find_keyed_child("wf-fork", "workflows", "wf:run-1:a")  # noqa: SLF001
        assert found == c1_id
        # Reading child snapshot resolves cleanly to fork_child_id's pre-cut output (never corrupted Turn 2).
        snap = core.delegation.read_child_snapshot("wf-fork", c1_id)  # noqa: SLF001
        assert snap is not None and snap.latest_outcome is not None
        assert snap.latest_outcome.output == "clean-a"

        # RuntimeServices wait_children + acknowledge_child_completion also resolve c1_id on wf-fork!
        from voidcode.core.services import RuntimeServices

        lease = core.plugin_runtime._open_lease(  # noqa: SLF001
            owner="workflows",
            session_id="wf-fork",
            run_id="r-fork",
            invocation_id="inv-fork",
            readonly=False,
            actor="plugin",
        )
        try:
            fork_services = RuntimeServices(core.plugin_runtime, lease)
            waited = fork_services.wait_children((c1_id,))
            assert len(waited) == 1 and waited[0].child_session_id == c1_id and waited[0].output == "clean-a"
            fork_services.acknowledge_child_completion(c1_id, "cr1")
        finally:
            core.plugin_runtime._revoke_lease(lease)  # noqa: SLF001

        # Subtree cancellation using the logical child id must cancel fork_child_id rather than raising PermissionError!
        core.store.commit_staged(
            fork_child_id,
            expected_sequence=core.store.session(fork_child_id).last_event_sequence,
            run_id="cr-waiting",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "re-run"}),),
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"root_id": "root-act-1", "initial_root_budget": None},
            status=SessionStatus.WAITING,
        )
        sub_receipt = core.delegation.cancel_descendant_subtree(  # noqa: SLF001
            "wf-fork",
            c1_id,
            expected_run_id="cr-waiting",
            reason="workflow cleanup",
        )
        assert fork_child_id in sub_receipt.cancelled
        assert core.store.session(fork_child_id).status is SessionStatus.INTERRUPTED
    finally:
        core.close()
