"""Publish child outcomes under the session lock and drain work after release."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from ...sdk.hooks import StopCause
from ...sdk.services import BudgetExhaustion
from ..child_contracts import ChildRunStatus
from ..delegation import _child_run_status, _terminal_run_result
from ..events import child_completion_notice_id
from ..storage.store import SessionRecord, SqliteStore, StoredEvent

if TYPE_CHECKING:
    from ._turn_contracts import CoreResult


class ResumeSettlementHost(Protocol):
    @property
    def store(self) -> SqliteStore: ...

    def notify_requested(self, child_session: SessionRecord, events: Sequence[StoredEvent]) -> bool: ...

    def publish_child_terminal(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        run_id: str,
        status: ChildRunStatus,
        output: str | None,
        error: str | None,
        stop_cause: StopCause | None,
        label: str,
        notify: bool,
        deliver: bool,
        budget_exhaustion: BudgetExhaustion | None,
    ) -> None: ...

    def deliver_child_notice(self, parent_session_id: str, notice_id: str) -> None: ...

    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...

    def background_drain_pending(self, session_id: str) -> None: ...

    def drive_pending(self, session_id: str, *, limit: int = 32) -> None: ...

    def notify_child_state_changed(self) -> None: ...


def publish_resumed_child(host: ResumeSettlementHost, session: SessionRecord, result: CoreResult) -> tuple[str, str] | None:
    """Record a terminal child outcome and return the notice to deliver after unlocking."""
    parent_id = session.parent_session_id
    if parent_id is None or not _terminal_run_result(result):
        return None
    child_now = host.store.session(session.session_id)
    notify = host.notify_requested(child_now, host.store.events(session.session_id))
    host.publish_child_terminal(
        parent_id,
        session.session_id,
        run_id=result.run_id,
        status=_child_run_status(result),
        output=result.output,
        error=result.error,
        stop_cause=result.stop_cause,
        label="",
        notify=notify,
        deliver=False,
        budget_exhaustion=result.budget_exhaustion,
    )
    if notify:
        return parent_id, child_completion_notice_id(parent_id, session.session_id, result.run_id)
    return None


def finish_resumed_settlement(
    host: ResumeSettlementHost,
    session: SessionRecord,
    notice: tuple[str, str] | None,
    *,
    foreground_composition_id: str | None = None,
) -> None:
    if notice is not None:
        host.deliver_child_notice(*notice)
    host.drain_deferred_requests(session.session_id, foreground_composition_id=foreground_composition_id)
    host.background_drain_pending(session.session_id)
    host.drive_pending(session.session_id)
    if session.parent_session_id is not None:
        host.notify_child_state_changed()
