"""Background-action tool waits: the domain side of deferred background results.

The `BackgroundActionRegistry` owns claim/live/abort state and the driver loop. This
module owns what a *running* driver does while it waits for a tool request it queued:
reconcile lost waits after restart, drain still-owed tool requests for foreground
sessions, and turn one committed deferred result or cancellation into a
`ToolAwaitResult`. It never takes the session run lock: a background driver's commits
must not block (or be blocked by) a model turn.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence

from ..sdk.invocation import ToolContext
from ..sdk.services import PluginServices, ToolAwaitResult, ToolInvocationReceipt
from ._background_contexts import BackgroundContext, _ForegroundCompositionContext
from ._background_contracts import (
    BackgroundExecutionHost,
    BackgroundSnapshot,
    BackgroundToolContext,
    CancellationStatus,
    execution_from_payload,
    is_cancellation_status,
)
from ._background_driver import (
    cancel_foreground_service_process as _cancel_foreground_service_process,
)
from ._background_driver import (
    drive_background_action,
    drive_foreground_composition,
    invoke_driver_callback,
)
from ._background_waits import (
    await_deferred_tool,
    drain_pending_requests,
    reconcile_lost_requests,
    resolve_tool_outcome,
)
from ._background_waits import (
    terminal_request_ids as _terminal_request_ids,
)
from .background_actions import BackgroundActionRegistry
from .storage.store import ContinuationRecord, ContinuationStatus, StoredEvent

_CancellationStatus = CancellationStatus
_is_cancellation_status = is_cancellation_status
_execution_from_payload = execution_from_payload


class BackgroundExecution:
    """Reconcile, drain, and await background tool requests over durable events."""

    def __init__(self, host: BackgroundExecutionHost, background: BackgroundActionRegistry) -> None:
        self._host = host
        self._background = background

    def assert_wait_unleased(self) -> None:
        """Refuse waits from any active plugin lease or Core dispatch on this thread."""
        self._host.assert_background_wait_unleased()

    def cancel_foreground_service_process(self, context: _ForegroundCompositionContext, process_id: str) -> None:
        _cancel_foreground_service_process(self._host, context, process_id)

    def drive(self, claimed: ContinuationRecord, abort: threading.Event) -> None:
        """Run one claimed action's owner driver, then settle the row terminally."""
        drive_background_action(self, self._host, self._background, claimed, abort)

    def _drive_foreground_composition(
        self,
        claimed: ContinuationRecord,
        action: Mapping[str, object],
        abort: threading.Event,
        root_action_id: str,
        root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
    ) -> tuple[ContinuationStatus, str | None, bool]:
        return drive_foreground_composition(
            self,
            self._host,
            self._background,
            claimed,
            action,
            abort,
            root_action_id,
            root_budget,
            origin_visible_tools,
            origin_readonly,
        )

    def invoke[T](self, context: BackgroundContext | _ForegroundCompositionContext, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        """Run one background or foreground driver step under a fresh owner-bound lease."""
        return invoke_driver_callback(self._host, self._background, context, callback)

    @staticmethod
    def terminal_request_ids(events: Sequence[StoredEvent]) -> set[str]:
        return _terminal_request_ids(events)

    def reconcile_lost(self, session_id: str) -> None:
        reconcile_lost_requests(self._host, self._background, session_id)

    def drain_pending(self, session_id: str) -> None:
        drain_pending_requests(self._host, self._background, session_id)

    def await_tool(self, context: BackgroundToolContext | _ForegroundCompositionContext, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        return await_deferred_tool(self._host, self._background, context, receipt)

    def _tool_outcome(
        self,
        context: BackgroundToolContext | _ForegroundCompositionContext,
        request: StoredEvent,
        *,
        action_id: str,
        action_key: str,
    ) -> ToolAwaitResult | None:
        return resolve_tool_outcome(
            self._host,
            context,
            request,
            action_id=action_id,
            action_key=action_key,
        )


__all__ = [
    "BackgroundContext",
    "BackgroundExecution",
    "BackgroundExecutionHost",
    "BackgroundSnapshot",
    "BackgroundToolContext",
    "CancellationStatus",
    "_CancellationStatus",
    "_ForegroundCompositionContext",
    "_execution_from_payload",
    "_is_cancellation_status",
]
