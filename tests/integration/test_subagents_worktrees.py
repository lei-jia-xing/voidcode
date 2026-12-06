"""Real-Core integration tests for isolated child git worktrees and parent merge."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server, register_core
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
