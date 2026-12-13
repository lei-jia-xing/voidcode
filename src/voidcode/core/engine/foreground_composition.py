"""Foreground composition adoption, recovery, and settlement.

Owns the durable foreground-composition lifecycle: adopting a committed
terminal without replaying its Python frame, recovering compositions parked
across a restart, and terminalizing abandoned frames.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from ...sdk.codec import decode_provider_result, decode_tool_result, encode_tool_call, encode_tool_result
from ...sdk.hooks import StopCause, is_stop_cause
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolFailure
from ..background_actions import BackgroundActionRegistry
from ..background_execution import BackgroundExecution
from ..cancellation import Cancellation, CancellationCoordinator
from ..commit_pipeline import CommitPipeline
from ..events import EventType
from ..execution import _Cursor, _Execution, bound_session_events, committed_event, pending_tool_call, wire_object
from ..storage.store import (
    CheckpointKind,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    SequenceConflict,
    SessionRecord,
    SessionStatus,
    StoreConflict,
)
from ._resume_settlement import ResumeSettlementHost, finish_resumed_settlement, publish_resumed_child
from ._turn_contracts import CoreResult
from .generation import CapabilityGeneration

if TYPE_CHECKING:
    from .tool_execution import ToolExecutionManager
    from .turn_execution import TurnDriver

_DEFERRED_CANCEL_STATUS = Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"]


class ForegroundCompositionHost(ResumeSettlementHost, Protocol):
    """Core capabilities required by foreground-composition driving."""

    @property
    def tool_execution(self) -> ToolExecutionManager: ...

    @property
    def turn_driver(self) -> TurnDriver: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def snapshot(self) -> CapabilityGeneration | None: ...

    @property
    def closed(self) -> bool: ...

    @property
    def cancellations(self) -> CancellationCoordinator: ...

    @property
    def background(self) -> BackgroundActionRegistry: ...

    @property
    def background_execution(self) -> BackgroundExecution: ...

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def commit_generation(self) -> int: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def check_session(self, session: SessionRecord) -> None: ...

    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...

    def notify_commit(self) -> None: ...

    def wait_for_commit(self, after_generation: int, timeout: float) -> int: ...

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: _DEFERRED_CANCEL_STATUS,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...


class ForegroundCompositionManager:
    """Foreground-composition adoption, recovery, and settlement operations."""

    def __init__(self, host: ForegroundCompositionHost) -> None:
        self._host = host

    def cancel_foreground_service_process(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        revision_id: str,
    ) -> None:
        snapshot = self._host.snapshot
        if self._host.closed or snapshot is None or snapshot.revision_id != revision_id:
            return
        snapshot.plugin_runtime.processes.cancel(process_id, owner=owner, session_id=session_id)

    def adopt_foreground_composition(self, composition_id: str) -> None:
        """Adopt one durable composition terminal without replaying its Python frame."""
        store = self._host.store
        record = store.background_action(composition_id)
        if record is None:
            return
        self._host.session(record.session_id)
        terminal = next(
            (
                event
                for event in store.events(record.session_id)
                if event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
            ),
            None,
        )
        if terminal is None:
            return
        resumed_notice: tuple[str, str] | None = None
        with self._host.session_lock(record.session_id):
            self._host.ensure_open()
            session = store.session(record.session_id)
            self._host.check_session(session)
            checkpoint = store.checkpoint(record.session_id)
            if session.status is not SessionStatus.WAITING or checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL:
                return
            if (
                checkpoint.revision_id != self._host.revision_id
                or checkpoint.run_id != session.run_id
                or record.revision_id != self._host.revision_id
                or record.owner != terminal.payload.get("owner")
                or record.session_id != session.session_id
            ):
                raise StoreConflict("foreground composition terminal does not match its owner, revision, or parked run")
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
            if (
                cursor.composition_id != composition_id
                or cursor.composition_owner != record.owner
                or cursor.composition_sequence is None
                or cursor.intent_sequence is None
                or cursor.batch_sequence is None
            ):
                return
            events = bound_session_events(store, session)
            if not session.run_id:
                raise StoreConflict("foreground composition has no resumable run identity")
            execution = _Execution(session, cursor, events, session.run_id)
            request = committed_event(execution, cursor.composition_sequence, EventType.COMPOSITION_REQUESTED)
            if (
                request.payload.get("composition_id") != composition_id
                or request.payload.get("owner") != record.owner
                or request.payload.get("revision_id") != self._host.revision_id
                or terminal.payload.get("revision_id") != self._host.revision_id
                or terminal.payload.get("tool_name") != request.payload.get("tool_name")
            ):
                raise StoreConflict("foreground composition request and terminal identities disagree")
            intent = committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT)
            _, call = pending_tool_call(execution)
            if (
                json_wire_object(intent.payload).get("call") != encode_tool_call(call)
                or call.tool_name != request.payload.get("tool_name")
                or terminal.payload.get("owner") != record.owner
            ):
                raise StoreConflict("foreground composition terminal no longer matches its parked tool intent")
            result = decode_tool_result(wire_object(terminal.payload.get("result"), "foreground composition result"))
            if result.tool_name != call.tool_name:
                raise StoreConflict("foreground composition terminal changed the parked tool name")
            root_state = store.root_budget_state(cursor.root_id)
            if cursor.initial_root_budget is None:
                if root_state is not None:
                    raise StoreConflict("foreground composition captured an uncapped root with a finite budget row")
            elif root_state is None or root_state[0] < cursor.initial_root_budget:
                raise StoreConflict("foreground composition lost its captured finite root authorization")
            abort = Cancellation()
            run_abort_id = uuid4().hex
            self._host.cancellations.register_run(record.session_id, run_abort_id, abort)
            try:
                self._host.tool_execution.report(execution, call, result)
                result_after = self._host.turn_driver.drive(execution)
                resumed_notice = publish_resumed_child(self._host, session, result_after)
            except StoreConflict:
                if store.session(record.session_id).status is not SessionStatus.WAITING:
                    return
                raise
            finally:
                self._host.cancellations.unregister_run(record.session_id)
        finish_resumed_settlement(self._host, session, resumed_notice, foreground_composition_id=composition_id)

    def recover_foreground_compositions(self) -> None:
        """Exhaustively recover parked compositions in bounded session-id pages."""
        store = self._host.store

        for session in store.iter_sessions(str(self._host.workspace)):
            if session.archived_at is not None:
                continue
            checkpoint = store.checkpoint(session.session_id)
            if checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL or not isinstance(checkpoint.payload, Mapping):
                continue
            composition_id = checkpoint.payload.get("composition_id")
            if not isinstance(composition_id, str) or not composition_id:
                continue
            record = store.background_action(composition_id)
            if record is None or record.session_id != session.session_id:
                raise StoreConflict(f"foreground composition {composition_id!r} has no durable action row")
            if record.status is ContinuationStatus.CANCELLED:
                status: Literal["cancelled", "interrupted", "failed"] = "cancelled"
                request_status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"] = "interrupted"
                stop_cause: StopCause | None = "owner_cancel"
                reason = "foreground composition was cancelled before its terminal result committed"
            elif record.status is ContinuationStatus.FAILED:
                status = "failed"
                request_status = "interrupted"
                stop_cause = "error"
                reason = "foreground composition driver failed before its terminal result committed"
            else:
                status = "interrupted"
                request_status = "interrupted"
                stop_cause = "shutdown"
                reason = "Core restarted without a terminal result; the foreground Python frame was not replayed"
            self._host.cancel_foreground_tool_requests(
                session.session_id,
                composition_id,
                status=request_status,
                stop_cause=stop_cause,
                reason=reason,
            )
            terminal = next(
                (
                    event
                    for event in store.events(session.session_id)
                    if event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
                ),
                None,
            )
            if terminal is None and not self.settle_foreground_composition(composition_id, reason, status=status):
                continue
            try:
                store.complete_background_action(composition_id, status=ContinuationStatus.COMPLETED)
            except StoreConflict:
                pass
            self.adopt_foreground_composition(composition_id)

    def settle_foreground_composition(
        self,
        composition_id: str,
        reason: str,
        *,
        status: Literal["cancelled", "interrupted", "failed"],
    ) -> bool:
        """Terminalize an abandoned foreground frame without replaying it."""
        record = self._host.store.background_action(composition_id)
        if record is None:
            return False
        with self._host.session_lock(record.session_id):
            current = self._host.store.background_action(composition_id)
            if current is None:
                return False
            return self._settle_foreground_composition_locked(current, reason, status=status)

    def _settle_foreground_composition_locked(
        self,
        record: ContinuationRecord,
        reason: str,
        *,
        status: Literal["cancelled", "interrupted", "failed"],
    ) -> bool:
        store = self._host.store
        composition_id = record.continuation_id
        session = store.session(record.session_id)
        checkpoint = store.checkpoint(record.session_id)
        if (
            checkpoint is None
            or checkpoint.kind is CheckpointKind.TERMINAL
            or checkpoint.revision_id != self._host.revision_id
            or checkpoint.run_id != session.run_id
            or record.revision_id != self._host.revision_id
            or record.owner == ""
            or not isinstance(checkpoint.payload, Mapping)
        ):
            return False
        cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        if cursor.foreground_resume_payload is None:
            request_status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"] = "interrupted"
            stop_cause: StopCause = "owner_cancel" if status == "cancelled" else ("error" if status == "failed" else "shutdown")
            self._host.cancel_foreground_tool_requests(
                record.session_id,
                composition_id,
                status=request_status,
                stop_cause=stop_cause,
                reason=reason,
            )
            session = store.session(record.session_id)
            checkpoint = store.checkpoint(record.session_id)
            if (
                checkpoint is None
                or checkpoint.kind is CheckpointKind.TERMINAL
                or checkpoint.revision_id != self._host.revision_id
                or checkpoint.run_id != session.run_id
                or not isinstance(checkpoint.payload, Mapping)
            ):
                return False
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        events = bound_session_events(store, session)
        terminal = next(
            (
                event
                for event in events
                if event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
            ),
            None,
        )
        if terminal is not None:
            return True
        if not session.run_id:
            return False
        execution = _Execution(session, cursor, events, session.run_id)
        if cursor.foreground_resume_payload is not None:
            parent_payload = cursor.foreground_resume_payload
            settlement_events: list[EventDraft] = []
            if cursor.batch_sequence is not None or cursor.deferred_sequence is not None:
                _, nested_call = pending_tool_call(execution)
                prefix_events: list[EventDraft] = []
                ask_guard: str | None = None
                if cursor.ask_sequence is not None:
                    ask = next(
                        (event for event in events if event.sequence == cursor.ask_sequence and event.event_type == EventType.ASK_REQUESTED),
                        None,
                    )
                    ask_id = cursor.ask_request_id if ask is None else ask.payload.get("request_id")
                    if isinstance(ask_id, str) and not any(
                        event.event_type == EventType.ASK_ANSWERED and event.payload.get("request_id") == ask_id for event in events
                    ):
                        ask_guard = ask_id
                        prefix_events.append(
                            EventDraft(EventType.ASK_ANSWERED, "core", "core", {"request_id": ask_id, "status": "cancelled", "values": {}})
                        )
                if cursor.approval_sequence is not None:
                    approval = next(
                        (
                            event
                            for event in events
                            if event.sequence == cursor.approval_sequence and event.event_type == EventType.APPROVAL_REQUESTED
                        ),
                        None,
                    )
                    approval_id = None if approval is None else approval.payload.get("request_id")
                    if isinstance(approval_id, str) and not any(
                        event.event_type == EventType.APPROVAL_DECIDED and event.payload.get("request_id") == approval_id for event in events
                    ):
                        prefix_events.append(
                            EventDraft(
                                EventType.APPROVAL_DECIDED,
                                "core",
                                "core",
                                {"request_id": approval_id, "decision": "deny", "reason": reason},
                            )
                        )
                cursor.stop_cause = "owner_cancel" if status == "cancelled" else ("error" if status == "failed" else "shutdown")
                if cursor.intent_sequence is not None:
                    try:
                        self._host.tool_execution.report(
                            execution,
                            nested_call,
                            ToolFailure(nested_call.tool_name, reason),
                            interrupted=True,
                            prefix_events=tuple(prefix_events),
                            ask_answer_guard=ask_guard,
                        )
                    except StoreConflict:
                        return False
                else:
                    settlement_events.extend(prefix_events)
                    if cursor.deferred_sequence is not None:
                        deferred = committed_event(execution, cursor.deferred_sequence, EventType.TOOL_DEFERRED)
                        request_id = deferred.payload.get("request_id")
                        if isinstance(request_id, str) and request_id not in self._host.background_execution.terminal_request_ids(events):
                            settlement_events.append(
                                EventDraft(
                                    EventType.TOOL_DEFERRED_CANCELLED,
                                    "core",
                                    "plugin",
                                    {
                                        "request_id": request_id,
                                        "foreground_composition_id": composition_id,
                                        "owner": deferred.payload.get("requester", ""),
                                        "revision_id": deferred.payload.get("expected_revision", ""),
                                        "tool_name": nested_call.tool_name,
                                        "status": "cancelled" if status == "cancelled" else "interrupted",
                                        "reason": reason,
                                    },
                                )
                            )
            parent_cursor = _Cursor.model_validate(parent_payload)
            if parent_cursor.composition_id != composition_id or parent_cursor.composition_sequence is None:
                raise StoreConflict(f"foreground composition {composition_id!r} lost its parent checkpoint binding")
            parent_run_id = execution.session.run_id
            if not parent_run_id or cursor.foreground_resume_run_id != parent_run_id:
                return False
            execution.cursor = parent_cursor
            execution.run_id = parent_run_id
            self._host.commit_pipeline.commit(execution, SessionStatus.WAITING, CheckpointKind.READY, *settlement_events)
        cursor = execution.cursor
        if cursor.composition_sequence is None or cursor.intent_sequence is None:
            return False
        try:
            request = committed_event(execution, cursor.composition_sequence, EventType.COMPOSITION_REQUESTED)
            _, call = pending_tool_call(execution)
        except StoreConflict, ValueError:
            return False
        action = record.payload.get("action")
        if (
            request.payload.get("composition_id") != composition_id
            or request.payload.get("owner") != record.owner
            or not isinstance(action, Mapping)
            or action.get("tool_name") != call.tool_name
        ):
            raise StoreConflict(f"foreground composition {composition_id!r} changed its parked owner or tool")
        root_budget = record.payload.get("root_action_budget")
        if root_budget is not None and (type(root_budget) is not int or root_budget < 0):
            raise StoreConflict(f"foreground composition {composition_id!r} has an invalid root budget")
        result = ToolFailure(call.tool_name, reason)
        try:
            self._host.commit_pipeline.commit_public_staged(
                record.session_id,
                revision_id=record.revision_id,
                events=(
                    EventDraft(
                        EventType.COMPOSITION_SETTLED,
                        "core",
                        "core",
                        {
                            "composition_id": composition_id,
                            "owner": record.owner,
                            "revision_id": record.revision_id,
                            "tool_name": call.tool_name,
                            "status": status,
                            "result": encode_tool_result(result),
                        },
                    ),
                ),
                root_action_id=record.root_id,
                initial_root_budget=root_budget,
            )
        except SequenceConflict:
            return any(
                event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
                for event in store.events(record.session_id)
            )
        return True

    def commit_tool_wait_events(
        self,
        session_id: str,
        expected_session: SessionRecord,
        events: Sequence[EventDraft],
        *,
        status: SessionStatus | str | None = None,
        checkpoint_kind: CheckpointKind | str | None = None,
        checkpoint_payload: Mapping[str, object] | None = None,
        run_id: str | None = None,
    ) -> None:
        target_status = SessionStatus(status) if isinstance(status, str) else (status or expected_session.status)
        target_checkpoint_kind = CheckpointKind(checkpoint_kind) if isinstance(checkpoint_kind, str) else checkpoint_kind
        self._host.store.commit_staged(
            session_id,
            expected_sequence=expected_session.last_event_sequence,
            expected_run_id=expected_session.run_id,
            run_id=run_id or expected_session.run_id or uuid4().hex,
            revision_id=self._host.revision_id,
            events=self._host.commit_pipeline.stamp_fact_owners(events),
            status=target_status,
            checkpoint_kind=target_checkpoint_kind,
            checkpoint_payload=checkpoint_payload,
        )
        self._host.notify_commit()

    def await_result(self, result: CoreResult) -> CoreResult:
        """Wait for active foreground composition(s) to settle into a terminal or human-gated state."""
        if (
            result.status is not SessionStatus.WAITING
            or result.pending_composition is None
            or result.pending_approval is not None
            or result.pending_ask is not None
        ):
            return result
        session_id = result.session_id
        store = self._host.store
        while not self._host.closed:
            generation = self._host.commit_generation
            session = store.session(session_id)
            checkpoint = store.checkpoint(session_id)
            if session.status is SessionStatus.RUNNING:
                self._host.wait_for_commit(generation, 0.25)
                continue
            if session.status is SessionStatus.WAITING:
                cp_payload: Mapping[str, object] = (
                    checkpoint.payload if checkpoint is not None and checkpoint.kind is not CheckpointKind.TERMINAL else {}
                )
                if cp_payload.get("approval_sequence") is not None or cp_payload.get("ask_sequence") is not None:
                    break
                composition_id = cp_payload.get("composition_id")
                if isinstance(composition_id, str) and composition_id:
                    action = store.background_action(composition_id)
                    still_active = self._host.background.has_active_workers() or (
                        action is not None and action.status in (ContinuationStatus.PENDING, ContinuationStatus.CLAIMED)
                    )
                    if still_active:
                        self._host.wait_for_commit(generation, 0.25)
                        continue
                break
            break
        return self._committed_session_result(session_id, fallback=result)

    def _committed_session_result(self, session_id: str, *, fallback: CoreResult) -> CoreResult:
        store = self._host.store
        session = store.session(session_id)
        checkpoint = store.checkpoint(session_id)
        events = bound_session_events(store, session)
        run_id = session.run_id or fallback.run_id
        revision_id = self._host.revision_id
        output: str | None = None
        error: str | None = None
        pending_approval: Mapping[str, object] | None = None
        pending_ask: Mapping[str, object] | None = None
        pending_composition: Mapping[str, object] | None = None
        stop_cause: StopCause | None = None

        if session.status is SessionStatus.COMPLETED:
            stop_cause = "completed"
            for event in reversed(events):
                if event.event_type == EventType.MODEL_TURN and (not session.run_id or event.run_id == session.run_id):
                    raw_result = event.payload.get("result")
                    if isinstance(raw_result, Mapping):
                        output = decode_provider_result(json_wire_object(raw_result)).output
                    break
        elif session.status is SessionStatus.FAILED:
            stop_cause = "error"
            for event in reversed(events):
                if event.event_type == EventType.RUN_FAILED:
                    raw_error = event.payload.get("error")
                    if isinstance(raw_error, str):
                        error = raw_error
                    break
        elif session.status is SessionStatus.INTERRUPTED:
            for event in reversed(events):
                if event.event_type == EventType.RUN_INTERRUPTED:
                    raw_error = event.payload.get("reason") or event.payload.get("error")
                    if isinstance(raw_error, str):
                        error = raw_error
                    raw_cause = event.payload.get("stop_cause")
                    if is_stop_cause(raw_cause):
                        stop_cause = raw_cause
                    break
        elif session.status is SessionStatus.WAITING and checkpoint is not None and checkpoint.kind is not CheckpointKind.TERMINAL:
            cp = checkpoint.payload
            approval_seq = cp.get("approval_sequence")
            if type(approval_seq) is int:
                for event in reversed(events):
                    if event.sequence == approval_seq and event.event_type == EventType.APPROVAL_REQUESTED:
                        pending_approval = dict(event.payload)
                        break
            ask_seq = cp.get("ask_sequence")
            if type(ask_seq) is int:
                for event in reversed(events):
                    if event.sequence == ask_seq and event.event_type == EventType.ASK_REQUESTED:
                        pending_ask = dict(event.payload)
                        break
            comp_seq = cp.get("composition_sequence")
            if type(comp_seq) is not int and isinstance((resume_payload := cp.get("foreground_resume_payload")), Mapping):
                comp_seq = resume_payload.get("composition_sequence")
            if type(comp_seq) is int:
                for event in reversed(events):
                    if event.sequence == comp_seq and event.event_type == EventType.COMPOSITION_REQUESTED:
                        pending_composition = dict(event.payload)
                        break

        return CoreResult(
            session.session_id,
            run_id,
            revision_id,
            session.status,
            output=output,
            error=error,
            pending_approval=pending_approval,
            pending_composition=pending_composition,
            pending_ask=pending_ask,
            stop_cause=stop_cause,
        )
