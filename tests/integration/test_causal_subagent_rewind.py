"""End-to-end integration test for Option B root-only rewind with strict subagent isolation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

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
    enabled = {"providers", "files", "exec", "subagents", "todo", "snapshots"}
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
        if "agent://" in content:
            start = content.index("agent://") + len("agent://")
            end = start
            while end < len(content) and content[end].isalnum():
                end += 1
            if end > start:
                return content[start:end]
    return None


def test_root_only_rewind_isolates_old_subagents_and_keeps_source_immutable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        assert isinstance(msgs, list)
        blob = json.dumps(msgs)
        user_texts = [str(m.get("content", "")) for m in msgs if isinstance(m, dict) and m.get("role") == "user"]

        if any("worker-B-marker" in t for t in user_texts):
            if "call-b-write" not in blob:
                return _turn(_call("call-b-write", "write", {"path": "extra_b.txt", "content": "bogus-b\n"}))
            return _turn(text="worker B done")

        if any("worker-A-turn1" in t for t in user_texts):
            if any("WRONG-DIRECTIVE" in t for t in user_texts):
                if "call-a-v2" not in blob:
                    return _turn(_call("call-a-v2", "write", {"path": "worker_a.txt", "content": "v2-mistaken\n"}))
                return _turn(text="worker A applied wrong edit")
            if "call-a-v1" not in blob:
                return _turn(_call("call-a-v1", "write", {"path": "worker_a.txt", "content": "v1-clean\n"}))
            return _turn(text="worker A gathered turn 1 facts")

        if any("worker-A-replacement" in t for t in user_texts):
            if "call-a-repl" not in blob:
                return _turn(_call("call-a-repl", "write", {"path": "worker_a.txt", "content": "v3-fresh\n"}))
            return _turn(text="fresh child completed")

        if "parent turn 1" in blob and "parent turn 2 WRONG" not in blob and "parent turn 2 CORRECTED" not in blob:
            if "call-p1-note" not in blob:
                return _turn(_call("call-p1-note", "write", {"path": "notes.txt", "content": "turn1-parent\n"}))
            if "call-p1-todo" not in blob:
                return _turn(_call("call-p1-todo", "todo", {"op": "init", "items": ["Keep task 1"]}))
            if "call-p1-spawn-a" not in blob:
                return _turn(
                    _call(
                        "call-p1-spawn-a",
                        "task",
                        {"prompt": "worker-A-turn1: gather initial facts", "label": "worker-a", "run_in_background": False},
                    )
                )
            return _turn(text="parent turn 1 complete")

        if "parent turn 2 WRONG" in blob:
            if "call-p2-note" not in blob:
                return _turn(_call("call-p2-note", "write", {"path": "notes.txt", "content": "turn2-parent\n"}))
            if "call-p2-todo" not in blob:
                return _turn(_call("call-p2-todo", "todo", {"op": "append", "phase": "Tasks", "items": ["Mistaken task 2"]}))
            if "call-p2-shell" not in blob:
                return _turn(_call("call-p2-shell", "shell_exec", {"command": "echo external-side-effect"}))
            if "call-p2-send-a" not in blob:
                old_a = _extract_task_id(msgs)
                assert old_a is not None
                return _turn(
                    _call(
                        "call-p2-send-a",
                        "task",
                        {"operation": "send", "task_id": old_a, "prompt": "WRONG-DIRECTIVE: overwrite with v2-mistaken"},
                    )
                )
            if "call-p2-wait-a" not in blob:
                old_a = _extract_task_id(msgs)
                assert old_a is not None
                return _turn(_call("call-p2-wait-a", "task", {"operation": "output", "task_id": old_a, "timeout_seconds": 10}))
            if "call-p2-spawn-b" not in blob:
                return _turn(
                    _call(
                        "call-p2-spawn-b",
                        "task",
                        {"prompt": "worker-B-marker: create bogus extra file", "label": "worker-b", "run_in_background": False},
                    )
                )
            return _turn(text="parent turn 2 wrong complete")

        if "parent turn 2 CORRECTED" in blob:
            assert "parent turn 2 WRONG" not in blob
            if "call-p2-spawn-repl" not in blob:
                return _turn(
                    _call(
                        "call-p2-spawn-repl",
                        "task",
                        {"prompt": "worker-A-replacement: apply fresh fix", "label": "worker-a-fresh", "run_in_background": False},
                    )
                )
            return _turn(text="parent turn 2 corrected complete")

        return _turn(text="ok")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(workspace, server.server_port)
        core = register_core(open_core(workspace, state_dir=state_dir))
        parent_id = core.create_session("parent-main").session_id

        assert core.run("parent turn 1", session_id=parent_id).status == "completed"
        assert (workspace / "notes.txt").read_text(encoding="utf-8") == "turn1-parent\n"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v1-clean\n"

        spawns_t1 = core.store.events_by_types(parent_id, (EventType.CHILD_SPAWNED,))
        assert len(spawns_t1) == 1
        old_child_a = str(spawns_t1[0].payload["child_session_id"])

        assert core.run("parent turn 2 WRONG", session_id=parent_id).status == "completed"
        assert (workspace / "notes.txt").read_text(encoding="utf-8") == "turn2-parent\n"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v2-mistaken\n"
        assert (workspace / "extra_b.txt").read_text(encoding="utf-8") == "bogus-b\n"

        points = core.rewind_points(parent_id)
        assert len(points) == 2
        turn2_seq = points[1].sequence

        plan = core.rewind_plan(parent_id, before_sequence=turn2_seq)
        assert any(e.tool_name == "shell_exec" and "execute" in e.effects for e in plan.effects.irreversible_effects)
        assert not hasattr(plan.effects, "forked_children")

        # TUI /rewind safe restore undoes parent-tracked notes.txt; subagent files remain outside snapshot boundary (1B).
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

        assert (workspace / "notes.txt").read_text(encoding="utf-8") == "turn1-parent\n"
        # Subagent writes are outside the tracked snapshot boundary (1B).
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v2-mistaken\n"
        assert (workspace / "extra_b.txt").read_text(encoding="utf-8") == "bogus-b\n"

        committed_text = plain_rows(terminal.committed)
        assert "Cascaded child forks" not in committed_text
        assert "Pruned post-cut children" not in committed_text

        # Source parent & source child A remain strictly immutable with Turn 2 history intact.
        assert any("WRONG-DIRECTIVE" in json.dumps(json_wire_object(ev.payload)) for ev in core.store.events(old_child_a))

        # Todo state is restored to Turn 1; subagents state is omitted cleanly on the fork.
        todo_state, _ = core.store.plugin_state("todo", "session", fork_parent_id)
        assert todo_state is not None
        todo_wire = json.dumps(json_wire_object(todo_state))
        assert "Mistaken task 2" not in todo_wire
        assert "Keep task 1" in todo_wire
        sub_state, _ = core.store.plugin_state("subagents", "session", fork_parent_id)
        assert sub_state is None

        # Pre-rewind child is completely isolated from fork_parent_id.
        assert core.delegation.list_descendants(fork_parent_id) == ()  # noqa: SLF001
        assert core.delegation.read_child_snapshot(fork_parent_id, old_child_a) is None  # noqa: SLF001
        with pytest.raises(PermissionError, match="pre-rewind branch"):
            core.send_child(fork_parent_id, old_child_a, "must be rejected")

        # Fork spawns a fresh child cleanly without touching old_child_a.
        res_corrected = core.run("parent turn 2 CORRECTED", session_id=fork_parent_id)
        assert res_corrected.status == "completed"
        assert (workspace / "worker_a.txt").read_text(encoding="utf-8") == "v3-fresh\n"
        fork_desc = core.delegation.list_descendants(fork_parent_id)  # noqa: SLF001
        assert len(fork_desc) == 1
        assert fork_desc[0].session_id != old_child_a
