"""Tests for core storage: SQLite persistence, preflight, immutability, and atomic CAS."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import patch

import pytest

from voidcode.core.events import EventType
from voidcode.core.storage.store import (
    MAX_CHILD_LABEL_BYTES,
    MAX_COMMITTED_EVENT_BYTES,
    MAX_CONTINUATION_PAYLOAD_BYTES,
    BackgroundAction,
    Checkpoint,
    CheckpointBinding,
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    ForeignDatabaseError,
    RootBudgetGrant,
    SessionAlreadyExists,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedContinuationDraft,
    StorageError,
    StoreConflict,
    StoredEvent,
    StoredValueError,
)
from voidcode.sdk.json_values import canonical_json


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_foreign_file_rejection_and_byte_preservation(tmp_path: Path) -> None:
    """Pre-existing empty, foreign, corrupted, or incompatible files must be refused byte-unchanged."""
    # 1. Empty file (0 bytes)
    empty_file = tmp_path / "empty.sqlite3"
    empty_file.touch()
    assert empty_file.stat().st_size == 0
    with pytest.raises(ForeignDatabaseError, match="empty database file"):
        SqliteStore(empty_file)
    assert empty_file.exists()
    assert empty_file.stat().st_size == 0
    assert not (tmp_path / "empty.sqlite3-wal").exists()
    assert not (tmp_path / "empty.sqlite3-shm").exists()

    # 2. Foreign SQLite database without voidcode PRAGMA identity
    foreign_db = tmp_path / "foreign.sqlite3"
    with sqlite3.connect(foreign_db) as conn:
        conn.execute("CREATE TABLE other_table (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO other_table VALUES (1, 'user data')")
        conn.commit()
    foreign_sha_before = _file_sha256(foreign_db)
    with pytest.raises(ForeignDatabaseError, match="unsupported identity"):
        SqliteStore(foreign_db)
    assert _file_sha256(foreign_db) == foreign_sha_before

    # 3. Arbitrary non-SQLite binary/text file
    corrupt_file = tmp_path / "corrupt.sqlite3"
    corrupt_file.write_bytes(b"THIS IS NOT A SQLITE DATABASE FILE 1234567890")
    corrupt_sha_before = _file_sha256(corrupt_file)
    with pytest.raises(ForeignDatabaseError, match="unsupported database file"):
        SqliteStore(corrupt_file)
    assert _file_sha256(corrupt_file) == corrupt_sha_before

    # 4. SQLite database with wrong PRAGMA identity
    bad_identity_db = tmp_path / "bad_identity.sqlite3"
    with sqlite3.connect(bad_identity_db) as conn:
        conn.execute("CREATE TABLE other_table (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("PRAGMA application_id = 1234")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    bad_id_sha_before = _file_sha256(bad_identity_db)
    with pytest.raises(ForeignDatabaseError, match="unsupported identity"):
        SqliteStore(bad_identity_db)
    assert _file_sha256(bad_identity_db) == bad_id_sha_before

    # 5. Non-file path (e.g. directory)
    directory_path = tmp_path / "a_directory"
    directory_path.mkdir()
    with pytest.raises(ForeignDatabaseError, match="not a regular file"):
        SqliteStore(directory_path)


def test_revision_opaque_ids_and_immutability(tmp_path: Path) -> None:
    """A generation id is opaque; the same id accepts identical bytes and refuses changed ones."""
    db_path = tmp_path / "core.sqlite3"
    with SqliteStore(db_path) as store:
        payload_1 = {"b": 2, "a": {"z": 10, "y": 20}}
        payload_2 = {"a": {"y": 20, "z": 10}, "b": 2}

        rev_id_1 = store.put_revision(payload_1)
        rev_id_2 = store.put_revision(payload_2)
        assert rev_id_1 != rev_id_2

        assert store.put_revision(payload_1, revision_id=rev_id_1) == rev_id_1
        with pytest.raises(ValueError, match="already exists with other content"):
            store.put_revision({"b": 3}, revision_id=rev_id_1)

        # Re-fetching returns immutable snapshot
        loaded = store.revision(rev_id_1)
        assert loaded["b"] == 2
        a_val = loaded["a"]
        assert isinstance(a_val, Mapping)
        assert a_val["z"] == 10
        with pytest.raises((TypeError, AttributeError)):
            cast(Any, loaded)["b"] = 999
        with pytest.raises(KeyError, match="unknown revision"):
            store.revision("0" * 64)


def test_immutable_history_triggers(tmp_path: Path) -> None:
    """Database triggers forbid updating or deleting revisions and session_events."""
    db_path = tmp_path / "immutable.sqlite3"
    with SqliteStore(db_path) as store:
        rev_id = store.put_revision({"plugins": []})
        store.record_workspace_revision("/workspace", rev_id)
        store.create_session("sess-imm", "/workspace", rev_id)
        store.commit(
            "sess-imm",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("test.event", "source", "actor", {"k": "v"}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"cursor": 1},
        )

    # Open direct connection to attempt trigger violations
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="capability revisions are immutable"):
            conn.execute("UPDATE revisions SET payload_json = '{}'")

        with pytest.raises(sqlite3.IntegrityError, match="capability revisions are immutable"):
            conn.execute("DELETE FROM revisions")

        with pytest.raises(sqlite3.IntegrityError, match="session events are immutable"):
            conn.execute("UPDATE session_events SET payload_json = '{}'")

        with pytest.raises(sqlite3.IntegrityError, match="session events are immutable"):
            conn.execute("DELETE FROM session_events")


def test_session_lifecycle_and_foreign_key_invariants(tmp_path: Path) -> None:
    """Session creation verifies foreign keys, initial fields, and unknown-session lookups."""
    db_path = tmp_path / "lifecycle.sqlite3"
    with SqliteStore(db_path) as store:
        # A session is created on the workspace's recorded revision: a caller holding some
        # other (never adopted) revision is refused instead of being pinned to a dead ref.
        rev_id = store.put_revision({"config": "valid"})
        store.record_workspace_revision("/workspace", rev_id)
        with pytest.raises(StoreConflict):
            store.create_session("sess-bad", "/workspace", "missing-revision")

        session = store.create_session("sess-1", "/workspace", rev_id)

        assert isinstance(session, SessionRecord)
        assert session.session_id == "sess-1"
        assert session.workspace == "/workspace"
        assert session.status == "idle"
        assert session.active_revision_id == rev_id
        assert session.run_id is None
        assert session.turn == 0
        assert session.last_event_sequence == 0

        # The atomic UNIQUE constraint is now exposed as a typed conflict.
        store.record_workspace_revision("/workspace", rev_id)
        with pytest.raises(SessionAlreadyExists, match="session 'sess-1' already exists"):
            store.create_session("sess-1", "/workspace", rev_id)
        store.record_workspace_revision("/other-workspace", rev_id)
        with pytest.raises(SessionAlreadyExists, match="session 'sess-1' already exists"):
            store.create_session("sess-1", "/other-workspace", rev_id)

        # Both duplicate writes leave the original row alone.
        loaded = store.session("sess-1")
        assert loaded == session
        assert [row.session_id for row in store.session_rows("/workspace", limit=10)] == ["sess-1"]
        assert store.session_rows("/other-workspace", limit=10) == ()

        assert store.checkpoint("sess-1") is None
        assert store.events("sess-1") == ()

        # Unknown session lookups raise KeyError
        with pytest.raises(KeyError, match="unknown session: unknown"):
            store.session("unknown")
        with pytest.raises(KeyError, match="unknown session: unknown"):
            store.checkpoint("unknown")
        with pytest.raises(KeyError, match="unknown session: unknown"):
            store.events("unknown")


def test_commit_atomic_cas_and_stale_writer_protection(tmp_path: Path) -> None:
    """Atomic CAS commit validates sequence, run ID, and active revision, rejecting stale writers."""
    db_path = tmp_path / "cas.sqlite3"
    with SqliteStore(db_path) as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-cas", "/ws", rev_id)

        # 1. First valid commit
        draft_1 = EventDraft("core.user_message", "core", "user", {"turn": 1})
        draft_2 = EventDraft("tool.call", "core", "model", {"tool": "read"})
        session = store.commit(
            "sess-cas",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=(draft_1, draft_2),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 0},
            start_turn=True,
        )

        assert session.turn == 1
        assert session.status == "running"
        assert session.run_id == "run-1"
        assert session.last_event_sequence == 2

        events = store.events("sess-cas")
        assert len(events) == 2
        assert isinstance(events[0], StoredEvent)
        assert events[0].sequence == 1
        assert events[0].run_id == "run-1"
        assert events[0].event_type == "core.user_message"
        assert events[1].sequence == 2

        cp = store.checkpoint("sess-cas")
        assert isinstance(cp, Checkpoint)
        assert cp.kind == "ready"
        assert cp.run_id == "run-1"
        assert cp.last_event_sequence == 2
        assert cp.payload == {"call_index": 0}

        # 2. Advance session to sequence 3
        draft_3 = EventDraft("tool.completed", "host", "tool", {"result": "ok"})
        session = store.commit(
            "sess-cas",
            expected_sequence=2,
            expected_run_id="run-1",
            run_id="run-1",
            revision_id=rev_id,
            events=(draft_3,),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 1},
            start_turn=False,
        )
        assert session.turn == 1
        assert session.last_event_sequence == 3

        # 3. Stale writer: sequence mismatch (writer saw sequence 2, but DB is at 3)
        with pytest.raises(StoreConflict, match="sequence mismatch"):
            store.commit(
                "sess-cas",
                expected_sequence=2,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id,
                events=(EventDraft("stale.event", "source", "actor", {}),),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={},
            )

        # 4. Stale writer: run ID mismatch (writer expects old or wrong run ID)
        with pytest.raises(StoreConflict, match="run_id mismatch"):
            store.commit(
                "sess-cas",
                expected_sequence=3,
                expected_run_id="wrong-run",
                run_id="run-1",
                revision_id=rev_id,
                events=(),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={},
            )

        # 5. Stale writer: active revision mismatch
        rev_id_2 = store.put_revision({"plugins": ["files", "terminal"]})
        with pytest.raises(StoreConflict, match="active revision mismatch"):
            store.commit(
                "sess-cas",
                expected_sequence=3,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id_2,
                events=(),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={},
            )

        # 6. Non-existent session
        with pytest.raises(StoreConflict, match="does not exist"):
            store.commit(
                "sess-missing",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run-1",
                revision_id=rev_id,
                events=(),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={},
            )


def test_atomic_run_rotation_for_session_resume(tmp_path: Path) -> None:
    """A session can atomically rotate run ID from expected old run to new run upon resume."""
    db_path = tmp_path / "resume.sqlite3"
    with SqliteStore(db_path) as store:
        rev_id = store.put_revision({"rev": 1})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-resume", "/ws", rev_id)

        # Run 1 commits and pauses at approval_wait
        store.commit(
            "sess-resume",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("tool.approval_requested", "core", "model", {"call_id": "c1"}),),
            status=SessionStatus.WAITING,
            checkpoint_kind=CheckpointKind.APPROVAL_WAIT,
            checkpoint_payload={"approval_seq": 1},
            start_turn=True,
        )

        # Resume under Run 2: expected_run_id is 'run-1', run_id rotates to 'run-2'
        session = store.commit(
            "sess-resume",
            expected_sequence=1,
            expected_run_id="run-1",
            run_id="run-2",
            revision_id=rev_id,
            events=(EventDraft("user.approval_granted", "client", "user", {"call_id": "c1"}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"next": 0},
            start_turn=False,
        )
        assert session.run_id == "run-2"
        assert session.last_event_sequence == 2

        # A stale writer with expected_run_id="run-1" is now locked out
        with pytest.raises(StoreConflict, match="run_id mismatch"):
            store.commit(
                "sess-resume",
                expected_sequence=2,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id,
                events=(),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={},
            )


def test_restart_prefix_and_checkpoint_alignment(tmp_path: Path) -> None:
    """Restarting after crash preserves exact event sequence prefix and checkpoint alignment."""
    db_path = tmp_path / "restart.sqlite3"
    rev_id: str

    with SqliteStore(db_path) as store:
        rev_id = store.put_revision({"version": "p1"})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-rst", "/ws", rev_id)

        events_batch = tuple(EventDraft(f"event.{i}", "core", "model", {"index": i}) for i in range(1, 6))
        store.commit(
            "sess-rst",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=events_batch,
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"index": 5},
            start_turn=True,
        )

    # Re-open store as if new process started
    with SqliteStore(db_path) as restarted:
        sess = restarted.session("sess-rst")
        cp = restarted.checkpoint("sess-rst")
        assert cp is not None
        assert cp.last_event_sequence == sess.last_event_sequence == 5

        # Querying prefix after sequence 2 yields events 3, 4, 5
        tail_events = restarted.events("sess-rst", after_sequence=2)
        assert len(tail_events) == 3
        assert [e.sequence for e in tail_events] == [3, 4, 5]
        assert [e.payload["index"] for e in tail_events] == [3, 4, 5]

        # Querying after checkpoint sequence yields no events
        assert restarted.events("sess-rst", after_sequence=cp.last_event_sequence) == ()


def test_full_rollback_on_write_failure(tmp_path: Path) -> None:
    """A commit failure midway (duplicate staged continuation id) rolls back appends and session updates."""
    db_path = tmp_path / "rollback.sqlite3"
    with SqliteStore(db_path) as store:
        rev_id = store.put_revision({"v": 1})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-rb", "/ws", rev_id)

        # Baseline commit: 1 event
        store.commit(
            "sess-rb",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("initial", "core", "user", {}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"step": 1},
            start_turn=True,
        )

        # Attempt commit with a duplicate staged continuation id; the primary-key
        # violation must roll back the event appends and session projection together.
        duplicate = StagedContinuationDraft(
            continuation_id="duplicate-continuation",
            owner="probe",
            source="probe",
            payload={"kind": "duplicate"},
        )
        with pytest.raises(StoreConflict, match="already exists"):
            store.commit_staged(
                "sess-rb",
                expected_sequence=1,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id,
                events=(
                    EventDraft("ev-2", "core", "model", {}),
                    EventDraft("ev-3", "core", "model", {}),
                ),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"step": 2},
                staged_continuations=(duplicate, duplicate),
            )

        # Verify full rollback: session remains at seq 1, events table only has 1 event
        sess = store.session("sess-rb")
        assert sess.last_event_sequence == 1
        assert len(store.events("sess-rb")) == 1

        cp = store.checkpoint("sess-rb")
        assert cp is not None
        assert cp.last_event_sequence == 1
        assert cp.payload == {"step": 1}

        # Next valid commit succeeds cleanly
        store.commit(
            "sess-rb",
            expected_sequence=1,
            expected_run_id="run-1",
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("ev-2-valid", "core", "model", {}),),
            status=SessionStatus.COMPLETED,
            checkpoint_kind=CheckpointKind.TERMINAL,
            checkpoint_payload={"done": True},
        )
        assert store.session("sess-rb").last_event_sequence == 2
        assert len(store.events("sess-rb")) == 2


def test_store_close_and_context_manager(tmp_path: Path) -> None:
    """Closing the store terminates its SQLite connection and refuses further operations."""
    db_path = tmp_path / "closed.sqlite3"
    store = SqliteStore(db_path)
    rev_id = store.put_revision({"a": 1})
    store.record_workspace_revision("/ws", rev_id)
    store.create_session("sess-c", "/ws", rev_id)
    store.close()

    with pytest.raises(StorageError, match="store is closed"):
        store.put_revision({"a": 2})

    with pytest.raises(StorageError, match="store is closed"):
        store.session("sess-c")

    with pytest.raises(StorageError, match="store is closed"):
        store.events("sess-c")

    with pytest.raises(StorageError, match="store is closed"):
        store.checkpoint("sess-c")

    # Double close is safe
    store.close()


def test_store_can_commit_from_a_run_worker_thread(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "worker.sqlite3") as store:
        revision_id = store.put_revision({"plugin": "read"})
        store.record_workspace_revision("/workspace", revision_id)
        store.create_session("worker", "/workspace", revision_id)
        with ThreadPoolExecutor(max_workers=1) as worker:
            committed = worker.submit(
                store.commit,
                "worker",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run",
                revision_id=revision_id,
                events=(EventDraft("observation", "tool", "model", {"value": 42}),),
                status=SessionStatus.COMPLETED,
                checkpoint_kind=CheckpointKind.TERMINAL,
                checkpoint_payload={"last": 42},
            ).result(timeout=5)
        assert committed.last_event_sequence == 1
        assert store.events("worker")[0].payload["value"] == 42
        cp = store.checkpoint("worker")
        assert cp is not None
        assert cp.payload["last"] == 42


def _payload_of_size(size: int) -> dict[str, object]:
    """Build a payload whose canonical JSON is exactly `size` bytes (`{"pad":"<pad>"}`)."""
    pad = size - len('{"pad":""}')
    assert pad >= 0
    return {"pad": "x" * pad}


def test_provider_intent_decodes_once_on_demand_even_after_store_closes(tmp_path: Path) -> None:
    body = {"provider": "test", "request_window": {"segments": [{"characters": 123}]}}
    with SqliteStore(tmp_path / "intent.db") as store:
        rev = store.put_revision({})
        store.record_workspace_revision("/ws", rev)
        store.create_session("s", "/ws", rev)
        store.commit_staged(
            "s",
            run_id="run",
            revision_id=rev,
            events=(EventDraft(EventType.PROVIDER_INTENT, "core", "core", body),),
            status=SessionStatus.COMPLETED,
        )
        with patch("voidcode.core.storage._rows.json", wraps=json) as decoder:
            (event,) = store.events("s")
            assert event.sequence == 1 and event.event_type == EventType.PROVIDER_INTENT
            decoder.loads.assert_not_called()

    with patch("voidcode.core.storage._rows.json", wraps=json) as decoder:
        payload = event.payload
        assert payload.get("provider") == "test"
        assert len(payload) == 2
        assert canonical_json(payload) == canonical_json(body)
        window = event.object_field("request_window")
        assert window["segments"] == ({"characters": 123},)
        assert window is payload["request_window"]
        assert isinstance(window, MappingProxyType) and isinstance(payload, MappingProxyType)
        assert payload.copy() == payload
        decoder.loads.assert_called_once_with(canonical_json(body))


@pytest.mark.parametrize(("kind", "raw"), [(EventType.PROVIDER_INTENT, "[]"), (EventType.MODEL_TURN, "null")])
def test_event_reader_rejects_non_object_before_field_access(tmp_path: Path, kind: EventType, raw: str) -> None:
    with SqliteStore(tmp_path / "malformed.db") as store:
        rev = store.put_revision({})
        store.record_workspace_revision("/ws", rev)
        store.create_session("s", "/ws", rev)
        store._connection.execute(
            "INSERT INTO session_events VALUES ('s', 1, 'run', ?, 'core', 'core', ?, ?, ?)",
            (kind, rev, raw, len(raw)),
        )
        with pytest.raises(StorageError, match="event 1 payload must be an object"):
            store.events("s")
        with pytest.raises(StorageError, match="event 1 payload must be an object"):
            store.event_views("s", after_sequence=0, limit=1, payload_budget=64)
        (header,) = store.event_views("s", after_sequence=0, limit=1, payload_budget=None)
        assert header.payload is None and not header.payload_truncated


def test_event_views_read_headers_without_payloads_and_charge_only_returned_bytes(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "views.db") as store:
        rev = store.put_revision({})
        store.record_workspace_revision("/ws", rev)
        store.create_session("s", "/ws", rev)
        payloads = ({"n": 1}, _payload_of_size(100), _payload_of_size(200), _payload_of_size(90), {"a": [1]})
        store.commit_staged(
            "s",
            run_id="run",
            revision_id=rev,
            events=tuple(EventDraft("plugin.sample", "sample", "model", payload) for payload in payloads),
            status=SessionStatus.COMPLETED,
        )

        def deny_payload(action: int, table: str | None, column: str | None, *_: object) -> int:
            if action == sqlite3.SQLITE_READ and table == "session_events" and column == "payload_json":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store._connection.set_authorizer(deny_payload)
        try:
            headers = store.event_views("s", after_sequence=1, limit=2, payload_budget=None)
        finally:
            store._connection.set_authorizer(None)
        assert [view.sequence for view in headers] == [2, 3]
        assert all(view.payload is None and not view.payload_truncated for view in headers)
        assert (headers[0].event_type, headers[0].run_id, headers[0].revision_id, headers[0].source, headers[0].actor) == (
            "plugin.sample",
            "run",
            rev,
            "sample",
            "model",
        )

        first, oversized, too_late, last = store.event_views("s", after_sequence=1, limit=4, payload_budget=109)
        assert first.payload == payloads[1] and not first.payload_truncated
        assert oversized.payload_truncated and oversized.payload == {"truncated": True, "original_bytes": 200}
        assert too_late.payload_truncated and too_late.payload == {"truncated": True, "original_bytes": 90}
        assert last.payload == {"a": (1,)} and not last.payload_truncated


def test_commit_staged_rejects_oversized_event_payload_atomically(tmp_path: Path) -> None:
    """An event past the committed-event bound fails the whole commit visibly, writing nothing."""
    payload = _payload_of_size(MAX_COMMITTED_EVENT_BYTES + 1)
    assert len(canonical_json(payload).encode("utf-8")) == MAX_COMMITTED_EVENT_BYTES + 1
    with SqliteStore(tmp_path / "guard.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-guard", "/ws", rev_id)
        store.commit_staged(
            "sess-guard",
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("core.user_message", "core", "user", {"turn": 1}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 0},
        )
        with pytest.raises(StoreConflict, match=f"{MAX_COMMITTED_EVENT_BYTES + 1} bytes.*{MAX_COMMITTED_EVENT_BYTES}-byte"):
            store.commit_staged(
                "sess-guard",
                expected_sequence=1,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id,
                events=(EventDraft("tool.completed", "host", "tool", payload),),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"call_index": 1},
            )
        assert store.session("sess-guard").last_event_sequence == 1
        assert len(store.events("sess-guard")) == 1
        cp = store.checkpoint("sess-guard")
        assert cp is not None
        assert cp.payload == {"call_index": 0}


def test_commit_accepts_event_payload_at_bound(tmp_path: Path) -> None:
    """A payload of exactly the bound commits through the `commit` wrapper unchanged."""
    payload = _payload_of_size(MAX_COMMITTED_EVENT_BYTES)
    assert len(canonical_json(payload).encode("utf-8")) == MAX_COMMITTED_EVENT_BYTES
    with SqliteStore(tmp_path / "bound.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-bound", "/ws", rev_id)
        session = store.commit(
            "sess-bound",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("tool.completed", "host", "tool", payload),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 0},
        )
        assert session.last_event_sequence == 1
        assert store.events("sess-bound")[0].payload == payload


def test_enqueue_continuation_rejects_oversized_payload_without_writing(tmp_path: Path) -> None:
    """An oversized continuation fails visibly before any row — including its budget row — is written."""
    payload = _payload_of_size(MAX_CONTINUATION_PAYLOAD_BYTES + 1)
    assert len(canonical_json(payload).encode("utf-8")) == MAX_CONTINUATION_PAYLOAD_BYTES + 1
    with SqliteStore(tmp_path / "cont-guard.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-cont", "/ws", rev_id)
        with pytest.raises(StoreConflict, match=f"{MAX_CONTINUATION_PAYLOAD_BYTES + 1} bytes.*{MAX_CONTINUATION_PAYLOAD_BYTES}-byte"):
            store.enqueue_continuation("cont-big", "owner", "sess-cont", "plugin.owner", "run-1", rev_id, payload, root_id="root-1", root_budget=5)
        assert store.pending_continuations("sess-cont", limit=10) == ()
        assert store.root_budget_state("root-1") is None


def test_enqueue_continuation_accepts_payload_at_bound(tmp_path: Path) -> None:
    """A continuation payload of exactly the bound queues and reads back unchanged."""
    payload = _payload_of_size(MAX_CONTINUATION_PAYLOAD_BYTES)
    assert len(canonical_json(payload).encode("utf-8")) == MAX_CONTINUATION_PAYLOAD_BYTES
    with SqliteStore(tmp_path / "cont-bound.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-cont", "/ws", rev_id)
        cid = store.enqueue_continuation("cont-edge", "owner", "sess-cont", "plugin.owner", "run-1", rev_id, payload, root_id="root-1")
        assert cid == "cont-edge"
        (record,) = store.pending_continuations("sess-cont", limit=10)
        assert record.payload == payload


def test_commit_staged_rejects_oversized_staged_continuation_atomically(tmp_path: Path) -> None:
    """An oversized staged continuation fails the whole commit: no events, rows, or checkpoint moves."""
    payload = _payload_of_size(MAX_CONTINUATION_PAYLOAD_BYTES + 1)
    with SqliteStore(tmp_path / "staged-cont-guard.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-staged", "/ws", rev_id)
        store.commit_staged(
            "sess-staged",
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("core.user_message", "core", "user", {"turn": 1}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 0},
        )
        with pytest.raises(StoreConflict, match=f"{MAX_CONTINUATION_PAYLOAD_BYTES + 1} bytes.*{MAX_CONTINUATION_PAYLOAD_BYTES}-byte"):
            store.commit_staged(
                "sess-staged",
                expected_sequence=1,
                expected_run_id="run-1",
                run_id="run-1",
                revision_id=rev_id,
                events=(EventDraft("tool.completed", "host", "tool", {"ok": True}),),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"call_index": 1},
                staged_continuations=(
                    StagedContinuationDraft(continuation_id="staged-big", owner="owner", source="plugin.owner", payload=payload, root_id="root-1"),
                ),
            )
        assert store.session("sess-staged").last_event_sequence == 1
        assert len(store.events("sess-staged")) == 1
        assert store.pending_continuations("sess-staged", limit=10) == ()
        cp = store.checkpoint("sess-staged")
        assert cp is not None
        assert cp.payload == {"call_index": 0}


def test_commit_staged_accepts_staged_continuation_at_bound(tmp_path: Path) -> None:
    """A staged continuation of exactly the bound commits with its turn unchanged."""
    payload = _payload_of_size(MAX_CONTINUATION_PAYLOAD_BYTES)
    with SqliteStore(tmp_path / "staged-cont-bound.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-staged", "/ws", rev_id)
        store.commit_staged(
            "sess-staged",
            run_id="run-1",
            revision_id=rev_id,
            events=(EventDraft("core.user_message", "core", "user", {"turn": 1}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"call_index": 0},
            staged_continuations=(
                StagedContinuationDraft(continuation_id="staged-edge", owner="owner", source="plugin.owner", payload=payload, root_id="root-1"),
            ),
        )
        assert store.session("sess-staged").last_event_sequence == 1
        (record,) = store.pending_continuations("sess-staged", limit=10)
        assert record.continuation_id == "staged-edge"
        assert record.payload == payload


def test_create_child_session_rejects_oversized_birth_label(tmp_path: Path) -> None:
    """An oversized birth label fails visibly and creates no child session; labels must be text."""
    with SqliteStore(tmp_path / "label-guard.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-parent", "/ws", rev_id)
        with pytest.raises(ValueError, match="1 KiB"):
            store.create_child_session(
                "child-big",
                "/ws",
                rev_id,
                parent_session_id="sess-parent",
                root_session_id="sess-parent",
                depth=1,
                birth={"root_id": "root-1", "root_action_budget": None, "label": "x" * (MAX_CHILD_LABEL_BYTES + 1)},
            )
        with pytest.raises(KeyError):
            store.session("child-big")
        with pytest.raises(ValueError, match="1 KiB"):
            store.create_child_session(
                "child-typed",
                "/ws",
                rev_id,
                parent_session_id="sess-parent",
                root_session_id="sess-parent",
                depth=1,
                birth={"root_id": "root-1", "root_action_budget": None, "label": 123},
            )


def test_create_child_session_accepts_birth_label_at_bound(tmp_path: Path) -> None:
    """A birth label of exactly the bound lands in the birth row unchanged."""
    label = "x" * MAX_CHILD_LABEL_BYTES
    assert len(label.encode("utf-8")) == MAX_CHILD_LABEL_BYTES
    with SqliteStore(tmp_path / "label-bound.sqlite3") as store:
        rev_id = store.put_revision({"plugins": ["files"]})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-parent", "/ws", rev_id)
        record = store.create_child_session(
            "child-edge",
            "/ws",
            rev_id,
            parent_session_id="sess-parent",
            root_session_id="sess-parent",
            depth=1,
            birth={"root_id": "root-1", "root_action_budget": None, "label": label},
        )
        assert record.last_event_sequence == 1
        (birth,) = store.events("child-edge")
        assert birth.payload["label"] == label


def test_corrupt_closed_state_columns_fail_with_typed_storage_error(tmp_path: Path) -> None:
    """Rows outside the declared status/kind sets are rejected at decode, not compared as text."""
    with SqliteStore(tmp_path / "corrupt-state.sqlite3") as store:
        rev_id = store.put_revision({"plugins": []})
        store.record_workspace_revision("/ws", rev_id)
        store.create_session("sess-corrupt", "/ws", rev_id)
        store.commit(
            "sess-corrupt",
            expected_sequence=0,
            expected_run_id=None,
            run_id="run-corrupt",
            revision_id=rev_id,
            events=(EventDraft("initial", "core", "user", {}),),
            status=SessionStatus.RUNNING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"step": 1},
        )

        store._connection.execute("PRAGMA ignore_check_constraints = ON")
        store._connection.execute("UPDATE sessions SET status = 'bogus' WHERE session_id = 'sess-corrupt'")
        with pytest.raises(StoredValueError, match="unknown status 'bogus'"):
            store.session("sess-corrupt")

        store._connection.execute("UPDATE sessions SET status = 'running' WHERE session_id = 'sess-corrupt'")
        store._connection.execute("UPDATE checkpoints SET kind = 'bogus' WHERE session_id = 'sess-corrupt'")
        with pytest.raises(StoredValueError, match="unknown kind 'bogus'"):
            store.checkpoint("sess-corrupt")

        store._connection.execute("UPDATE checkpoints SET kind = 'ready' WHERE session_id = 'sess-corrupt'")
        store.enqueue_continuation(
            "cont-corrupt",
            "probe",
            "sess-corrupt",
            "probe",
            "run-corrupt",
            rev_id,
            {"kind": "probe"},
            root_id="root-corrupt",
        )
        store._connection.execute("UPDATE continuations SET status = 'bogus' WHERE continuation_id = 'cont-corrupt'")
        with pytest.raises(StoredValueError, match="unknown status 'bogus'"):
            store.continuation_status("cont-corrupt")


def test_sessions_page_is_bounded_and_strictly_keyset_ordered(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "sessions-page.sqlite3") as store:
        revision = store.put_revision({"plugins": []})
        store.record_workspace_revision("/workspace", revision)
        for session_id in ("sess-z", "sess-a", "sess-d", "sess-b", "sess-c"):
            store.create_session(session_id, "/workspace", revision)
        store.record_workspace_revision("/other", revision)
        store.create_session("sess-other", "/other", revision)

        first = store.sessions_page("/workspace", None, 2)
        second = store.sessions_page("/workspace", first[-1].session_id, 2)
        third = store.sessions_page("/workspace", second[-1].session_id, 2)
        assert [session.session_id for session in (*first, *second, *third)] == [
            "sess-a",
            "sess-b",
            "sess-c",
            "sess-d",
            "sess-z",
        ]
        assert store.sessions_page("/workspace", "sess-z", 2) == ()
        assert store.sessions_page("/workspace", None, 256)[-1].session_id == "sess-z"
        assert store.sessions_page("/other", None, 2)[0].session_id == "sess-other"
        with pytest.raises(ValueError, match="between 1 and 256"):
            store.sessions_page("/workspace", None, 257)
        with pytest.raises(ValueError, match="between 1 and 256"):
            store.sessions_page("/workspace", None, 0)


def _suspended_action() -> BackgroundAction:
    return BackgroundAction(
        action_id="a1",
        owner="probe",
        payload={"kind": "foreground_composition", "draft": {"action": "collect"}},
        root_id="original-root",
        root_action_budget=3,
        visible_tools=("read",),
        readonly=True,
        idempotency_key="once",
    )


def test_failed_park_rolls_back_action_events_and_root_budget(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({})
        store.record_workspace_revision("/ws", revision)
        original = store.create_session("s", "/ws", revision)
        action = _suspended_action()
        with pytest.raises(StoreConflict, match="checkpoint binding"):
            store.commit_staged(
                "s",
                run_id="run",
                revision_id=revision,
                events=(EventDraft(EventType.TOOL_INTENT, "core", "model", {}),),
                status=SessionStatus.WAITING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"composition_id": action.action_id},
                checkpoint_bindings=(CheckpointBinding("composition_sequence", EventType.COMPOSITION_REQUESTED),),
                root_reservation=(action.root_id, action.root_action_budget),
                background_action=action,
            )
        assert store.session("s") == original
        assert store.events("s") == () and store.checkpoint("s") is None
        assert store.background_action(action.action_id) is None
        assert store.root_budget_state(action.root_id) is None
        assert store.claim_background_action(workspace="/ws", claim_identity={}) is None


def test_background_retry_preserves_captured_authority_across_restart(tmp_path: Path) -> None:
    database = tmp_path / "store.db"
    action = _suspended_action()
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision("/ws", revision)
        store.create_session("s", "/ws", revision)
        store.commit_staged(
            "s",
            run_id="run",
            revision_id=revision,
            events=(EventDraft(EventType.COMPOSITION_REQUESTED, "core", "model", {"composition_id": action.action_id}),),
            status=SessionStatus.WAITING,
            checkpoint_kind=CheckpointKind.READY,
            checkpoint_payload={"composition_id": action.action_id},
            checkpoint_bindings=(CheckpointBinding("composition_sequence", EventType.COMPOSITION_REQUESTED),),
            root_reservation=(action.root_id, action.root_action_budget),
            background_action=action,
            staged_continuations=(
                StagedContinuationDraft("model", action.owner, "probe", {}, idempotency_key=action.idempotency_key, root_id=action.root_id),
            ),
        )

        def retry(draft: BackgroundAction) -> None:
            store.commit_staged("s", run_id="run", revision_id=revision, events=(), status=SessionStatus.WAITING, background_action=draft)

        retry(action)
        for changed in (
            replace(action, root_id="other"),
            replace(action, root_action_budget=None),
            replace(action, visible_tools=("write",)),
            replace(action, readonly=False),
            replace(action, payload={"kind": "changed"}),
        ):
            with pytest.raises(StoreConflict, match="idempotency key"):
                retry(changed)
        assert len(store.pending_background_actions("s")) == 1
        assert [row.continuation_id for row in store.pending_continuations("s")] == ["model"]
        store.commit_staged(
            "s",
            run_id="run",
            revision_id=revision,
            events=(),
            status=SessionStatus.WAITING,
            root_budget_grant=RootBudgetGrant(action.root_id, 2, "add"),
        )
    with SqliteStore(database) as recovered:
        assert recovered.root_budget_state(action.root_id) == (5, 1)
        claimed = recovered.claim_background_action(workspace="/ws", claim_identity={"worker": "recovery"})
        assert claimed is not None
        assert claimed.action_id == action.action_id and claimed.revision_id == revision
        assert claimed.root_id == "original-root" and claimed.root_action_budget == 3
        assert claimed.visible_tools == ("read",) and claimed.readonly
        assert claimed.payload == action.payload
        assert recovered.claim_background_action(workspace="/ws", claim_identity={}) is None
        recovered.complete_background_action(claimed.action_id, status=ContinuationStatus.COMPLETED)
        recovered.commit_staged("s", run_id="run", revision_id=revision, events=(), status=SessionStatus.WAITING, background_action=action)
        assert recovered.pending_background_actions("s") == ()


def test_background_claim_refuses_missing_finite_root(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({})
        store.record_workspace_revision("/ws", revision)
        store.create_session("s", "/ws", revision)
        store.commit_staged("s", run_id="r", revision_id=revision, events=(), status=SessionStatus.WAITING, background_action=_suspended_action())
        with pytest.raises(StoreConflict, match="lost its captured finite root"):
            store.claim_background_action(workspace="/ws", claim_identity={})
        assert store.pending_background_actions("s")[0].status is ContinuationStatus.PENDING


def test_event_prefix_cache_slices_extends_and_invalidates_on_external_write(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    with SqliteStore(db_path) as store, SqliteStore(db_path) as peer:
        rev = store.put_revision({})
        store.record_workspace_revision("/ws", rev)
        store.create_session("s", "/ws", rev)
        drafts = tuple(EventDraft("plugin.item", "src", "user", {"i": i}) for i in range(1, 5))
        store.commit_staged("s", run_id="r1", revision_id=rev, events=drafts[:2], status=SessionStatus.IDLE)
        first = store.events("s", limit=2)
        assert [e.sequence for e in first] == [1, 2]
        assert isinstance(first, tuple)
        assert store.events("s", after_sequence=0, limit=2) == first
        assert [e.sequence for e in store.events("s", after_sequence=0, limit=1, until_sequence=2)] == [1]
        assert [e.sequence for e in store.events("s", after_sequence=-1, limit=1)] == [1]

        # Extending from an external connection bumps PRAGMA data_version and invalidates the cache.
        peer.commit_staged("s", run_id="r2", revision_id=rev, events=drafts[2:], status=SessionStatus.IDLE)
        combined = store.events("s", after_sequence=0, limit=4)
        assert [e.sequence for e in combined] == [1, 2, 3, 4]
        assert [e.sequence for e in store.events("s", after_sequence=1, limit=2)] == [2, 3]
        assert store.events("s", after_sequence=3, limit=1)[0].sequence == 4

        # Same-connection append past a cached prefix fetches only the tail.
        store.commit_staged(
            "s", run_id="r3", revision_id=rev, events=(EventDraft("plugin.item", "src", "user", {"i": 5}),), status=SessionStatus.IDLE
        )
        assert [e.sequence for e in store.events("s", after_sequence=2, limit=3)] == [3, 4, 5]
