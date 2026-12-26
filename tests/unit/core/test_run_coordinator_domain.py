"""Unit tests for run coordinator domain (RunCoordinator, _reserved_cancelled)."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import write_reload_plugin
from voidcode.core.cancellation import Cancellation
from voidcode.core.engine.run_coordinator import RunCoordinator, _reserved_cancelled
from voidcode.core.engine.turn_execution import CoreResult
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionRecord, SessionStatus, StoredEvent
from voidcode.sdk import RunAdmission


def test_reserved_cancelled_helper() -> None:
    # Event with RUN_INTERRUPTED and owner_cancel
    ev1 = StoredEvent(
        session_id="s1",
        sequence=1,
        run_id="r1",
        event_type=EventType.RUN_INTERRUPTED,
        source="core",
        actor="system",
        revision_id="rev1",
        payload={"stop_cause": "owner_cancel"},
    )
    assert _reserved_cancelled([ev1]) is True

    # Event with RUN_INTERRUPTED but different cause
    ev2 = StoredEvent(
        session_id="s1",
        sequence=1,
        run_id="r1",
        event_type=EventType.RUN_INTERRUPTED,
        source="core",
        actor="system",
        revision_id="rev1",
        payload={"stop_cause": "user_stop"},
    )
    assert _reserved_cancelled([ev2]) is False

    # Event of another type
    ev3 = StoredEvent(
        session_id="s1",
        sequence=1,
        run_id="r1",
        event_type=EventType.RUN_COMPLETED,
        source="core",
        actor="system",
        revision_id="rev1",
        payload={},
    )
    assert _reserved_cancelled([ev3]) is False


def test_run_coordinator_run_session_busy() -> None:
    host = MagicMock()
    host.closed = False
    host.revision_id = "rev-1"
    host.admits_fresh_work.return_value = False

    @contextmanager
    def mock_lock(sid: str) -> Generator[None]:
        yield

    host.session_lock.side_effect = mock_lock
    coordinator = RunCoordinator(host)

    sess = SessionRecord(
        session_id="s1",
        workspace="/tmp/ws",
        status=SessionStatus.INTERRUPTED,
        active_revision_id="rev-1",
        run_id="r0",
        turn=1,
        last_event_sequence=1,
    )
    host.store.session.return_value = sess

    with pytest.raises(ValueError, match="explicit resume"):
        coordinator.run("hello", session_id="s1")


def test_run_coordinator_run_success() -> None:
    host = MagicMock()
    host.closed = False
    host.revision_id = "rev-1"
    host.default_abort = Cancellation()
    host.admits_fresh_work.return_value = True

    @contextmanager
    def mock_lock(sid: str) -> Generator[None]:
        yield

    host.session_lock.side_effect = mock_lock
    coordinator = RunCoordinator(host)

    sess = SessionRecord(
        session_id="s1",
        workspace="/tmp/ws",
        status=SessionStatus.IDLE,
        active_revision_id="rev-1",
        run_id=None,
        turn=0,
        last_event_sequence=0,
    )
    host.store.session.return_value = sess
    host.store.events.return_value = ()
    host.turn_driver.drive.return_value = CoreResult(
        session_id="s1",
        run_id="r1",
        revision_id="rev-1",
        status=SessionStatus.COMPLETED,
        output="done",
    )

    initial = StoredEvent(
        session_id="s1",
        sequence=1,
        run_id="r1",
        event_type=EventType.USER_MESSAGE,
        source="client",
        actor="user",
        revision_id="rev-1",
        payload={"content": "hello", "trigger": "user"},
    )
    host.commit_pipeline.commit.return_value = (initial,)
    updates = []
    result = coordinator.run("hello", session_id="s1", on_update=updates.append)
    assert result.status == SessionStatus.COMPLETED
    assert result.admission == RunAdmission("s1", "r1", "rev-1", 1)
    assert updates == [result.admission, result]
    assert result.output == "done"
    host.cancellations.register_run.assert_called_once()
    host.cancellations.unregister_run.assert_called_once()


_SEED_FACT_METADATA = {
    "owner": "files",
    "effects": ["read"],
    "semantics": [],
    "model": "endpoint/exact-model",
    "error_kind": None,
    "has_retry_guidance": False,
    "reads": [],
    "changes": [],
    "resource_paths": [],
    "argument_bytes": 2,
    "result_bytes": 2,
    "truncated": False,
    "partial": False,
}


def _seed_long_session(core, session_id: str, *, with_settled_deferred: bool) -> None:
    core.create_session(session_id)
    drafts: list[EventDraft] = []
    for index in range(250):
        provider_seq = len(drafts) + 2
        drafts.extend(
            (
                EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": f"prompt {index}", "eligible_owners": []}),
                EventDraft(
                    EventType.PROVIDER_INTENT,
                    "core",
                    "model",
                    {"provider": "endpoint", "model": "endpoint/exact-model", "eligible_owners": []},
                ),
                EventDraft(
                    EventType.MODEL_TURN,
                    "provider",
                    "model",
                    {
                        "dispatch_sequence": provider_seq,
                        "provider": "endpoint",
                        "model": "endpoint/exact-model",
                        "result": {"output": f"reply {index}", "tool_calls": []},
                        "eligible_owners": [],
                    },
                ),
                EventDraft(
                    EventType.TOOL_COMPLETED,
                    "tool",
                    "model",
                    {
                        "call": {"tool_name": "read", "arguments": {}},
                        "result": {"status": "ok", "tool_name": "read"},
                        "fact_metadata": _SEED_FACT_METADATA,
                        "eligible_owners": [],
                    },
                ),
            )
        )
    if with_settled_deferred:
        deferred_seq = len(drafts) + 1
        drafts.append(
            EventDraft(
                EventType.TOOL_DEFERRED,
                "plugin",
                "plugin",
                {"request_id": "req-1", "result_delivery": "requester", "foreground_composition_id": "act-1"},
            )
        )
        drafts.append(
            EventDraft(
                EventType.TOOL_COMPLETED,
                "tool",
                "plugin",
                {
                    "deferred": True,
                    "request_id": "req-1",
                    "batch_sequence": deferred_seq,
                    "call": {"tool_name": "read", "arguments": {}},
                    "result": {"status": "ok", "tool_name": "read"},
                    "fact_metadata": _SEED_FACT_METADATA,
                    "eligible_owners": [],
                },
            )
        )
    core.store.commit_staged(
        session_id,
        expected_sequence=0,
        expected_run_id=None,
        revision_id=core.revision_id,
        run_id="seed-run",
        status=SessionStatus.COMPLETED,
        events=tuple(drafts),
    )


def test_startup_recovery_shares_single_deferred_snapshot_on_long_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core = open_core_for_test(tmp_path, auto_drain=False)
    _seed_long_session(core, "long-no-deferred", with_settled_deferred=False)
    _seed_long_session(core, "long-with-deferred", with_settled_deferred=True)

    full_reads: list[str] = []
    typed_reads: list[str] = []
    deferred_reads: list[tuple[str, int]] = []
    orig_events = core.store.events
    orig_by_types = core.store.events_by_types
    orig_deferred = core.store.deferred_tool_events

    def spy_events(session_id: str, *args: object, **kwargs: object):
        full_reads.append(session_id)
        return orig_events(session_id, *args, **kwargs)  # type: ignore[arg-type]

    def spy_by_types(session_id: str, *args: object, **kwargs: object):
        typed_reads.append(session_id)
        return orig_by_types(session_id, *args, **kwargs)  # type: ignore[arg-type]

    def spy_deferred(session_id: str, *args: object, **kwargs: object):
        rows = orig_deferred(session_id, *args, **kwargs)  # type: ignore[arg-type]
        deferred_reads.append((session_id, len(rows)))
        return rows

    monkeypatch.setattr(core.store, "events", spy_events)
    monkeypatch.setattr(core.store, "events_by_types", spy_by_types)
    monkeypatch.setattr(core.store, "deferred_tool_events", spy_deferred)

    core._run_coordinator.recover_pending_work()

    assert full_reads == []
    assert typed_reads == []
    assert dict(deferred_reads) == {"long-no-deferred": 0, "long-with-deferred": 2}
    assert len(deferred_reads) == 2


def test_drain_deferred_requests_rechecks_under_session_lock_before_loading_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core = open_core_for_test(tmp_path, auto_drain=False)
    _seed_long_session(core, "settled-session", with_settled_deferred=True)

    lock_events: list[str] = []
    orig_lock = core.session_lock

    @contextmanager
    def spy_lock(session_id: str, *, blocking: bool = True) -> Generator[None]:
        lock_events.append(f"enter:{session_id}")
        with orig_lock(session_id, blocking=blocking):
            yield
        lock_events.append(f"exit:{session_id}")

    full_reads: list[str] = []
    orig_events = core.store.events

    def spy_events(session_id: str, *args: object, **kwargs: object):
        full_reads.append(session_id)
        return orig_events(session_id, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(core, "session_lock", spy_lock)
    monkeypatch.setattr(core.store, "events", spy_events)

    core.drain_deferred_requests("settled-session")

    assert lock_events == ["enter:settled-session", "exit:settled-session"]
    assert full_reads == []


def test_idle_long_session_reloads_immediately_after_restart(tmp_path: Path) -> None:
    plugin_source = tmp_path / "plugin"
    write_reload_plugin(plugin_source, tool_output="v1")
    with loopback_server() as server:
        write_loopback_config(tmp_path / "workspace", server, plugin_source, plugin_id="reload-fixture")
        core = open_core_for_test(tmp_path)
        _seed_long_session(core, "idle-long", with_settled_deferred=True)
        core.close()

        write_reload_plugin(plugin_source, tool_output="v2")
        restarted = open_core_for_test(tmp_path)
        result = restarted.invoke_command("idle-long", "reload", {}, expected_revision=restarted.revision_id)
        assert result.status == "ok", result.error
        assert result.data is not None
        assert result.data["activated"] is True


@pytest.mark.parametrize("becomes_busy_after_lock", [False, True])
def test_run_coordinator_checks_admission_before_either_busy_queue_path(becomes_busy_after_lock: bool) -> None:
    host = MagicMock()
    host.default_abort = Cancellation()
    sess = SessionRecord(
        session_id="s1",
        workspace="/tmp/foreign",
        status=SessionStatus.WAITING,
        active_revision_id="rev-1",
        run_id="r1",
        turn=1,
        last_event_sequence=2,
    )
    host.check_session.side_effect = ValueError("session workspace or revision mismatch")

    @contextmanager
    def mock_lock(sid: str) -> Generator[None]:
        yield

    host.session_lock.side_effect = mock_lock
    if becomes_busy_after_lock:
        host.store.session.side_effect = [KeyError("not present"), sess]
    else:
        host.store.session.return_value = sess
    with pytest.raises(ValueError, match="workspace or revision mismatch"):
        RunCoordinator(host).run("never enqueue", session_id="s1")
    host.check_session.assert_called_once_with(sess)
    host.queue_followup.assert_not_called()
