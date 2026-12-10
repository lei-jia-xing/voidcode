"""Real-Core integration tests for isolated child git worktrees and parent merge."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server, register_core
from tests.fixtures.narrowing import as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core

_SUBAGENTS_ROOT = Path(__file__).resolve().parents[2] / "src" / "voidcode" / "plugins" / "subagents"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_workspace_git(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    _git(workspace, "init")
    _git(workspace, "config", "user.name", "Test User")
    _git(workspace, "config", "user.email", "test@example.com")
    (workspace / "shared.txt").write_text("head-1\nhead-2\nhead-3\nhead-4\n", encoding="utf-8")
    _git(workspace, "add", "shared.txt")
    _git(workspace, "commit", "-m", "init")


def _open_subagents_git_core(tmp_path: Path, server: OpenAILoopbackServer) -> tuple[Core, Path]:
    workspace = tmp_path / "workspace"
    _init_workspace_git(workspace)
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
            **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
            "providers": {"enabled": True},
            "files": {"enabled": True},
            "subagents": {"path": str(_SUBAGENTS_ROOT), "enabled": True},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
    _git(workspace, "add", "voidcode.toml")
    _git(workspace, "commit", "-m", "config")
    return register_core(open_core(workspace, state_dir=state_dir)), workspace


def _call(call_id: str, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(dict(arguments))}}


def _assistant_calls(*calls: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": None, "tool_calls": list(calls)},
        finish="tool_calls",
    )


def _assistant_text(text: str) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": text}, finish="stop")


def _first_role_text(messages: object, role: str) -> str:
    if not isinstance(messages, list):
        return ""
    for msg in messages:
        if isinstance(msg, Mapping) and msg.get("role") == role:
            return str(msg.get("content") or "")
    return ""


def _tool_result_text(messages: object, call_id: str) -> str | None:
    if not isinstance(messages, list):
        return None
    for msg in messages:
        if isinstance(msg, Mapping) and msg.get("role") == "tool" and msg.get("tool_call_id") == call_id:
            return str(msg.get("content") or "")
    return None


def test_task_batch_isolate_merges_parallel_child_edits_and_rejects_readonly_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    seen_wait_outputs: list[str] = []
    seen_child_results: list[str] = []
    seen_ro_errors: list[str] = []

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object] | None:
        msgs = payload.get("messages")
        assert isinstance(msgs, list)
        user_msg = _first_role_text(msgs, "user")
        if "Implement isolated files" in user_msg:
            if (wait2 := _tool_result_text(msgs, "parent-wait-2")) is not None:
                seen_wait_outputs.append(wait2)
                return _assistant_text("Merged all worktrees.")
            if (wait1 := _tool_result_text(msgs, "parent-wait-1")) is not None:
                seen_wait_outputs.append(wait1)
                if "0 current child run(s) remain pending" not in wait1:
                    return _assistant_calls(_call("parent-wait-2", "wait", {}))
                return _assistant_text("Merged both worktrees.")
            if (ro_out := _tool_result_text(msgs, "parent-ro-bad")) is not None:
                seen_ro_errors.append(ro_out)
                return _assistant_calls(_call("parent-wait-1", "wait", {}))
            if _tool_result_text(msgs, "parent-batch") is not None:
                return _assistant_calls(
                    _call(
                        "parent-ro-bad",
                        "task",
                        {"prompt": "Inspect", "subagent_type": "review", "isolate": True},
                    )
                )
            return _assistant_calls(
                _call(
                    "parent-batch",
                    "task_batch",
                    {
                        "tasks": [
                            {"label": "alpha", "prompt": "Child Alpha work", "isolate": True},
                            {"label": "beta", "prompt": "Child Beta work", "isolate": True},
                        ]
                    },
                )
            )
        if "Child Alpha work" in user_msg:
            if (c1 := _tool_result_text(msgs, "c1-write")) is not None:
                seen_child_results.append(f"C1={c1}")
                return _assistant_text("Alpha wrote alpha.txt")
            return _assistant_calls(_call("c1-write", "write", {"path": "alpha.txt", "content": "from alpha\n"}))
        if "Child Beta work" in user_msg:
            if (c2 := _tool_result_text(msgs, "c2-write")) is not None:
                seen_child_results.append(f"C2={c2}")
                return _assistant_text("Beta wrote beta.txt")
            return _assistant_calls(_call("c2-write", "write", {"path": "beta.txt", "content": "from beta\n"}))
        return None

    with loopback_server() as server:
        server.before_reply = _route
        core, workspace = _open_subagents_git_core(tmp_path, server)
        session = core.create_session("parent-wt-batch")
        result = core.run("Implement isolated files", session_id=session.session_id, max_steps=8)

        assert result.status == "completed", result.error
        assert any("merged cleanly" in out for out in seen_wait_outputs), (seen_wait_outputs, seen_child_results)
        assert (workspace / "alpha.txt").is_file() and (workspace / "beta.txt").is_file(), (
            sorted(p.name for p in workspace.iterdir()),
            seen_wait_outputs,
            seen_child_results,
        )
        assert (workspace / "alpha.txt").read_text(encoding="utf-8") == "from alpha\n"
        assert (workspace / "beta.txt").read_text(encoding="utf-8") == "from beta\n"
        assert seen_ro_errors and "writable" in seen_ro_errors[0].lower()


def test_task_foreground_isolate_preserves_worktree_on_merge_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    observed_task_results: list[str] = []
    initial_sha = hashlib.sha256(b"head-1\nhead-2\nhead-3\nhead-4\n").hexdigest()

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object] | None:
        msgs = payload.get("messages")
        assert isinstance(msgs, list)
        user_msg = _first_role_text(msgs, "user")
        if "Run conflicting isolated task" in user_msg:
            if (task_out := _tool_result_text(msgs, "parent-fg")) is not None:
                observed_task_results.append(task_out)
                return _assistant_text("Conflict surfaced.")
            return _assistant_calls(
                _call(
                    "parent-fg",
                    "task",
                    {"prompt": "Modify shared line 1", "isolate": True, "run_in_background": False},
                )
            )
        if "Modify shared line 1" in user_msg:
            if _tool_result_text(msgs, "c-write") is not None:
                return _assistant_text("Child edited shared.txt")
            return _assistant_calls(
                _call(
                    "c-write",
                    "write",
                    {"path": "shared.txt", "content": "CHILD-1\nhead-2\nhead-3\nhead-4\n", "expectedHash": initial_sha},
                )
            )
        return None

    with loopback_server() as server:
        server.before_reply = _route
        core, workspace = _open_subagents_git_core(tmp_path, server)
        (workspace / "shared.txt").write_text("PARENT-1\nhead-2\nhead-3\nhead-4\n", encoding="utf-8")

        session = core.create_session("parent-wt-conflict")
        result = core.run("Run conflicting isolated task", session_id=session.session_id, max_steps=4)

        assert result.status == "completed", result.error
        assert observed_task_results
        assert "merge CONFLICT" in observed_task_results[0]
        assert "preserved at" in observed_task_results[0]


def test_isolate_worktree_rewind_cleans_unmerged_preserves_conflict_and_undoes_created_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewinding across isolated child worktrees cleans non-conflict worktrees, keeps conflicts, and tracks merged creates."""
    import time

    from voidcode.capabilities.worktrees import load_worktree_for_child

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    workspace = tmp_path / "workspace"
    _init_workspace_git(workspace)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    initial_shared_sha = hashlib.sha256(b"head-1\nhead-2\nhead-3\nhead-4\n").hexdigest()
    parent_core_ref: list[Core] = []

    def _last_role_text(messages: object, role: str) -> str:
        if not isinstance(messages, list):
            return ""
        for msg in reversed(messages):
            if isinstance(msg, Mapping) and msg.get("role") == role:
                return str(msg.get("content") or "")
        return ""

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object] | None:
        msgs = payload.get("messages")
        assert isinstance(msgs, list)
        user_msg = _last_role_text(msgs, "user")
        first_user_msg = _first_role_text(msgs, "user")
        if user_msg == "turn 1 baseline":
            if _tool_result_text(msgs, "p-t1") is not None:
                return _assistant_text("Baseline ready.")
            return _assistant_calls(_call("p-t1", "write", {"path": "notes.txt", "content": "turn1-only\n"}))
        if user_msg == "turn 2 isolated branches":
            if _tool_result_text(msgs, "p-bg-pending") is None:
                return _assistant_calls(
                    _call(
                        "p-bg-pending",
                        "task",
                        {"label": "pending-worker", "prompt": "Background pending file", "isolate": True, "run_in_background": True},
                    )
                )
            if _tool_result_text(msgs, "p-bg-conflict") is None:
                return _assistant_calls(
                    _call(
                        "p-bg-conflict",
                        "task",
                        {"label": "conflict-worker", "prompt": "Background conflicting edit", "isolate": True, "run_in_background": True},
                    )
                )
            if _tool_result_text(msgs, "p-fg-create") is None:
                return _assistant_calls(
                    _call(
                        "p-fg-create",
                        "task",
                        {"label": "fg-worker", "prompt": "Foreground isolated create", "isolate": True, "run_in_background": False},
                    )
                )
            if _tool_result_text(msgs, "p-parent-edit") is None:
                return _assistant_calls(
                    _call(
                        "p-parent-edit",
                        "write",
                        {"path": "shared.txt", "content": "PARENT-LINE1\nhead-2\nhead-3\nhead-4\n", "expectedHash": initial_shared_sha},
                    )
                )
            if _tool_result_text(msgs, "p-join-conflict") is None:
                sub_state, _ = parent_core_ref[0].store.plugin_state("subagents", "session", "parent-wt-rw")
                assert isinstance(sub_state, Mapping)
                children_map = sub_state["children"]
                assert isinstance(children_map, Mapping)
                conflict_cid = next(cid for cid, rec in children_map.items() if isinstance(rec, Mapping) and rec.get("label") == "conflict-worker")
                return _assistant_calls(_call("p-join-conflict", "task", {"operation": "output", "task_id": conflict_cid, "timeout": 8000}))
            join_out = _tool_result_text(msgs, "p-join-conflict")
            assert join_out is not None and "merge CONFLICT" in join_out, join_out
            return _assistant_text("Turn 2 finished.")
        if "Background pending file" in first_user_msg:
            if _tool_result_text(msgs, "c-pend-w") is not None:
                return _assistant_text("Pending child wrote scratch.")
            return _assistant_calls(_call("c-pend-w", "write", {"path": "pending_scratch.py", "content": "unmerged = True\n"}))
        if "Background conflicting edit" in first_user_msg:
            if _tool_result_text(msgs, "c-conf-w") is not None:
                return _assistant_text("Conflict child edited shared.")
            return _assistant_calls(
                _call(
                    "c-conf-w",
                    "write",
                    {"path": "shared.txt", "content": "CHILD-LINE1\nhead-2\nhead-3\nhead-4\n", "expectedHash": initial_shared_sha},
                )
            )
        if "Foreground isolated create" in first_user_msg:
            if _tool_result_text(msgs, "c-fg-w") is not None:
                return _assistant_text("Created child_created.txt.")
            return _assistant_calls(_call("c-fg-w", "write", {"path": "child_created.txt", "content": "from isolated fg\n"}))
        return None

    with loopback_server() as server:
        server.before_reply = _route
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
                **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
                "providers": {"enabled": True},
                "files": {"enabled": True},
                "snapshots": {"enabled": True},
                "subagents": {"path": str(_SUBAGENTS_ROOT), "enabled": True},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
        _git(workspace, "add", "voidcode.toml")
        _git(workspace, "commit", "-m", "config-with-snapshots")

        core = register_core(open_core(workspace, state_dir=state_dir))
        parent_core_ref.append(core)
        sid = core.create_session("parent-wt-rw").session_id
        assert core.run("turn 1 baseline", session_id=sid).status == "completed"
        res2 = core.run("turn 2 isolated branches", session_id=sid, max_steps=10)
        assert res2.status == "completed", res2.error

        # Wait until pending child settles cleanly into idle/completed with pending unmerged worktree.
        sub_state, _ = core.store.plugin_state("subagents", "session", sid)
        assert isinstance(sub_state, Mapping)
        children_map = sub_state["children"]
        assert isinstance(children_map, Mapping)
        by_label = {str(rec["label"]): cid for cid, rec in children_map.items() if isinstance(rec, Mapping)}
        pending_cid, conflict_cid = by_label["pending-worker"], by_label["conflict-worker"]
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if core.session(pending_cid).status.value not in ("running", "waiting"):
                break
            time.sleep(0.02)

        assert (workspace / "child_created.txt").read_text(encoding="utf-8") == "from isolated fg\n"
        wt_pending = load_worktree_for_child(workspace, pending_cid)
        wt_conflict = load_worktree_for_child(workspace, conflict_cid)
        assert wt_pending is not None and wt_pending.merge_status == "pending" and wt_pending.worktree_path.is_dir()
        assert wt_conflict is not None and wt_conflict.merge_status == "conflict" and wt_conflict.worktree_path.is_dir()

        points = core.rewind_points(sid)
        turn2_pt = next(pt for pt in points if pt.prompt == "turn 2 isolated branches")

        # Read-only rewind_plan surfaces BOTH workspace_merge from foreground isolate task AND preserved conflict worktree,
        # without touching pending or conflicted worktrees on disk!
        plan = core.rewind_plan(sid, before_sequence=turn2_pt.sequence)
        plan_effects = {(e.session_id, e.tool_name, e.effects): e.count for e in plan.effects.irreversible_effects}
        assert (sid, "task", ("workspace_merge",)) in plan_effects
        assert plan_effects[(conflict_cid, "subagents.worktree", ("worktree_conflict_preserved",))] == 1
        assert all(eff[0] != pending_cid for eff in plan_effects)
        assert wt_pending.worktree_path.is_dir()

        # Commit rewind: non-conflict pending worktree is removed cleanly; conflict worktree is preserved and reported once!
        receipt = core.rewind_session(sid, before_sequence=turn2_pt.sequence, cancel_active=True)
        assert receipt.effects is not None
        rec_effects = {(e.session_id, e.tool_name, e.effects): e.count for e in receipt.effects.irreversible_effects}
        assert rec_effects[(conflict_cid, "subagents.worktree", ("worktree_conflict_preserved",))] == 1
        assert load_worktree_for_child(workspace, pending_cid) is None
        assert not wt_pending.worktree_path.exists()
        assert load_worktree_for_child(workspace, conflict_cid) is not None
        assert wt_conflict.worktree_path.is_dir()

        # snapshots.restore deletes child_created.txt created by the isolated foreground task!
        rev = core.command_catalog().revision_id
        snap_res = core.invoke_command(
            receipt.session.session_id,
            "snapshots.restore",
            {"source_session_id": sid, "through_sequence": receipt.through_sequence},
            expected_revision=rev,
        )
        if snap_res.status == "pending_confirmation" and snap_res.confirmation is not None:
            snap_res = core.confirm_action(
                receipt.session.session_id,
                snap_res.confirmation.request_id,
                "allow",
                expected_revision=rev,
            )
        assert snap_res.status == "ok" and snap_res.data is not None
        deleted = as_sequence(snap_res.data["deleted"], what="deleted")
        assert "child_created.txt" in deleted
        assert not (workspace / "child_created.txt").exists()
