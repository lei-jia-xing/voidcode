"""Shared protocols, cancellation guards, and payload helpers for background execution."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Literal, Protocol, TypeGuard

from ..sdk.hooks import StopCause
from ..sdk.services import ArtifactPage
from ..sdk.tools import ConfirmedStop, ExecutionObservation, UnconfirmedStop
from ._snapshot_contracts import ToolVisibilitySnapshot
from .storage.store import (
    EventDraft,
    ObserverReceiptRecord,
    SessionRecord,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
)

CancellationStatus = Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"]


def is_cancellation_status(value: object) -> TypeGuard[CancellationStatus]:
    """Validate whether a serialized cancellation payload carries a known status."""
    return value in ("cancelled", "interrupted", "core_lost", "budget_exhausted")


class BackgroundSnapshot(ToolVisibilitySnapshot, Protocol):
    """One capability generation the executor may run under."""

    @property
    def revision_id(self) -> str: ...


class BackgroundToolContext(Protocol):
    """Driver handle facts readable while awaiting deferred tool requests."""

    @property
    def action_id(self) -> str: ...

    @property
    def abort_signal(self) -> threading.Event: ...

    @property
    def owner(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def revision_id(self) -> str: ...


class BackgroundExecutionHost(Protocol):
    """Explicit Core surface exposed to background and foreground composition executors."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def closed(self) -> bool: ...

    @property
    def activation_requested(self) -> threading.Event: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def admits_fresh_work(self, session: SessionRecord) -> bool: ...

    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: CancellationStatus,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: CancellationStatus,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    def adopt_foreground_composition(self, composition_id: str) -> None: ...

    def settle_foreground_composition(
        self,
        composition_id: str,
        reason: str,
        *,
        status: Literal["cancelled", "interrupted", "failed"],
    ) -> bool: ...

    def cancel_foreground_service_process(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        revision_id: str,
    ) -> None: ...

    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage: ...

    @property
    def snapshot(self) -> BackgroundSnapshot | None: ...

    def dispatch(self, description: str) -> AbstractContextManager[BackgroundSnapshot]: ...

    def check_session(self, session: SessionRecord) -> None: ...

    def visible_tool_names_for_session(self, session_id: str, snapshot: BackgroundSnapshot) -> tuple[str, ...]: ...

    def session_read_only(self, session_id: str) -> bool: ...

    def notify_commit(self) -> None: ...

    def commit_public_staged(
        self,
        session_id: str,
        *,
        events: Sequence[EventDraft],
        revision_id: str,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord: ...

    def owner_cancel_claimed_work(
        self,
        session_id: str,
        cancellations: Sequence[StagedCancellation],
        reason: str,
    ) -> None: ...

    def assert_background_wait_unleased(self) -> None: ...


def execution_from_payload(value: object) -> ExecutionObservation | None:
    """Decode execution stop metadata from a serialized deferred cancellation event."""
    if not isinstance(value, Mapping):
        return None
    signalled = value.get("cancellation_signalled")
    stopped = value.get("execution_stopped")
    side_effect_state = value.get("side_effect_state")
    if type(signalled) is not bool or type(stopped) is not bool:
        raise ValueError("tool wait contains malformed execution metadata")
    if side_effect_state == "settled" and stopped:
        return ConfirmedStop(cancellation_signalled=signalled)
    if side_effect_state == "unknown" and not stopped:
        return UnconfirmedStop(cancellation_signalled=signalled)
    raise ValueError("tool wait contains inconsistent execution metadata")
