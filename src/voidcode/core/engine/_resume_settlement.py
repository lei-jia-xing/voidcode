"""Validate resume authority, publish child outcomes, and drain work after unlocking."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from ...sdk.hooks import StopCause
from ...sdk.json_values import json_wire_object
from ...sdk.services import BudgetExhaustion
from ..child_contracts import ChildRunStatus
from ..delegation import _child_run_status, _terminal_run_result
from ..events import child_completion_notice_id
from ..execution import _Cursor
from ..storage.store import Checkpoint, SessionRecord, SqliteStore, StoreConflict, StoredEvent

if TYPE_CHECKING:
    from ._turn_contracts import CoreResult


class ResumeSettlementHost(Protocol):
    @property
    def store(self) -> SqliteStore: ...

    def captured_child_root_id(self, session_id: str) -> str: ...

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
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...

    def drive_pending(self, session_id: str, *, limit: int = 32) -> None: ...

    def notify_child_state_changed(self) -> None: ...


def resume_cursor(host: ResumeSettlementHost, session: SessionRecord, checkpoint: Checkpoint) -> _Cursor:
    """Resume only under the parked root and, for children, the immutable birth identity."""
    if "initial_root_budget" not in checkpoint.payload:
        raise ValueError("checkpoint has no captured root budget state")
    cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
    if not cursor.root_id or "\0" in cursor.root_id:
        raise ValueError("checkpoint has no captured root action identity")
    if session.parent_session_id is not None and host.captured_child_root_id(session.session_id) != cursor.root_id:
        raise StoreConflict("checkpoint root action identity does not match the child's captured birth authorization")
    root_state = host.store.root_budget_state(cursor.root_id)
    if cursor.initial_root_budget is None:
        if root_state is not None:
            raise StoreConflict("checkpoint captured an uncapped root with a finite budget row")
    elif root_state is None or root_state[0] < cursor.initial_root_budget:
        raise StoreConflict("checkpoint lost its captured finite root authorization")
    return cursor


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
    host.drive_pending(session.session_id)
    if session.parent_session_id is not None:
        host.notify_child_state_changed()
