"""Background-action driving, waiting, and deferred tool-request settlement."""

from __future__ import annotations

import threading

from ...sdk.hooks import StopCause
from ..background_actions import BackgroundActionWaitEntry
from ..storage.store import (
    ContinuationRecord,
)
from ._lifecycle import CoreLifecycle


class CoreBackground(CoreLifecycle):
    """Background-action driving, waiting, and deferred tool-request settlement."""

    def drive_background_action(self, claimed: ContinuationRecord, abort: threading.Event) -> None:
        """Delegate one claimed action to the background executor."""
        self._background_execution.drive(claimed, abort)

    def cancel_background_action(self, session_id: str, owner: str, action_id: str, reason: str = "owner cancellation") -> bool:
        """Cancel one owner action and only its own queued or in-flight tool requests."""
        return self._background.cancel_action(session_id, owner, action_id, reason)

    def wait_background_actions(
        self, session_id: str, *, action_id: str | None = None, timeout_seconds: float = 300.0
    ) -> tuple[BackgroundActionWaitEntry, ...]:
        """Wait until background actions settle and raise if any action failed."""
        return self._background.wait_actions(session_id, action_id=action_id, timeout_seconds=timeout_seconds)

    def background_abort_event(self, action_id: str) -> threading.Event | None:
        return self._background.abort_event(action_id)

    def background_stop_cause(self, action_id: str) -> StopCause:
        return self._background.stop_cause(action_id)

    def background_drain_pending(self, session_id: str) -> None:
        self._background_execution.drain_pending(session_id)

    def background_reconcile_lost(self, session_id: str) -> None:
        self._background_execution.reconcile_lost(session_id)

    def drain_background_pending(self, session_id: str) -> None:
        self._background_execution.drain_pending(session_id)

    def drive_pending(self, session_id: str, *, limit: int = 32) -> None:
        self._run_coordinator.drive_pending(session_id, limit=limit)

    _drive_pending = drive_pending
