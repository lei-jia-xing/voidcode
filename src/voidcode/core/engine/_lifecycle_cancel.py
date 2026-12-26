"""Session run signalling and parked-work settlement on cancellation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ...sdk.codec import encode_tool_result
from ...sdk.hooks import StopCause
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolFailure
from ..cancellation import CancelTarget, RunBoundTarget
from ..events import EventType
from ..execution import (
    DeferredToolRequest,
    _Cursor,
    _Execution,
    bound_session_events,
    committed_event,
    deferred_cancellation_draft,
    parked_ask_request_id,
)
from ..storage.store import (
    Checkpoint,
    CheckpointKind,
    EventDraft,
    SessionRecord,
    SessionStatus,
    StagedCancellation,
    StoreConflict,
)

if TYPE_CHECKING:
    from ._lifecycle import CoreLifecycle


def parked_run_id(session: SessionRecord, checkpoint: Checkpoint | None) -> str | None:
    """The run identity of parked work this session may safely settle, else None.

    Parked work is an approval wait or a recoverable interruption, and it must
    carry the session's own durable run identity with a non-terminal checkpoint
    of that same run. A terminal checkpoint (or a finished session) holds
    nothing to settle, but a session that still claims parked work without an
    authentic identity is a corrupt state and fails visibly here - before any
    write - instead of being reported as an ordinary no-work cancellation.
    """
    if session.status not in (SessionStatus.WAITING, SessionStatus.INTERRUPTED):
        return None
    if checkpoint is not None and checkpoint.kind is CheckpointKind.TERMINAL:
        return None
    run_id = session.run_id
    if not run_id or checkpoint is None or checkpoint.run_id != run_id:
        raise ValueError(f"session {session.session_id!r} reports parked {session.status.value} work without its authentic run identity")
    return run_id


def cancel_session_run(host: CoreLifecycle, session_id: str, reason: str, *, cause: StopCause, target: CancelTarget) -> bool:
    """Signal one session only when the live run matches ``target``.

    ``RUN_BOUND(None)`` is a REAL binding (a reserved, never-started run)
    and stays distinct from ``CURRENT``, which names only the session. The
    target's long-held session lock is never taken, so a blocked provider
    run stays signallable. Ordering is ownership, bound durable run, live
    target selection/signals, durable continuation cancel, delegation
    notify, then parked settle; a stale bound request touches no signal,
    including beside-running commands.
    """
    host.ensure_open()
    # Ownership first: a session id from another workspace sharing this
    # database may never be signalled or settled.
    host.session(session_id)
    if isinstance(target, RunBoundTarget):
        bound: str | None = target.run_id
        is_bound = True
        if (host.store.session(session_id).run_id or None) != bound:
            return False
    else:
        bound = None
        is_bound = False
    selection = host._cancellations.signal(session_id, target, reason=reason, cause=cause)
    if selection.blocked:
        return False
    composition: tuple[str, str] | None = None
    checkpoint = host.store.checkpoint(session_id)
    if checkpoint is not None and checkpoint.kind is not CheckpointKind.TERMINAL and isinstance(checkpoint.payload, Mapping):
        cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        if cursor.composition_id is not None and cursor.composition_owner is not None:
            composition = (cursor.composition_owner, cursor.composition_id)
    if host.store.cancel_pending_continuations(session_id, "core"):
        host.notify_commit()
    host._delegation.notify_child_state_changed()
    # Settle parked state before cancelling the composition's background action:
    # cancel_foreground_tool_requests restores a WAITING/READY parent cursor with
    # COMPOSITION_SETTLED, which would let the background driver adopt and drive
    # the turn to COMPLETED before parked cancel commits INTERRUPTION.
    settled = settle_parked_cancel(host, session_id, reason, cause, expected_run_id=bound, is_bound=is_bound) if selection.abort is None else False
    if composition is not None:
        host._background.cancel_action(session_id, composition[0], composition[1], reason)
    return bool(selection.signalled) or settled


def cancel_exact_run(host: CoreLifecycle, session_id: str, run_id: str, reason: str) -> bool:
    """Stop only an authenticated live or parked run, leaving queued submissions alone."""
    host.ensure_open()
    session = host.session(session_id)
    if session.run_id != run_id or session.status not in (SessionStatus.RUNNING, SessionStatus.WAITING, SessionStatus.INTERRUPTED):
        return False
    selection = host._cancellations.signal_exact_run(session_id, run_id, reason=reason)
    if selection.blocked:
        return False
    if selection.abort is not None:
        return bool(selection.signalled)
    checkpoint = host.store.checkpoint(session_id)
    composition: tuple[str, str] | None = None
    if checkpoint is not None and checkpoint.run_id == run_id and checkpoint.kind is not CheckpointKind.TERMINAL:
        if isinstance(checkpoint.payload, Mapping):
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
            if cursor.composition_owner is not None and cursor.composition_id is not None:
                composition = (cursor.composition_owner, cursor.composition_id)
    settled = settle_parked_cancel(host, session_id, reason, "user_stop", expected_run_id=run_id, is_bound=True)
    if settled:
        if composition is not None:
            host._background.cancel_action(session_id, composition[0], composition[1], reason)
        host._delegation.notify_child_state_changed()
    return settled


def _settle_foreground_composition(
    execution: _Execution,
    *,
    composition_id: str,
    composition_sequence: int,
    reason: str,
    cause: StopCause,
) -> list[EventDraft]:
    already_settled = any(
        event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id for event in execution.events
    )
    if already_settled:
        return []
    request = next(
        (event for event in execution.events if event.sequence == composition_sequence and event.event_type == EventType.COMPOSITION_REQUESTED),
        None,
    )
    if request is None or request.payload.get("composition_id") != composition_id:
        raise StoreConflict("parked foreground composition lost its request event")
    tool_name = request.payload.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        raise StoreConflict("parked foreground composition has no tool identity")
    return [
        EventDraft(
            EventType.COMPOSITION_SETTLED,
            "core",
            "core",
            {
                "composition_id": composition_id,
                "owner": request.payload.get("owner", ""),
                "revision_id": request.payload.get("revision_id", ""),
                "tool_name": tool_name,
                "status": "cancelled" if cause in ("user_stop", "owner_cancel") else "interrupted",
                "result": encode_tool_result(ToolFailure(tool_name, reason)),
            },
        )
    ]


def _parked_gate_cancel_events(
    host: CoreLifecycle,
    execution: _Execution,
    *,
    reason: str,
    include_deferred: bool,
) -> tuple[list[EventDraft], str | None]:
    """Settlement events for parked ask/approval gates (and optional nested deferred call)."""
    cursor = execution.cursor
    events = execution.events
    drafts: list[EventDraft] = []
    ask_guard: str | None = None
    if cursor.ask_sequence is not None:
        raw_ask_id = parked_ask_request_id(cursor, events)
        if isinstance(raw_ask_id, str) and not any(
            event.event_type == EventType.ASK_ANSWERED and event.payload.get("request_id") == raw_ask_id for event in events
        ):
            ask_guard = raw_ask_id
            drafts.append(EventDraft(EventType.ASK_ANSWERED, "core", "core", {"request_id": raw_ask_id, "status": "cancelled", "values": {}}))
    if cursor.approval_sequence is not None:
        approval = next(
            (event for event in events if event.sequence == cursor.approval_sequence and event.event_type == EventType.APPROVAL_REQUESTED),
            None,
        )
        approval_id = None if approval is None else approval.payload.get("request_id")
        if isinstance(approval_id, str) and not any(
            event.event_type == EventType.APPROVAL_DECIDED and event.payload.get("request_id") == approval_id for event in events
        ):
            drafts.append(
                EventDraft(
                    EventType.APPROVAL_DECIDED,
                    "core",
                    "core",
                    {"request_id": approval_id, "decision": "deny", "reason": reason},
                )
            )
    if include_deferred and cursor.deferred_sequence is not None and cursor.composition_id is not None:
        deferred = committed_event(execution, cursor.deferred_sequence, EventType.TOOL_DEFERRED)
        decoded = DeferredToolRequest.from_event(deferred)
        if decoded.request_id is not None and decoded.request_id not in host.background_execution.terminal_request_ids(events):
            drafts.append(
                deferred_cancellation_draft(
                    decoded,
                    action_key="foreground_composition_id",
                    action_id=cursor.composition_id,
                    request_id=decoded.request_id,
                    status="cancelled",
                    reason=reason,
                    stop_cause="owner_cancel",
                    dispatched_without_completion=False,
                )
            )
    return drafts, ask_guard


def settle_parked_cancel(
    host: CoreLifecycle,
    session_id: str,
    reason: str,
    cause: StopCause,
    *,
    expected_run_id: str | None = None,
    is_bound: bool = False,
) -> bool:
    """Settle parked work (e.g. approval waits or interruptions) on cancellation."""
    session = host.session(session_id)
    if is_bound and (session.run_id or None) != expected_run_id:
        return False
    checkpoint = host.store.checkpoint(session_id)
    parked = parked_run_id(session, checkpoint)
    if parked is None:
        return False
    if is_bound and parked != expected_run_id:
        return False
    cursor = _Cursor()
    if checkpoint is not None and isinstance(checkpoint.payload, Mapping):
        cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
    execution = _Execution(session, cursor, bound_session_events(host.store, session), parked)
    pinned = expected_run_id if is_bound else None
    try:
        nested_prefix: list[EventDraft] = []
        ask_guard: str | None = None
        if cursor.foreground_resume_payload is not None:
            parent_payload = cursor.foreground_resume_payload
            cursor.stop_cause = cause
            if cursor.intent_sequence is None and cursor.deferred_sequence is not None:
                nested_prefix, ask_guard = _parked_gate_cancel_events(host, execution, reason=reason, include_deferred=True)
            elif cursor.batch_sequence is not None or cursor.deferred_sequence is not None:
                host.tool_execution.interrupt_batch(execution, pinned_run_id=pinned, enforce_pin=is_bound)
            cursor = _Cursor.model_validate(parent_payload)
            execution.cursor = cursor
        elif cursor.ask_sequence is not None or cursor.approval_sequence is not None:
            nested_prefix, ask_guard = _parked_gate_cancel_events(host, execution, reason=reason, include_deferred=False)
        cursor.stop_cause = cause
        composition_id = cursor.composition_id
        composition_sequence = cursor.composition_sequence
        logical_turn = cursor.logical_turn
        parked_claim = (
            next((c for c in host.store.claimed_continuations(session_id, limit=100) if c.continuation_id == cursor.continuation_id), None)
            if cursor.continuation_id is not None
            else None
        )
        composition_events = (
            _settle_foreground_composition(
                execution,
                composition_id=composition_id,
                composition_sequence=composition_sequence,
                reason=reason,
                cause=cause,
            )
            if composition_id is not None and composition_sequence is not None
            else []
        )
        prefix_events = tuple((*nested_prefix, *composition_events))
        terminal_events: list[EventDraft] = []
        had_batch = cursor.batch_sequence is not None or cursor.deferred_sequence is not None
        if had_batch:
            # The parked batch is never replayed: report its members as interrupted first,
            # carrying nested and composition settlement in the same first commit.
            host.tool_execution.interrupt_batch(
                execution,
                pinned_run_id=pinned,
                enforce_pin=is_bound,
                prefix_events=prefix_events,
                ask_answer_guard=ask_guard,
            )
        else:
            terminal_events.extend(prefix_events)
        lifecycle_events = host._governance.lifecycle_events(execution, host.snapshot, "session_end", status="interrupted", error=reason)
        if not any(event.event_type == EventType.RUN_INTERRUPTED and event.run_id == parked for event in execution.events):
            interruption: dict[str, object] = {
                "reason": reason,
                "stop_cause": cause,
                "logical_turn": logical_turn,
            }
            if composition_id is not None:
                interruption["foreground_composition_id"] = composition_id
            terminal_events.append(EventDraft(EventType.RUN_INTERRUPTED, "core", "core", interruption))
        terminal_events.extend(lifecycle_events)
        host.commit_pipeline.commit(
            execution,
            SessionStatus.INTERRUPTED,
            CheckpointKind.TERMINAL,
            *terminal_events,
            staged_cancellations=(
                (StagedCancellation(owner=parked_claim.owner, continuation_id=parked_claim.continuation_id),) if parked_claim is not None else ()
            ),
            pinned_run_id=pinned,
            enforce_pin=is_bound,
            ask_answer_guard=None if had_batch else ask_guard,
        )
    except StoreConflict:
        # The parked session moved on under another writer; settling is moot.
        return False
    return True
