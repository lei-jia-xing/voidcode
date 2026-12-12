"""Generic pending lifecycle: spec registry, park commit, settlement tail, expiry sweep."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from voidcode.core.engine._turn_contracts import CoreResult
from voidcode.core.engine.pending import (
    PENDING_SPECS,
    PendingKind,
    SettlementHooks,
    commit_pending_park,
    finish_resumed_settlement,
    publish_resumed_child,
    sweep_pending,
)
from voidcode.core.events import EventType, child_completion_notice_id
from voidcode.core.storage.store import CheckpointKind, SessionStatus


def test_pending_specs_cover_all_four_park_kinds() -> None:
    assert set(PENDING_SPECS) == {PendingKind.APPROVAL, PendingKind.ASK, PendingKind.FOREGROUND, PendingKind.CONFIRMATION}
    approval = PENDING_SPECS[PendingKind.APPROVAL]
    assert approval.event_type is EventType.APPROVAL_REQUESTED
    assert approval.checkpoint_kind is CheckpointKind.APPROVAL_WAIT
    assert approval.binding_field == "approval_sequence"
    assert PENDING_SPECS[PendingKind.ASK].binding_field == "ask_sequence"
    assert PENDING_SPECS[PendingKind.FOREGROUND].binding_field == "composition_sequence"
    confirmation = PENDING_SPECS[PendingKind.CONFIRMATION]
    assert confirmation.event_type is EventType.CONFIRMATION_REQUESTED
    assert confirmation.checkpoint_kind is None and confirmation.binding_field is None


@dataclass
class _RecordingCommitHost:
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    kwargs: list[dict[str, Any]] = field(default_factory=list)

    def commit(self, execution: Any, status: Any, kind: Any, *events: Any, **kwargs: Any) -> tuple:
        self.calls.append((execution, status, kind, events))
        self.kwargs.append(kwargs)
        return ()


def test_commit_pending_park_commits_waiting_with_spec_binding() -> None:
    host = _RecordingCommitHost()
    execution = SimpleNamespace(session_id="s1")
    made: list[Any] = []

    def make_result(envelope: Any) -> CoreResult:
        made.append(envelope)
        return CoreResult(session_id="s1", run_id="r1", revision_id="rev", status=SessionStatus.WAITING, pending_ask=envelope)

    result = commit_pending_park(
        host,  # type: ignore[arg-type]
        execution,  # type: ignore[arg-type]
        PENDING_SPECS[PendingKind.ASK],
        {"request": {"id": "a1"}},
        actor="model",
        make_result=make_result,
    )
    _execution, status, kind, events = host.calls[0]
    assert status is SessionStatus.WAITING
    assert kind is CheckpointKind.READY
    assert events[0].event_type is EventType.ASK_REQUESTED
    assert events[0].payload == {"request": {"id": "a1"}}
    assert host.kwargs[0]["checkpoint_bindings"] == (("ask_sequence", EventType.ASK_REQUESTED),)
    assert made == [{"request": {"id": "a1"}}]
    assert result.pending_ask == {"request": {"id": "a1"}}


def _result(status: SessionStatus) -> CoreResult:
    return CoreResult(session_id="child", run_id="run-1", revision_id="rev", status=status, output="done")


def _hooks(published: list[dict[str, Any]], calls: list[str]) -> SettlementHooks:
    store = SimpleNamespace(session=lambda sid: SimpleNamespace(session_id=sid, parent_session_id="parent"), events=lambda sid, **kw: ())
    return SettlementHooks(
        store=store,  # type: ignore[arg-type]
        notify_requested=lambda session, events: True,
        publish_child_terminal=lambda *args, **kwargs: published.append({"args": args, "kwargs": kwargs}),
        deliver_child_notice=lambda parent, notice: calls.append(f"deliver:{notice}"),
        drain_deferred=lambda: calls.append("deferred"),
        drain_background=lambda: calls.append("background"),
        drive_pending=lambda: calls.append("drive_pending"),
        notify_child_state_changed=lambda: calls.append("notify"),
    )


def test_publish_resumed_child_publishes_terminal_and_returns_notice() -> None:
    published: list[dict[str, Any]] = []
    hooks = _hooks(published, [])
    session = SimpleNamespace(session_id="child", parent_session_id="parent")
    notice = publish_resumed_child(hooks, session, _result(SessionStatus.COMPLETED))  # type: ignore[arg-type]
    assert notice == ("parent", child_completion_notice_id("parent", "child", "run-1"))
    assert published[0]["args"][:2] == ("parent", "child")
    assert published[0]["kwargs"]["deliver"] is False


def test_publish_resumed_child_skips_non_terminal_and_root_sessions() -> None:
    published: list[dict[str, Any]] = []
    hooks = _hooks(published, [])
    waiting = _result(SessionStatus.WAITING)
    child = SimpleNamespace(session_id="child", parent_session_id="parent")
    root = SimpleNamespace(session_id="root", parent_session_id=None)
    assert publish_resumed_child(hooks, child, waiting) is None  # type: ignore[arg-type]
    assert publish_resumed_child(hooks, root, _result(SessionStatus.COMPLETED)) is None  # type: ignore[arg-type]
    assert published == []


def test_finish_resumed_settlement_drains_in_order() -> None:
    calls: list[str] = []
    hooks = _hooks([], calls)
    session = SimpleNamespace(session_id="child", parent_session_id="parent")
    finish_resumed_settlement(hooks, session=session, notice=("parent", "n1"))  # type: ignore[arg-type]
    assert calls == ["deliver:n1", "deferred", "background", "drive_pending", "notify"]


def test_sweep_pending_isolates_failures_and_stops_when_closed() -> None:
    settled: list[str] = []

    def settle(candidate: str) -> None:
        if candidate == "bad":
            raise RuntimeError("boom")
        settled.append(candidate)

    sweep_pending(["a", "bad", "b"], settle, is_closed=lambda: False, label="test", describe=str)
    assert settled == ["a", "b"]

    closed = iter([False, True])
    sweep_pending(["a", "b", "c"], settle, is_closed=lambda: next(closed), label="test", describe=str)
    assert settled == ["a", "b", "a"]
