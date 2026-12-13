"""Derived-session rewind tests across storage, Core, CLI, and local/RPC clients."""

from __future__ import annotations

import base64
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import PROBE_TOOL, write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.cli import main as cli_main
from voidcode.core.events import EventType
from voidcode.core.storage.store import SessionStatus
from voidcode.sdk._client_rewind_models import (
    RewindPoint,
    RewindReceipt,
)
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.provider import ImageAttachment
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient

PLUGIN_ID = "rewind-fixture"


def _tool_call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _wait_until(predicate: Any, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for condition")
        time.sleep(0.02)


def test_rewind_forks_derived_session_preserves_prefix_and_drops_future_turns(tmp_path: Path) -> None:
    """Rewinding before turn 2 copies only turn 1's settled prefix, appends SESSION_REWOUND, and keeps source intact."""
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="tool-ok")
    workspace = tmp_path / "workspace"
    replies = [
        openai_response(
            message={"role": "assistant", "content": None, "tool_calls": [_tool_call("c1", PROBE_TOOL)]},
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "turn 1 answer"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "wrong turn 2 answer"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "corrected turn 2 answer"}, finish="stop"),
    ]
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    img = ImageAttachment(media_type="image/png", data=png_b64)

    with loopback_server(replies) as server:
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        sid = core.create_session("sess-main").session_id

        r1 = core.run("turn 1 keep", session_id=sid)
        assert r1.status == "completed"
        r2 = core.run("wrong prompt with typo", session_id=sid, images=(img,))
        assert r2.status == "completed"

        source_events_before = list(core.store.events(sid))
        points = core.rewind_points(sid)
        assert [p.turn_index for p in points] == [1, 2]
        assert points[0].prompt == "turn 1 keep"
        assert points[0].through_sequence == 0
        assert points[1].prompt == "wrong prompt with typo"
        assert points[1].images == (img,)

        # Add an earlier window_projection covered at a completed batch boundary inside turn 1
        # (< point[1].through_sequence), and verify it carries into the fork cleanly.
        batch_seq = next(ev.sequence for ev in source_events_before if ev.event_type == EventType.RUN_COMPLETED and ev.sequence < points[1].sequence)
        core.store.set_window_projection(
            sid,
            owner="compaction",
            covered_from_sequence=1,
            covered_to_sequence=batch_seq,
            replacement="turn-1-summary",
            covered_bytes=200,
            dropped_bytes=120,
        )

        # Record a sample observer receipt inside prefix and one after cut point.
        core.store._connection.execute(  # noqa: SLF001 - inspect receipt copy boundary explicitly
            "INSERT OR IGNORE INTO observer_receipts (session_id, event_sequence, owner, created_at) VALUES (?, ?, ?, ?)",
            (sid, points[1].sequence, "future-observer", 1234),
        )
        core.store._connection.execute(  # noqa: SLF001
            "INSERT OR IGNORE INTO observer_receipts (session_id, event_sequence, owner, created_at) VALUES (?, ?, ?, ?)",
            (sid, 1, "kept-observer", 1234),
        )
        core.store._connection.commit()  # noqa: SLF001

        receipt = core.rewind_session(sid, before_sequence=points[1].sequence, new_session_id="sess-fork")
        assert isinstance(receipt, RewindReceipt)
        assert receipt.session.session_id == "sess-fork"
        assert receipt.source_session_id == sid
        assert receipt.through_sequence == points[1].through_sequence
        assert receipt.rewound_user_sequence == points[1].sequence
        assert receipt.restored_prompt == "wrong prompt with typo"
        assert receipt.restored_images == (img,)
        assert receipt.session.status == "idle"
        assert receipt.session.turn == 1

        # Original session event stream remains completely unchanged.
        assert list(core.store.events(sid)) == source_events_before

        # Fork preserves exact 1..through_sequence events plus SESSION_REWOUND audit event.
        fork_events = list(core.store.events("sess-fork"))
        assert len(fork_events) == points[1].through_sequence + 1
        assert [ev.event_type for ev in fork_events[:-1]] == [ev.event_type for ev in source_events_before[: points[1].through_sequence]]
        audit = fork_events[-1]
        assert audit.event_type == EventType.SESSION_REWOUND
        assert audit.payload == {
            "source_session_id": sid,
            "through_sequence": points[1].through_sequence,
            "rewound_user_sequence": points[1].sequence,
        }

        # Kept observer receipt and covered window_projection carry over; future receipt does not.
        assert core.store.has_observer_receipt("sess-fork", 1, "kept-observer")
        assert not core.store.has_observer_receipt("sess-fork", points[1].sequence, "future-observer")
        fork_proj = core.store.window_projection("sess-fork")
        assert fork_proj is not None and fork_proj.replacement == "turn-1-summary"

        # Running the corrected turn 2 sees ONLY the kept prefix (never "wrong prompt with typo").
        r3 = core.run("corrected turn 2 prompt", session_id="sess-fork")
        assert r3.status == "completed"
        assert r3.output == "corrected turn 2 answer"
        last_req_messages = json.dumps(server.requests[-1].get("messages", []))
        assert "wrong prompt with typo" not in last_req_messages
        assert "corrected turn 2 prompt" in last_req_messages


def test_rewind_drops_future_compaction_and_supports_turn1_zero_prefix(tmp_path: Path) -> None:
    """Window projections covering sequences beyond through_sequence are omitted; turn-1 rewind creates an empty fork."""
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="ok")
    workspace = tmp_path / "workspace"
    replies = [
        openai_response(message={"role": "assistant", "content": "a1"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "a2"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "fresh"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        sid = core.create_session("sess-comp").session_id
        assert core.run("first", session_id=sid).status == "completed"
        assert core.run("second", session_id=sid).status == "completed"

        points = core.rewind_points(sid)
        end_seq = core.store.session(sid).last_event_sequence
        core.store.set_window_projection(
            sid,
            owner="compaction",
            covered_from_sequence=1,
            covered_to_sequence=end_seq,
            replacement="covers-past-rewind",
            covered_bytes=500,
            dropped_bytes=400,
        )

        # Rewind to default (latest user prompt = turn 2): future projection must be omitted.
        fork2 = core.rewind_session(sid)
        assert fork2.rewound_user_sequence == points[1].sequence
        assert core.store.window_projection(fork2.session.session_id) is None

        # Rewind before turn 1 (through_sequence = 0): creates zero-prefix idle fork.
        fork0 = core.rewind_session(sid, before_sequence=points[0].sequence, new_session_id="sess-zero")
        assert fork0.through_sequence == 0
        assert fork0.restored_prompt == "first"
        assert fork0.session.turn == 0
        fork0_events = list(core.store.events("sess-zero"))
        assert len(fork0_events) == 1
        assert fork0_events[0].event_type == EventType.SESSION_REWOUND
        assert core.run("brand new first", session_id="sess-zero").output == "fresh"
        sent = json.dumps(server.requests[-1].get("messages", []))
        assert "brand new first" in sent and "second" not in sent


def test_rewind_refusals_and_waiting_session(tmp_path: Path) -> None:
    """Refuses running sessions, child sessions, empty sessions, missing/mixed bounds, and mid-batch cuts; allows WAITING."""
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="ok")
    workspace = tmp_path / "workspace"
    replies = [
        openai_response(message={"role": "assistant", "content": "turn 1 done"}, finish="stop"),
        openai_response(
            message={"role": "assistant", "content": None, "tool_calls": [_tool_call("blk-1", PROBE_TOOL)]},
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "after probe"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        # Step 1: approval_mode = "ask" will park turn 2 in WAITING before BLOCK_TOOL executes.
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID, approval_mode="ask")
        core = open_core_for_test(tmp_path)
        sid = core.create_session("sess-guard").session_id

        with pytest.raises(ValueError, match="no user prompt"):
            core.rewind_session(sid)

        assert core.run("safe prompt", session_id=sid).status == "completed"
        waiting = core.run("risky prompt", session_id=sid)
        assert waiting.status == "waiting"
        assert waiting.pending_approval is not None

        # WAITING session can be rewound cleanly right before "risky prompt" while original stays waiting.
        pts = core.rewind_points(sid)
        assert len(pts) == 2
        fork_waiting = core.rewind_session(sid, before_sequence=pts[1].sequence)
        assert fork_waiting.restored_prompt == "risky prompt"
        assert core.store.session(sid).status is SessionStatus.WAITING

        # Finish turn 2 so we can test validation guards cleanly.
        approval_request_id = waiting.pending_approval["request_id"]
        assert isinstance(approval_request_id, str)
        resumed = core.resume(
            sid,
            ResumeSpec(approval_request_id=approval_request_id, decision="allow"),
        )
        assert resumed.status == "completed"

        with pytest.raises(ValueError, match="at most one"):
            core.rewind_session(sid, before_sequence=1, through_sequence=0)
        with pytest.raises(ValueError, match="not a user message"):
            core.rewind_session(sid, before_sequence=2)
        with pytest.raises(ValueError, match="through_sequence must be in"):
            core.rewind_session(sid, through_sequence=9999)

        # Cutting in the middle of the MODEL_TURN -> TOOL_COMPLETED batch fails visibly.
        batch_seq = next(ev.sequence for ev in core.store.events(sid) if ev.event_type == EventType.MODEL_TURN and ev.sequence > pts[1].sequence)
        with pytest.raises(ValueError, match="unfinished tool batch"):
            core.rewind_session(sid, through_sequence=batch_seq)

        # Child session direct rewind is refused.
        child = core.store.create_child_session(
            "child-1",
            str(core.workspace),
            core.revision_id,
            parent_session_id=sid,
            root_session_id=sid,
            depth=1,
            birth={"root_id": "r1", "root_action_budget": None, "readonly": False, "label": "child"},
        )
        with pytest.raises(ValueError, match="child"):
            core.rewind_points(child.session_id)
        with pytest.raises(ValueError, match="child"):
            core.rewind_session(child.session_id, through_sequence=0)


def test_rewind_running_storage_guard_and_cli_plus_rpc_local_arms(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify RUNNING guard, CLI ``rewind`` commands, and Local vs RPC client arm parity."""
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="ok")
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    replies = [
        openai_response(message={"role": "assistant", "content": "ok-1"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "ok-2"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        with open_core(workspace, state_dir=state_dir) as core:
            sid = core.create_session("cli-sess").session_id
            assert core.run("prompt one", session_id=sid).status == "completed"
            assert core.run("prompt two", session_id=sid).status == "completed"

            # Storage-level guard rejects RUNNING status atomically.
            core.store._connection.execute("UPDATE sessions SET status = 'running' WHERE session_id = ?", (sid,))  # noqa: SLF001
            core.store._connection.commit()  # noqa: SLF001
            with pytest.raises(ValueError, match="cannot rewind a running session"):
                core.rewind_session(sid)
            core.store._connection.execute("UPDATE sessions SET status = 'idle' WHERE session_id = ?", (sid,))  # noqa: SLF001
            core.store._connection.commit()  # noqa: SLF001

            local_client = CoreLocalClient(core, workspace=workspace)
            local_pts = local_client.rewind_points(sid)
            assert len(local_pts) == 2
            local_receipt = local_client.rewind(sid, before_sequence=local_pts[1].sequence, new_session_id="local-fork")
            assert local_receipt.restored_prompt == "prompt two"

        # CLI `--points` and `session rewind`
        rc_points = cli_main(["--workspace", str(workspace), "--state-dir", str(state_dir), "session", "rewind", "cli-sess", "--points"])
        assert rc_points == 0
        pts_payload = json.loads(capsys.readouterr().out)
        assert [RewindPoint.from_payload(p).turn_index for p in pts_payload["points"]] == [1, 2]

        rc_fork = cli_main(
            [
                "--workspace",
                str(workspace),
                "--state-dir",
                str(state_dir),
                "session",
                "rewind",
                "cli-sess",
                "--before-sequence",
                str(pts_payload["points"][1]["sequence"]),
                "--new-session",
                "cli-fork",
            ]
        )
        assert rc_fork == 0
        cli_receipt = RewindReceipt.from_payload(json.loads(capsys.readouterr().out))
        assert cli_receipt.session.session_id == "cli-fork"
        assert cli_receipt.restored_prompt == "prompt two"

        # RPC arm over loopback HTTP/WS matches local arm
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        app = create_core_app(workspace=workspace, state_dir=state_dir, bearer_token="tok")
        uv_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        worker = threading.Thread(target=uv_server.run, daemon=True)
        worker.start()
        try:
            _wait_until(lambda: uv_server.started, timeout=20.0)
            rpc = CoreRpcClient(f"http://127.0.0.1:{port}", token="tok")
            try:
                rpc_pts = rpc.rewind_points("cli-sess")
                assert len(rpc_pts) == 2
                rpc_receipt = rpc.rewind("cli-sess", before_sequence=rpc_pts[1].sequence, new_session_id="rpc-fork")
                assert rpc_receipt.session.session_id == "rpc-fork"
                assert rpc_receipt.source_session_id == "cli-sess"
                assert rpc_receipt.restored_prompt == "prompt two"
            finally:
                rpc.close()
        finally:
            uv_server.should_exit = True
            worker.join(timeout=10)
