"""End-to-end integration test for causal subagent cascade rewind, logical identity bindings, plugins, and snapshots."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tests.fixtures.core_factory import loopback_server, register_core
from tests.fixtures.tui_stubs import StubTerminal, plain_rows
from tests.provider_loopback import openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.sdk.json_values import json_wire_object
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveUiOverlay, OverlayActionSelected


def _call(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], text: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": text, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
        usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
    )


def _write_config(workspace: Path, server_port: int) -> None:
    enabled = {"providers", "files", "exec", "subagents", "todo", "cron", "snapshots"}
    plugins: dict[str, object] = {name: {"enabled": name in enabled} for name in BUNDLED_PLUGIN_IDS}
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server_port}/v1"}},
        "plugins": plugins,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")


def _drain_tui_until(app: CoreTuiApp, predicate: Any, *, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if predicate():
            return
        time.sleep(0.01)
    app._drain_events()
    assert predicate(), "timed out waiting for TUI condition"


def _stop_tui(app: CoreTuiApp) -> None:
    app._stop_event.set()
    cancel = app._stream_cancel
    if cancel is not None:
        cancel.close()
    app._work.shutdown(join_timeout=5.0)


def _extract_task_id(messages: list[dict[str, object]]) -> str | None:
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        content = str(msg.get("content", ""))
        for line in content.splitlines():
            if "session_id:" in line or "task_id:" in line:
                continue
        if "agent://" in content:
            start = content.index("agent://") + len("agent://")
            end = start
            while end < len(content) and content[end].isalnum():
                end += 1
            if end > start:
                return content[start:end]
    return None


def test_causal_subagent_cascade_rewind_restores_context_plugins_and_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    observed_child_prompts: list[list[str]] = []

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        assert isinstance(msgs, list)
        blob = json.dumps(msgs)
        user_texts = [str(m.get("content", "")) for m in msgs if isinstance(m, dict) and m.get("role") == "user"]

        # Branch B (spawned only in mistaken turn 2)
        if any("worker-B-marker" in t for t in user_texts):
            if "call-b-write" not in blob:
                return _turn(_call("call-b-write", "write", {"path": "extra_b.txt", "content": "bogus-b\n"}))
            return _turn(text="worker B done")

        # Branch A (spawned in turn 1, misled in turn 2, corrected in turn 2')
        if any("worker-A-turn1" in t for t in user_texts):
            observed_child_prompts.append(user_texts)
            h_v1 = hashlib.sha256(b"v1-clean\n").hexdigest()
            if any("apply clean fix" in t for t in user_texts):
                # Crucial causal invariant: forked child A must NEVER see mistaken turn 2 prompt!
                assert all("WRONG-DIRECTIVE" not in t for t in user_texts)
                if "call-a-v3" not in blob:
                    return _turn(_call("call-a-v3", "write", {"path": "worker_a.txt", "content": "v3-corrected\n", "expectedHash": h_v1}))
                return _turn(text="worker A applied clean fix while keeping turn1 context")
            if any("WRONG-DIRECTIVE" in t for t in user_texts):
                if "call-a-v2" not in blob:
                    return _turn(_call("call-a-v2", "write", {"path": "worker_a.txt", "content": "v2-mistaken\n", "expectedHash": h_v1}))
                return _turn(text="worker A applied wrong edit")
            if "call-a-v1" not in blob:
                return _turn(_call("call-a-v1", "write", {"path": "worker_a.txt", "content": "v1-clean\n"}))
            return _turn(text="worker A gathered turn 1 facts")

        # Parent Turn 1
        if "parent turn 1" in blob and "parent turn 2 WRONG" not in blob and "parent turn 2 CORRECTED" not in blob:
            if "call-p1-note" not in blob:
                return _turn(_call("call-p1-note", "write", {"path": "notes.txt", "content": "turn1-parent\n"}))
            if "call-p1-todo" not in blob:
                return _turn(_call("call-p1-todo", "todo", {"op": "init", "items": ["Keep task 1"]}))
            if "call-p1-cron" not in blob:
                return _turn(_call("call-p1-cron", "cron_create", {"schedule": "every 1h", "prompt": "check health"}))
            if "call-p1-spawn-a" not in blob:
                return _turn(
                    _call(
                        "call-p1-spawn-a",
                        "task",
                        {"prompt": "worker-A-turn1: gather initial facts", "label": "worker-a", "run_in_background": False},
                    )
                )
            return _turn(text="parent turn 1 complete")

        # Parent Turn 2 (Mistaken prompt -> send wrong directive to A + spawn B + wrong todo + shell_exec)
        if "parent turn 2 WRONG" in blob:
            if "call-p2-todo" not in blob:
                return _turn(_call("call-p2-todo", "todo", {"op": "append", "phase": "Tasks", "items": ["Mistaken task 2"]}))
            if "call-p2-shell" not in blob:
                return _turn(_call("call-p2-shell", "shell_exec", {"command": "echo external-side-effect"}))
            if "call-p2-send-a" not in blob:
                logical_a = _extract_task_id(msgs)
                assert logical_a is not None
                return _turn(
                    _call(
                        "call-p2-send-a",
                        "task",
                        {
                            "operation": "send",
                            "task_id": logical_a,
                            "prompt": "WRONG-DIRECTIVE: overwrite with v2-mistaken",
                        },
                    )
                )
            if "call-p2-wait-a" not in blob:
                logical_a = _extract_task_id(msgs)
                assert logical_a is not None
                return _turn(_call("call-p2-wait-a", "task", {"operation": "output", "task_id": logical_a, "timeout": 10}))
            if "call-p2-spawn-b" not in blob:
                return _turn(
                    _call(
                        "call-p2-spawn-b",
                        "task",
                        {"prompt": "worker-B-marker: create bogus extra file", "label": "worker-b", "run_in_background": False},
                    )
                )
            return _turn(text="parent turn 2 wrong complete")

        # Parent Turn 2' on rewound fork (follow-up using preserved logical task_id!)
        if "parent turn 2 CORRECTED" in blob:
            assert "parent turn 2 WRONG" not in blob
            if "call-p2-fixed-send-a" not in blob:
                logical_a = _extract_task_id(msgs)
                assert logical_a is not None
                return _turn(
                    _call(
                        "call-p2-fixed-send-a",
                        "task",
                        {
                            "operation": "send",
                            "task_id": logical_a,
                            "prompt": "apply clean fix using turn1 context",
                        },
                    )
                )
            if "call-p2-fixed-wait-a" not in blob:
                logical_a = _extract_task_id(msgs)
                assert logical_a is not None
                return _turn(_call("call-p2-fixed-wait-a", "task", {"operation": "output", "task_id": logical_a, "timeout": 10}))
            return _turn(text="parent turn 2 corrected complete")

        return _turn(text="ok")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(workspace, server.server_port)
        core = register_core(open_core(workspace, state_dir=state_dir))
        parent_id = core.create_session("parent-main").session_id

        # Execute Turn 1 and Mistaken Turn 2
        assert core.run("parent turn 1", session_id=parent_id).status == "completed"
        assert (workspace / "notes.txt").read_text(encoding="utf-8") == "turn1-parent\n"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v1-clean\n"

        spawns_t1 = core.store.events_by_types(parent_id, (EventType.CHILD_SPAWNED,))
        assert len(spawns_t1) == 1
        logical_a = str(spawns_t1[0].payload["child_session_id"])

        assert core.run("parent turn 2 WRONG", session_id=parent_id).status == "completed"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v2-mistaken\n"
        assert (workspace / "extra_b.txt").read_text(encoding="utf-8") == "bogus-b\n"

        points = core.rewind_points(parent_id)
        assert len(points) == 2
        turn2_seq = points[1].sequence

        # Verify read-only rewind plan detects cascade child fork, pruned child B, plugin transforms, and shell_exec
        plan = core.rewind_plan(parent_id, before_sequence=turn2_seq)
        assert [c.logical_child_id for c in plan.effects.forked_children] == [logical_a]
        assert len(plan.effects.pruned_children) == 1
        assert any(e.tool_name == "shell_exec" and "execute" in e.effects for e in plan.effects.irreversible_effects)

        # Drive real TUI /rewind confirm overlay to validate unified side-effect + snapshot restore UX
        terminal: Any = StubTerminal(width=110, height=32)
        app = CoreTuiApp(CoreLocalClient(core, workspace=workspace), session_id=parent_id, terminal=terminal)
        try:
            app._execute_rewind(before_sequence=turn2_seq)
            _drain_tui_until(app, lambda: isinstance(app.active_overlay, InteractiveUiOverlay))
            preview_overlay = app.active_overlay
            assert isinstance(preview_overlay, InteractiveUiOverlay)
            safe_action = next(a for a in preview_overlay.view.actions if a.arguments.get("restore") == "safe")
            app._handle_overlay_action(preview_overlay, OverlayActionSelected(action="tui.rewind_confirm", arguments=dict(safe_action.arguments)))
            _drain_tui_until(app, lambda: app.state.session_id != parent_id)
            fork_parent_id = app.state.session_id
        finally:
            _stop_tui(app)

        # 1. Workspace files: worker_a.txt reverted to Turn 1's v1-clean, extra_b.txt deleted, notes.txt kept!
        assert (workspace / "notes.txt").read_text(encoding="utf-8") == "turn1-parent\n"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v1-clean\n"
        assert not (workspace / "extra_b.txt").exists()

        # 2. TUI stream recorded managed cascade summary lines
        committed_text = plain_rows(terminal.committed)
        assert "Cascaded child forks (1)" in committed_text
        assert "Pruned post-cut children: 1" in committed_text

        # 3. Logical child binding routes fork_parent + logical_a -> forked child A
        fork_child_a = core.store.resolve_child_binding(fork_parent_id, logical_a)
        assert fork_child_a != logical_a
        child_fork_events = core.store.events(fork_child_a)
        assert all("WRONG-DIRECTIVE" not in json.dumps(json_wire_object(ev.payload)) for ev in child_fork_events)
        assert any("worker-A-turn1" in json.dumps(json_wire_object(ev.payload)) for ev in child_fork_events)

        # 4. Source parent & source child A remain strictly immutable with Turn 2 history intact
        assert any("WRONG-DIRECTIVE" in json.dumps(json_wire_object(ev.payload)) for ev in core.store.events(logical_a))

        # 5. Restored plugin states on fork_parent: only Task 1 in todo, cron disarmed, only logical_a in subagents
        todo_state, _ = core.store.plugin_state("todo", "session", fork_parent_id)
        assert todo_state is not None
        todo_wire = json.dumps(json_wire_object(todo_state))
        assert "Mistaken task 2" not in todo_wire
        assert "Keep task 1" in todo_wire
        cron_state, _ = core.store.plugin_state("cron", "session", fork_parent_id)
        assert cron_state is not None
        schedules = cron_state["schedules"]
        assert isinstance(schedules, Mapping)
        sched = next(iter(schedules.values()))
        assert isinstance(sched, Mapping)
        assert sched["enabled"] is False
        assert sched["wakeup_id"] is None
        sub_state, _ = core.store.plugin_state("subagents", "session", fork_parent_id)
        assert sub_state is not None
        sub_children = sub_state["children"]
        assert isinstance(sub_children, Mapping)
        assert list(sub_children) == [logical_a]

        # 6. Continue work on fork_parent using OLD logical_a -> executes cleanly on fork_child_a!
        res_corrected = core.run("parent turn 2 CORRECTED", session_id=fork_parent_id)
        assert res_corrected.status == "completed"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v3-corrected\n"

        # Core delegation snapshot + logical binding resolve transparently to fork_child_a's new outcome
        snap = core._delegation.read_child_snapshot(fork_parent_id, logical_a)  # noqa: SLF001
        assert snap is not None and snap.latest_outcome is not None
        assert "clean fix" in (snap.latest_outcome.output or "")

        # 7. Multi-hop rewind from fork_parent back before Turn 2' cleanly restores v1-clean again!
        pts_hop2 = core.rewind_points(fork_parent_id)
        hop2_turn2 = next(pt for pt in pts_hop2 if pt.prompt == "parent turn 2 CORRECTED")
        hop2_receipt = core.rewind_session(fork_parent_id, before_sequence=hop2_turn2.sequence)
        assert hop2_receipt.effects is not None
        assert len(hop2_receipt.effects.forked_children) == 1
        hop2_cuts = {c.source_child_id: c.through_sequence for c in hop2_receipt.effects.forked_children}
        rev = core.command_catalog().revision_id
        restore2 = core.invoke_command(
            hop2_receipt.session.session_id,
            "snapshots.restore",
            {"source_session_id": fork_parent_id, "through_sequence": hop2_receipt.through_sequence, "child_cuts": hop2_cuts},
            expected_revision=rev,
        )
        if restore2.status == "pending_confirmation" and restore2.confirmation is not None:
            restore2 = core.confirm_action(
                hop2_receipt.session.session_id,
                restore2.confirmation.request_id,
                "allow",
                expected_revision=rev,
            )
        assert restore2.status == "ok"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v1-clean\n"
