"""Integration tests for ``session.trace`` across Core, streaming TTFT, subagents, WebSocket RPC, and CLI."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import uvicorn

from tests.fixtures.core_factory import discard_core, loopback_server, register_core
from tests.provider_loopback import openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.cli import main as cli_main
from voidcode.config import dumps_toml
from voidcode.sdk.trace import SessionTraceReport
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient

TOKEN = "trace-rpc-secret"


def _call(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], text: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": text, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
        usage={"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
    )


def test_session_trace_end_to_end_rpc_local_and_cli(tmp_path: Path, capsys) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # Large file (> 200 lines) to trigger truncated page on initial read and follow-up offset read
    big_file = workspace / "notes.txt"
    big_file.write_text("".join(f"line-{idx}\n" for idx in range(1, 150)), encoding="utf-8")

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        is_child = isinstance(msgs, list) and any(
            isinstance(m, dict) and m.get("role") == "user" and "inspect child" in str(m.get("content")) for m in msgs
        )
        if is_child:
            blob = json.dumps(msgs)
            if "call-child-read" not in blob:
                return _turn(_call("call-child-read", "read", {"path": "notes.txt", "offset": 1, "limit": 20}))
            return _turn(text="child done")

        blob = json.dumps(msgs)
        if "call-p-read-1" not in blob:
            return _turn(_call("call-p-read-1", "read", {"path": "notes.txt", "offset": 1, "limit": 20}))
        if "call-p-read-2" not in blob:
            return _turn(_call("call-p-read-2", "read", {"path": "notes.txt", "offset": 21, "limit": 200}))
        if "call-spawn" not in blob:
            return _turn(_call("call-spawn", "task", {"prompt": "inspect child", "label": "child-traced", "run_in_background": False}))
        return _turn(text="parent done")

    with loopback_server([]) as server:
        server.before_reply = handler
        server.stream_chunk_chars = 8
        server.stream_delay = 0.005

        cfg = {
            "schema_version": 1,
            "model": {"model": "endpoint/test-model"},
            "policy": {"approval_mode": "yolo", "read_only": False},
            "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": {
                **{name: {"enabled": False} for name in BUNDLED_PLUGIN_IDS},
                "providers": {"enabled": True},
                "files": {"enabled": True},
                "subagents": {"enabled": True},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")

        core = register_core(open_core(workspace, state_dir=state_dir))
        res = core.run("run full trace", session_id="s-trace-e2e")
        assert res.status == "completed", res.error

        local_client = CoreLocalClient(core, workspace=workspace)
        trace_with_children = local_client.trace("s-trace-e2e", include_children=True)
        trace_parent_only = local_client.trace("s-trace-e2e", include_children=False)

        assert trace_with_children.session_id == "s-trace-e2e"
        assert len(trace_with_children.spans) == 1
        root_run = trace_with_children.spans[0]
        assert root_run.kind == "run" and root_run.status == "completed"
        turns = [c for c in root_run.children if c.kind == "provider_turn"]
        assert len(turns) == 4
        assert any(t.ttft_ms is not None and t.ttft_ms >= 0 for t in turns)
        assert all(t.input_tokens == 80 and t.output_tokens == 20 for t in turns)

        # Verify nested child_session span exists under task tool span when include_children=True
        all_tools = [grand for t in turns for grand in t.children]
        task_span = next(t for t in all_tools if t.name == "task")
        assert len(task_span.children) == 1
        child_span = task_span.children[0]
        assert child_span.kind == "child_session"
        assert child_span.name == "child:child-traced"
        assert len(child_span.children) == 1

        # Verify truncation and re-read attribution on parent reads
        parent_reads = [t for t in all_tools if t.name == "read"]
        assert len(parent_reads) == 2
        assert parent_reads[0].truncated is True
        assert parent_reads[1].reread is True
        assert trace_parent_only.truncation.truncated_results == 1
        assert trace_parent_only.truncation.recovered_truncated_results == 1
        assert trace_parent_only.truncation.reread_rate == 1.0
        # Parent-only span count excludes child session spans
        assert trace_parent_only.span_count < trace_with_children.span_count

        # Release workspace lock before starting transport app / CLI over same workspace
        discard_core(core)
        core.close()

    # Serve over WebSocket RPC and verify CoreRpcClient.trace matches exactly!
    app = create_core_app(workspace=workspace, state_dir=state_dir, bearer_token=TOKEN)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    uvicorn_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=uvicorn_server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 10.0
    while not uvicorn_server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert uvicorn_server.started
    try:
        rpc_client = CoreRpcClient(f"http://127.0.0.1:{port}", token=TOKEN)
        try:
            rpc_trace = rpc_client.trace("s-trace-e2e", include_children=True)
            assert rpc_trace == trace_with_children
        finally:
            rpc_client.close()
    finally:
        uvicorn_server.should_exit = True
        worker.join(timeout=15)

    # Verify CLI `voidcode trace s-trace-e2e`
    capsys.readouterr()
    exit_code = cli_main(["--workspace", str(workspace), "--state-dir", str(state_dir), "trace", "s-trace-e2e"])
    assert exit_code == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert SessionTraceReport.from_payload(cli_payload) == trace_with_children
