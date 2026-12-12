"""Generic pending-park lifecycle shared by approval, ask, foreground, and confirmation.

The four park kinds keep distinct durable resume identities by design — an
approval names a pinned tool call, an ask names an answer guard row, a
foreground composition names a claimed background action, a confirmation names
a store record bound to a state version — so their storage does not collapse
into one table. What does unify is the lifecycle around them, owned here:

- one `PendingSpec` registry naming each kind's event, checkpoint, cursor
  binding field, and pending-result field;
- `commit_pending_park`, the WAITING checkpoint commit every run park shares;
- `publish_resumed_child` / `finish_resumed_settlement`, the identical
  drive-thenpublish-then-drain tail of every run resume;
- `sweep_pending` and `iter_session_pages`, the bounded recovery scans.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from ...sdk.commands import ConfirmationRequest
from ..delegation import _child_run_status, _terminal_run_result
from ..events import EventType, child_completion_notice_id
from ..execution import _Execution
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    ObserverReceiptRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedConfirmation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
)

if TYPE_CHECKING:
    from .commit_pipeline import CheckpointBinding
    from .turn_execution import CoreResult

logger = logging.getLogger(__name__)


class PendingKind(StrEnum):
    """The durable park kinds a governed run or command can wait on."""

    APPROVAL = "approval"
    ASK = "ask"
    FOREGROUND = "foreground"
    CONFIRMATION = "confirmation"


@dataclass(frozen=True, slots=True)
class PendingSpec:
    """One park kind's lifecycle constants (event, checkpoint, cursor binding)."""

    kind: PendingKind
    event_type: EventType
    checkpoint_kind: CheckpointKind | None
    binding_field: str | None


PENDING_SPECS: dict[PendingKind, PendingSpec] = {
    PendingKind.APPROVAL: PendingSpec(PendingKind.APPROVAL, EventType.APPROVAL_REQUESTED, CheckpointKind.APPROVAL_WAIT, "approval_sequence"),
    PendingKind.ASK: PendingSpec(PendingKind.ASK, EventType.ASK_REQUESTED, CheckpointKind.READY, "ask_sequence"),
    PendingKind.FOREGROUND: PendingSpec(
        PendingKind.FOREGROUND,
        EventType.COMPOSITION_REQUESTED,
        CheckpointKind.READY,
        "composition_sequence",
    ),
    PendingKind.CONFIRMATION: PendingSpec(PendingKind.CONFIRMATION, EventType.CONFIRMATION_REQUESTED, None, None),
}


class PendingCommitHost(Protocol):
    """The commit surface every run-park host shares."""

    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind,
        *events: EventDraft,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
    ) -> tuple[StoredEvent, ...]: ...


def commit_pending_park(
    host: PendingCommitHost,
    execution: _Execution,
    spec: PendingSpec,
    envelope: Mapping[str, object],
    *,
    actor: str,
    make_result: Callable[[Mapping[str, object]], CoreResult],
    staged_events: Sequence[EventDraft] = (),
    staged_state: Sequence[StagedStateUpdate] = (),
    staged_continuations: Sequence[StagedContinuationDraft] = (),
    staged_cancellations: Sequence[StagedCancellation] = (),
    staged_wakeups: Sequence[StagedWakeup] = (),
    staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
    staged_budgets: Sequence[StagedBudgetUpdate] = (),
    observer_receipts: Sequence[ObserverReceiptRecord] = (),
) -> CoreResult:
    """Commit one run park (WAITING + checkpoint + park event) and build its pending result."""
    if spec.checkpoint_kind is None or spec.binding_field is None:
        raise ValueError(f"pending kind {spec.kind!r} has no run checkpoint to park on")
    host.commit(
        execution,
        SessionStatus.WAITING,
        spec.checkpoint_kind,
        EventDraft(spec.event_type, "core", actor, dict(envelope)),
        *staged_events,
        staged_state=staged_state,
        staged_continuations=staged_continuations,
        staged_cancellations=staged_cancellations,
        staged_wakeups=staged_wakeups,
        staged_wakeup_cancels=staged_wakeup_cancels,
        staged_budgets=staged_budgets,
        observer_receipts=observer_receipts,
        checkpoint_bindings=((spec.binding_field, spec.event_type),),
    )
    return make_result(envelope)


class PendingConfirmationHost(Protocol):
    """The public-staged commit surface a command confirmation park needs."""

    def commit_public_staged(
        self,
        session_id: str,
        *,
        events: Sequence[EventDraft],
        run_id: str | None = None,
        status: SessionStatus | None = None,
        staged_confirmations: Sequence[StagedConfirmation] = (),
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord: ...


def commit_pending_confirmation(
    host: PendingConfirmationHost,
    *,
    session_id: str,
    run_id: str | None,
    status: SessionStatus,
    owner: str,
    command_name: str,
    request: ConfirmationRequest,
    root_action_id: str | None,
    initial_root_budget: int | None,
) -> None:
    """Stage one command confirmation park (event + durable record); deciding it stays command-runtime's CAS path."""
    spec = PENDING_SPECS[PendingKind.CONFIRMATION]
    host.commit_public_staged(
        session_id,
        run_id=run_id,
        status=status,
        events=(EventDraft(spec.event_type, f"plugin.{owner}", "client", request.as_payload()),),
        staged_confirmations=(
            StagedConfirmation(
                request_id=request.request_id,
                owner=owner,
                command_name=command_name,
                arguments=request.arguments,
                ui_type=request.ui_type,
                ui_data=request.ui_data,
                expected_state_version=request.expected_state_version,
            ),
        ),
        root_action_id=root_action_id,
        initial_root_budget=initial_root_budget,
    )


@dataclass(frozen=True, slots=True)
class SettlementHooks:
    """Pre-bound settlement callbacks every resumed-run host supplies."""

    store: SqliteStore
    notify_requested: Callable[[SessionRecord, Sequence[StoredEvent]], bool]
    publish_child_terminal: Callable[..., None]
    deliver_child_notice: Callable[[str, str], None]
    drain_deferred: Callable[[], None]
    drain_background: Callable[[], None]
    drive_pending: Callable[[], None]
    notify_child_state_changed: Callable[[], None]


def publish_resumed_child(hooks: SettlementHooks, session: SessionRecord, result: CoreResult) -> tuple[str, str] | None:
    """Publish a resumed child run's terminal fact; return its deliverable notice identity."""
    if session.parent_session_id is None or not _terminal_run_result(result):
        return None
    child_now = hooks.store.session(session.session_id)
    notify = hooks.notify_requested(child_now, hooks.store.events(session.session_id))
    hooks.publish_child_terminal(
        session.parent_session_id,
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
    if not notify:
        return None
    return (
        session.parent_session_id,
        child_completion_notice_id(session.parent_session_id, session.session_id, result.run_id),
    )


def finish_resumed_settlement(
    hooks: SettlementHooks,
    *,
    session: SessionRecord,
    notice: tuple[str, str] | None,
) -> None:
    """The shared post-drive tail: deliver the notice, drain deferred work, notify the parent."""
    if notice is not None:
        hooks.deliver_child_notice(*notice)
    hooks.drain_deferred()
    hooks.drain_background()
    hooks.drive_pending()
    if session.parent_session_id is not None:
        hooks.notify_child_state_changed()


def sweep_pending[T](
    candidates: Iterable[T],
    settle_one: Callable[[T], None],
    *,
    is_closed: Callable[[], bool],
    label: str,
    describe: Callable[[T], str],
) -> None:
    """Settle due park candidates one by one; one failure never stops the sweep."""
    for candidate in candidates:
        if is_closed():
            return
        try:
            settle_one(candidate)
        except Exception:
            logger.exception("%s sweep failed for %s", label, describe(candidate))


def iter_session_pages(store: SqliteStore, workspace: str, *, page_size: int = 128) -> Iterable[SessionRecord]:
    """Yield every session in bounded pages (startup recovery scans)."""
    after_session_id: str | None = None
    while True:
        page = store.sessions_page(workspace, after_session_id, page_size)
        if not page:
            return
        yield from page
        after_session_id = page[-1].session_id
