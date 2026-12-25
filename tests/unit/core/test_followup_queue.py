"""Tests for Core follow-up persistent queueing and sequential delivery."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.reload_plugin import BLOCK_TOOL, write_reload_plugin
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core

PLUGIN_ID = "reload-fixture"


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _setup_core(tmp_path: Path, server: OpenAILoopbackServer) -> tuple[Core, Path]:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", blocking=True)
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/exact-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "loopback-secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
        "plugins": {"files": {"enabled": False}, PLUGIN_ID: {"path": str(source), "enabled": True}},
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    core = open_core(workspace, state_dir=tmp_path / "state")
    return core, workspace


def test_submitting_prompt_while_run_active_queues_without_altering_context(tmp_path: Path) -> None:
    replies = [
        _turn(_call("block-1", BLOCK_TOOL)),
        _turn(output="steered reply"),
    ]
    with loopback_server(replies) as server:
        core, workspace = _setup_core(tmp_path, server)
        session = core.create_session("sess-queue")
        session_id = session.session_id

        # Start Turn 1 in background
        t1 = threading.Thread(
            target=lambda: core.run("Turn 1 prompt", session_id=session_id, root_action_budget=3),
            daemon=True,
        )
        t1.start()

        # Wait until Turn 1 is blocked in BLOCK_TOOL
        marker = workspace / "block.started"
        deadline = time.monotonic() + 10
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.is_file()

        # Session is running
        sess_record = core.store.session(session_id)
        assert sess_record.status == "running"

        first_checkpoint = core.store.checkpoint(session_id)
        assert first_checkpoint is not None
        root_id = str(first_checkpoint.payload["root_id"])

        # Submit follow-up prompt while active
        queued_res = core.run("Turn 2 follow-up prompt", session_id=session_id)
        assert queued_res.status == "queued"
        assert queued_res.session_id == session_id

        # Verify continuation was staged in SQLite continuations table
        pending = core.store.pending_continuations(session_id, limit=10)
        core_pending = [c for c in pending if c.owner == "core"]
        assert len(core_pending) == 1
        assert core_pending[0].source == "user_message"
        assert core_pending[0].payload == {"prompt": "Turn 2 follow-up prompt", "root_action_budget": 3}
        assert core_pending[0].root_id == root_id

        # Verify in-flight tool batch does NOT contain Turn 2 prompt yet
        events = core.store.events(session_id)
        user_events = [e for e in events if e.event_type == "core.user_message"]
        assert len(user_events) == 1
        assert user_events[0].payload["content"] == "Turn 1 prompt"

        # Unblock Turn 1: Turn 2 steers right at the post-batch safe boundary inside the same run
        (workspace / "block.release").touch()
        t1.join(timeout=10)
        assert not t1.is_alive()

        events_after = core.store.events(session_id)
        user_events_after = [e for e in events_after if e.event_type == "core.user_message"]
        assert len(user_events_after) == 2
        assert user_events_after[0].payload["content"] == "Turn 1 prompt"
        assert user_events_after[1].payload["content"] == "Turn 2 follow-up prompt"
        assert user_events_after[1].run_id == user_events_after[0].run_id
        assert user_events_after[1].payload["continuation_id"] == core_pending[0].continuation_id

        # Continuation is completed and the next provider request saw the steered message
        # without spending a separate post-run turn.
        assert core.store.continuation_status(core_pending[0].continuation_id) == "completed"
        assert core.store.root_budget_state(root_id) == (3, 2)
        assert len(server.requests) == 2
        second_messages = server.requests[1]["messages"]
        assert isinstance(second_messages, list)
        assert second_messages[-1] == {"role": "user", "content": "Turn 2 follow-up prompt"}
        core.close()


def test_followup_with_explicit_max_steps_waits_for_post_run(tmp_path: Path) -> None:
    replies = [
        _turn(_call("block-1", BLOCK_TOOL)),
        _turn(output="turn 1 done"),
        _turn(output="turn 2 done"),
    ]
    with loopback_server(replies) as server:
        core, workspace = _setup_core(tmp_path, server)
        try:
            session = core.create_session("sess-capped")
            session_id = session.session_id
            t1 = threading.Thread(target=lambda: core.run("Turn 1 prompt", session_id=session_id), daemon=True)
            t1.start()

            marker = workspace / "block.started"
            deadline = time.monotonic() + 10
            while not marker.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert marker.is_file()

            queued_res = core.run("Capped follow-up", session_id=session_id, max_steps=2)
            assert queued_res.status == "queued"

            (workspace / "block.release").touch()
            t1.join(timeout=10)
            assert not t1.is_alive()

            assert len(server.requests) == 3
            second_messages = server.requests[1]["messages"]
            assert isinstance(second_messages, list)
            assert all(m.get("content") != "Capped follow-up" for m in second_messages if isinstance(m, dict))
            user_events = [e for e in core.store.events(session_id) if e.event_type == "core.user_message"]
            assert [e.payload["content"] for e in user_events] == ["Turn 1 prompt", "Capped follow-up"]
            assert user_events[1].run_id != user_events[0].run_id
        finally:
            core.close()


def test_interrupting_active_run_cancels_queued_followup(tmp_path: Path) -> None:
    replies = [
        _turn(_call("block-1", BLOCK_TOOL)),
    ]
    with loopback_server(replies) as server:
        core, workspace = _setup_core(tmp_path, server)
        session = core.create_session("sess-interrupt")
        session_id = session.session_id

        # Start Turn 1
        t1 = threading.Thread(target=lambda: core.run("Turn 1 prompt", session_id=session_id), daemon=True)
        t1.start()

        # Wait until Turn 1 is blocked
        marker = workspace / "block.started"
        deadline = time.monotonic() + 10
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.is_file()

        # Submit follow-up prompt while active
        queued_res = core.run("Discarded follow-up", session_id=session_id)
        assert queued_res.status == "queued"

        # Check pending in SQLite
        pending = core.store.pending_continuations(session_id, limit=10)
        core_pending = [c for c in pending if c.owner == "core"]
        assert len(core_pending) == 1
        cid = core_pending[0].continuation_id

        # Cancel session (Esc / user interrupt)
        cancelled = core.cancel_session(session_id, reason="user cancel")
        assert cancelled is True
        t1.join(timeout=10)

        # Continuation must be marked cancelled / discarded
        assert core.store.continuation_status(cid) == "cancelled"

        # No user_message for the follow-up was ever emitted
        events = core.store.events(session_id)
        user_events = [e for e in events if e.event_type == "core.user_message"]
        assert len(user_events) == 1
        assert user_events[0].payload["content"] == "Turn 1 prompt"
        core.close()


def test_list_and_withdraw_pending_followup_atomic_and_stale_checks(tmp_path: Path) -> None:
    import pytest

    from voidcode.core.storage.store import StaleRevision, StoreConflict, UnknownContinuation

    replies = [
        _turn(_call("block-1", BLOCK_TOOL)),
        _turn(output="turn 1 done"),
    ]
    with loopback_server(replies) as server:
        core, workspace = _setup_core(tmp_path, server)
        try:
            session = core.create_session("sess-withdraw")
            session_id = session.session_id
            t1 = threading.Thread(target=lambda: core.run("Turn 1", session_id=session_id), daemon=True)
            t1.start()

            marker = workspace / "block.started"
            deadline = time.monotonic() + 10
            while not marker.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert marker.is_file()

            queued = core.run("Queued follow-up", session_id=session_id)
            assert queued.status == "queued"

            listed = core.list_followups(session_id)
            assert len(listed.followups) == 1
            item = listed.followups[0]
            assert item.prompt == "Queued follow-up"
            assert item.revision_id == core.revision_id

            events = core.store.events(session_id)
            assert any(e.event_type == "core.followup_queued" and e.payload.get("continuation_id") == item.continuation_id for e in events)

            with pytest.raises(StaleRevision):
                core.withdraw_followup(session_id, item.continuation_id, expected_revision="stale-rev")
            assert len(core.list_followups(session_id).followups) == 1

            receipt = core.withdraw_followup(session_id, item.continuation_id, expected_revision=core.revision_id)
            assert receipt.withdrawn is True
            assert receipt.prompt == "Queued follow-up"
            assert core.list_followups(session_id).followups == ()
            assert core.store.continuation_status(item.continuation_id) == "cancelled"

            events_after = core.store.events(session_id)
            assert any(e.event_type == "core.followup_withdrawn" and e.payload.get("continuation_id") == item.continuation_id for e in events_after)

            with pytest.raises(StoreConflict, match="cannot be withdrawn"):
                core.withdraw_followup(session_id, item.continuation_id, expected_revision=core.revision_id)
            with pytest.raises(UnknownContinuation):
                core.withdraw_followup(session_id, "missing-followup", expected_revision=core.revision_id)

            (workspace / "block.release").touch()
            t1.join(timeout=10)
            assert not t1.is_alive()

            user_events = [e for e in core.store.events(session_id) if e.event_type == "core.user_message"]
            assert len(user_events) == 1
            assert user_events[0].payload["content"] == "Turn 1"
        finally:
            core.close()


def test_cancel_pending_followups_records_only_actual_cancelled_submissions(tmp_path: Path) -> None:
    """Claimed and manually withdrawn follow-ups cannot become cancellation receipts."""
    from voidcode.core.storage.store import SqliteStore

    with SqliteStore(tmp_path / "voidcode.db") as store:
        workspace = str(tmp_path)
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.create_session("s", workspace, revision)
        for cid in ("withdrawn", "claimed", "cancelled"):
            store.enqueue_user_followup(cid, "s", "r", revision, {"prompt": cid, "root_action_budget": None}, root_id="root")
        store.withdraw_pending_followup("s", "withdrawn", expected_revision=revision, revision_id=revision)
        claimed = store.claim_pending_followup("s")
        assert claimed is not None and claimed[0] == "claimed"
        assert store.cancel_pending_continuations("s", "core") == 1
        assert store.cancel_pending_continuations("s", "core") == 0
        events = store.events("s")
        receipts = [event for event in events if event.event_type == "core.followup_cancelled"]
        assert len(receipts) == 1 and receipts[0].payload["prompt"] == "cancelled"
        assert store.recent_user_prompts("s", until_sequence=events[-1].sequence) == ("cancelled",)


def test_cancel_followup_receipt_joins_existing_store_transaction_on_signal_reentry(tmp_path: Path) -> None:
    import pytest

    from voidcode.core.storage.store import SqliteStore

    with SqliteStore(tmp_path / "voidcode.db") as store:
        workspace = str(tmp_path)
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.create_session("s", workspace, revision)
        store.enqueue_user_followup("cid", "s", "r", revision, {"prompt": "keep", "root_action_budget": None}, root_id="root")
        with pytest.raises(RuntimeError, match="rollback"), store._lock, store._atomic():
            assert store.cancel_pending_continuations("s", "core") == 1
            raise RuntimeError("rollback")
        assert store.continuation_status("cid") == "pending"
        assert not any(event.event_type == "core.followup_cancelled" for event in store.events("s"))
        assert store.cancel_pending_continuations("s", "core") == 1
        assert sum(event.event_type == "core.followup_cancelled" for event in store.events("s")) == 1
