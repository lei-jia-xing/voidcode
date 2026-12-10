"""Real-Core integration tests for shell_exec handoff, unified wait, and restart orphans."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import discard_core, loopback_server, register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.processes._procfs import _pid_alive
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.tools import ConfirmedStop, ToolFailure, ToolSuccess


def _call(call_id: str, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(dict(arguments))}}


def _turn(*calls: dict[str, object], text: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": text, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _open_exec_subagents_core(tmp_path: Path, port: int) -> Core:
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
                "base_url": f"http://127.0.0.1:{port}/v1",
            }
        },
        "plugins": {
            **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
            "providers": {"enabled": True},
            "files": {"enabled": True},
            "exec": {"enabled": True},
            "subagents": {"enabled": True},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
    return register_core(open_core(workspace, state_dir=state_dir))


def _tool_result_body(core: Core, session_id: str, tool_name: str) -> tuple[object, dict[str, object]]:
    for ev in reversed(list(core.store.events(session_id))):
        if ev.event_type not in ("core.tool_completed", "core.tool_interrupted"):
            continue
        decoded = decode_tool_result(as_mapping(ev.payload["result"], what="result"))
        if decoded.tool_name != tool_name:
            continue
        if decoded.body is None:
            return decoded, {}
        return decoded, dict(json_wire_object(decoded.body.structured_content))
    raise AssertionError(f"no completed tool result for {tool_name}")


def _process_rows(body: Mapping[str, object]) -> list[Mapping[str, object]]:
    return [as_mapping(entry, what="process") for entry in as_sequence(body["processes"], what="processes")]


def _child_rows(body: Mapping[str, object]) -> list[Mapping[str, object]]:
    return [as_mapping(entry, what="child") for entry in as_sequence(body["children"], what="children")]


def _pid(row: Mapping[str, object]) -> int:
    pid = row["pid"]
    assert isinstance(pid, int)
    return pid


def test_shell_exec_smooth_auto_background_and_core_close_cleanup(tmp_path: Path) -> None:
    replies = [
        _turn(
            _call(
                "call-shell",
                "shell_exec",
                {
                    "command": f"{sys.executable} -u -c \"import time; print('prefix-hello'); time.sleep(30)\"",
                    "timeout": 1,
                    "auto_background": True,
                    "description": "slow-worker",
                },
            )
        ),
        _turn(_call("call-ps", "background_process", {"op": "ps"})),
        _turn(text="backgrounded cleanly"),
    ]
    pid: int | None = None
    with loopback_server(replies) as server:
        core = _open_exec_subagents_core(tmp_path, server.server_port)
        res = core.run("start slow job", session_id="s-autobg")
        assert res.status == "completed", res.error

        shell_res, shell_body = _tool_result_body(core, "s-autobg", "shell_exec")
        assert isinstance(shell_res, ToolSuccess)
        assert shell_body["backgrounded"] is True
        assert shell_body["background_reason"] == "timeout"
        process_id = str(shell_body["process_id"])
        assert shell_body["resource_uri"] == f"proc://{process_id}"
        assert "prefix-hello" in (shell_res.output.presentation or "")

        ps_res, ps_body = _tool_result_body(core, "s-autobg", "background_process")
        assert isinstance(ps_res, ToolSuccess)
        rows = {row["process_id"]: row for row in _process_rows(ps_body)}
        assert rows[process_id]["state"] == "running"
        pid = _pid(rows[process_id])
        assert _pid_alive(pid)

        core.close()
        discard_core(core)

    assert pid is not None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    assert not _pid_alive(pid)


def test_unified_wait_converges_child_subagent_and_background_process(tmp_path: Path) -> None:
    proc_id_holder: list[str] = []

    def dynamic_handler(payload: Mapping[str, object], _count: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        blob = json.dumps(msgs)
        is_child = isinstance(msgs, list) and any(
            isinstance(m, Mapping) and m.get("role") == "user" and "finish cleanly" in str(m.get("content")) for m in msgs
        )
        if is_child:
            return _turn(text="subagent-finished")
        if "call-bg" not in blob:
            return _turn(
                _call(
                    "call-bg",
                    "background_process",
                    {
                        "op": "start",
                        "command": f"{sys.executable} -u -c \"import time; time.sleep(0.15); print('bg-finished')\"",
                        "description": "bg-job",
                    },
                )
            )
        if "call-child" not in blob:
            for msg in msgs if isinstance(msgs, list) else []:
                if isinstance(msg, Mapping) and msg.get("role") == "tool" and msg.get("tool_call_id") == "call-bg":
                    for line in str(msg.get("content") or "").splitlines():
                        if "proc://" in line:
                            pid_token = line.split("proc://", 1)[1].split()[0].rstrip(".,:;)")
                            if not proc_id_holder:
                                proc_id_holder.append(pid_token)
            return _turn(_call("call-child", "task", {"prompt": "finish cleanly", "label": "helper"}))
        if "call-wait" not in blob:
            return _turn(_call("call-wait", "wait", {"process_ids": [f"proc://{proc_id_holder[0]}"], "timeout_seconds": 15}))
        return _turn(text="all converged")

    with loopback_server([]) as server:
        server.before_reply = dynamic_handler
        core = _open_exec_subagents_core(tmp_path, server.server_port)
        res = core.run("start and converge", session_id="s-wait-unified")
        assert res.status == "completed", res.error
        wait_res, wait_body = _tool_result_body(core, "s-wait-unified", "wait")
        assert isinstance(wait_res, ToolSuccess)
        children = _child_rows(wait_body)
        processes = _process_rows(wait_body)
        assert len(children) == 1
        assert children[0]["output"] == "subagent-finished"
        assert len(processes) == 1
        assert processes[0]["status"] == "exited"
        assert processes[0]["exit_code"] == 0
        assert "bg-finished" in str(processes[0]["output_preview"])
        core.close()
        discard_core(core)


def test_steering_cancellation_hands_off_and_restart_detects_orphan(tmp_path: Path) -> None:
    orphan_pid: int | None = None
    try:
        with loopback_server([]) as server:
            core = _open_exec_subagents_core(tmp_path, server.server_port)
            server.replies.extend(
                [
                    _turn(
                        _call(
                            "call-steer-shell",
                            "shell_exec",
                            {
                                "command": f"{sys.executable} -u -c \"import time; print('steer-prefix'); time.sleep(30)\"",
                                "timeout": 10,
                                "auto_background": True,
                            },
                        )
                    )
                ]
            )
            worker_outcome: list[object] = []
            worker = threading.Thread(target=lambda: worker_outcome.append(core.run("steer job", session_id="s-steer")), daemon=True)
            worker.start()

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                live = core._process_host.list_background(owner="exec", session_id="s-steer")
                if live:
                    break
                time.sleep(0.02)
            assert core._process_host.list_background(owner="exec", session_id="s-steer"), "shell_exec never started"
            time.sleep(0.15)
            core.cancel_session("s-steer", "user steered")
            worker.join(timeout=10.0)
            assert len(worker_outcome) == 1
            run_res = worker_outcome[0]
            assert getattr(run_res, "status", None) == "interrupted"

            shell_res, shell_body = _tool_result_body(core, "s-steer", "shell_exec")
            assert isinstance(shell_res, ToolFailure)
            assert isinstance(shell_res.execution, ConfirmedStop)
            assert shell_res.execution.cancellation_signalled is True
            assert shell_body["backgrounded"] is True
            assert shell_body["background_reason"] == "steering"
            proc_id = str(shell_body["process_id"])

            # Process remains alive in ProcessHost; verify via ps then simulate crash-restart (leave OS process alive).
            server.replies.extend([_turn(_call("call-ps-alive", "background_process", {"op": "ps"})), _turn(text="alive")])
            ps_run = core.run("check alive", session_id="s-steer")
            assert ps_run.status == "completed", ps_run.error
            _, ps_body = _tool_result_body(core, "s-steer", "background_process")
            row = next(r for r in _process_rows(ps_body) if r["process_id"] == proc_id)
            assert row["state"] == "running"
            orphan_pid = _pid(row)

            # Clear ProcessHost._jobs before closing so core.close() does NOT reap the live child,
            # simulating a crash/unclean restart where VOIDCODE_SESSION_EXEC process survived on disk.
            core._process_host._jobs.clear()
            discard_core(core)
            core.close()

            server.replies.extend(
                [
                    _turn(_call("call-ps-orphan", "background_process", {"op": "ps"})),
                    _turn(_call("call-read-orphan", "read", {"path": f"proc://{proc_id}"})),
                    _turn(text="orphan inspected"),
                ]
            )
            restarted = _open_exec_subagents_core(tmp_path, server.server_port)
            restart_run = restarted.run("inspect after restart", session_id="s-steer")
            assert restart_run.status == "completed", restart_run.error
            _, ps_after_body = _tool_result_body(restarted, "s-steer", "background_process")
            after_row = next(r for r in _process_rows(ps_after_body) if r["process_id"] == proc_id)
            assert after_row["state"] == "orphan (post-restart)"

            read_res, read_body = _tool_result_body(restarted, "s-steer", "read")
            assert isinstance(read_res, ToolSuccess)
            assert read_body["status"] == "unknown_not_supervised"
            assert read_body.get("restart_orphan") is True
            restarted.close()
            discard_core(restarted)
    finally:
        if orphan_pid is not None and _pid_alive(orphan_pid):
            import signal

            import psutil

            try:
                psutil.Process(orphan_pid).terminate()
                psutil.Process(orphan_pid).wait(timeout=3)
            except psutil.Error, OSError:
                try:
                    import os

                    os.kill(orphan_pid, signal.SIGKILL)
                except OSError:
                    pass
