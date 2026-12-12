"""Child outcome publication and post-resume drain ordering."""

from unittest.mock import MagicMock, call

from voidcode.core.engine._resume_settlement import ResumeSettlementHost, finish_resumed_settlement, publish_resumed_child
from voidcode.core.engine._turn_contracts import CoreResult
from voidcode.core.events import child_completion_notice_id
from voidcode.core.storage.store import SessionRecord, SessionStatus


def _session(parent_id: str | None = None) -> SessionRecord:
    return SessionRecord("child", "/workspace", SessionStatus.WAITING, "rev", "run-1", 1, 0, parent_session_id=parent_id)


def _result(status: SessionStatus) -> CoreResult:
    return CoreResult(session_id="child", run_id="run-1", revision_id="rev", status=status, output="done")


def test_publish_resumed_child_records_outcome_before_delivering_notice() -> None:
    host = MagicMock(spec=ResumeSettlementHost)
    session = _session("parent")
    host.store.session.return_value = session
    host.notify_requested.return_value = True
    notice = publish_resumed_child(host, session, _result(SessionStatus.COMPLETED))
    assert notice == ("parent", child_completion_notice_id("parent", "child", "run-1"))
    host.publish_child_terminal.assert_called_once_with(
        "parent",
        "child",
        run_id="run-1",
        status="completed",
        output="done",
        error=None,
        stop_cause=None,
        label="",
        notify=True,
        deliver=False,
        budget_exhaustion=None,
    )
    host.deliver_child_notice.assert_not_called()


def test_publish_resumed_child_skips_non_terminal_and_root_sessions() -> None:
    host = MagicMock(spec=ResumeSettlementHost)
    assert publish_resumed_child(host, _session("parent"), _result(SessionStatus.WAITING)) is None
    assert publish_resumed_child(host, _session(), _result(SessionStatus.COMPLETED)) is None
    host.publish_child_terminal.assert_not_called()


def test_finish_resumed_settlement_drains_in_order() -> None:
    host = MagicMock(spec=ResumeSettlementHost)
    finish_resumed_settlement(host, _session("parent"), ("parent", "n1"), foreground_composition_id="composition")
    assert host.mock_calls == [
        call.deliver_child_notice("parent", "n1"),
        call.drain_deferred_requests("child", foreground_composition_id="composition"),
        call.background_drain_pending("child"),
        call.drive_pending("child"),
        call.notify_child_state_changed(),
    ]
