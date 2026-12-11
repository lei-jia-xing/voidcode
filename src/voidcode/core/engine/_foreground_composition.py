"""Foreground composition adoption, recovery, and settlement."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal
from uuid import uuid4

from ...sdk.codec import decode_tool_result, encode_tool_call, encode_tool_result
from ...sdk.hooks import StopCause
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolFailure
from ..cancellation import Cancellation
from ..delegation import _child_run_status, _terminal_run_result
from ..events import EventType, child_completion_notice_id
from ..execution import (
    _Cursor,
    _Execution,
    bound_session_events,
    committed_event,
    pending_tool_call,
    wire_object,
)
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
from ._lifecycle import CoreLifecycle


class CoreForegroundComposition(CoreLifecycle):
    """Foreground-composition adoption, recovery, and settlement operations."""

    def cancel_foreground_service_process(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        revision_id: str,
    ) -> None:
        snapshot = self.snapshot
        if self.closed or snapshot is None or snapshot.revision_id != revision_id:
            return
        snapshot.plugin_runtime.processes.cancel(process_id, owner=owner, session_id=session_id)

    def adopt_foreground_composition(self, composition_id: str) -> None:
        """Adopt one durable composition terminal without replaying its Python frame."""
        record = self.store.background_action(composition_id)
        if record is None:
            return
        self.session(record.session_id)
        terminal = next(
            (
                event
                for event in self.store.events(record.session_id)
                if event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
            ),
            None,
        )
        if terminal is None:
            return
        resumed_notice: tuple[str, str] | None = None
        with self.session_lock(record.session_id):
            self.ensure_open()
            session = self.store.session(record.session_id)
            self.check_session(session)
            checkpoint = self.store.checkpoint(record.session_id)
            if session.status is not SessionStatus.WAITING or checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL:
                return
            if (
                checkpoint.revision_id != self.revision_id
                or checkpoint.run_id != session.run_id
                or record.revision_id != self.revision_id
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
            events = bound_session_events(self.store, session)
            if not session.run_id:
                raise StoreConflict("foreground composition has no resumable run identity")
            execution = _Execution(session, cursor, events, session.run_id)
            request = committed_event(execution, cursor.composition_sequence, EventType.COMPOSITION_REQUESTED)
            if (
                request.payload.get("composition_id") != composition_id
                or request.payload.get("owner") != record.owner
                or request.payload.get("revision_id") != self.revision_id
                or terminal.payload.get("revision_id") != self.revision_id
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
            root_state = self.store.root_budget_state(cursor.root_id)
            if cursor.initial_root_budget is None:
                if root_state is not None:
                    raise StoreConflict("foreground composition captured an uncapped root with a finite budget row")
            elif root_state is None or root_state[0] < cursor.initial_root_budget:
                raise StoreConflict("foreground composition lost its captured finite root authorization")
            abort = Cancellation()
            run_abort_id = uuid4().hex
            self._cancellations.register_run(record.session_id, run_abort_id, abort)
            try:
                self._tool_execution.report(execution, call, result)
                result_after = self._turn_driver.drive(execution)
                if session.parent_session_id is not None and _terminal_run_result(result_after):
                    child_now = self.store.session(record.session_id)
                    notify = self._delegation._notify_requested(child_now, self.store.events(record.session_id))
                    self._delegation._publish_child_terminal(
                        session.parent_session_id,
                        record.session_id,
                        run_id=result_after.run_id,
                        status=_child_run_status(result_after),
                        output=result_after.output,
                        error=result_after.error,
                        stop_cause=result_after.stop_cause,
                        label="",
                        notify=notify,
                        deliver=False,
                        budget_exhaustion=result_after.budget_exhaustion,
                    )
                    if notify:
                        resumed_notice = (
                            session.parent_session_id,
                            child_completion_notice_id(session.parent_session_id, record.session_id, result_after.run_id),
                        )
            except StoreConflict:
                if self.store.session(record.session_id).status is not SessionStatus.WAITING:
                    return
                raise
            finally:
                self._cancellations.unregister_run(record.session_id)
        if resumed_notice is not None:
            self._delegation._deliver_child_notice(*resumed_notice)
        self._continuation_scheduler.drain_deferred_requests(record.session_id, foreground_composition_id=composition_id)
        self._background_execution.drain_pending(record.session_id)
        self._run_coordinator.drive_pending(record.session_id)
        if session.parent_session_id is not None:
            self._delegation.notify_child_state_changed()

    def recover_foreground_compositions(self) -> None:
        """Exhaustively recover parked compositions in bounded session-id pages."""

        def _session_pages():
            after_session_id: str | None = None
            while True:
                page = self.store.sessions_page(str(self.workspace), after_session_id, 128)
                if not page:
                    return
                yield from page
                after_session_id = page[-1].session_id

        for session in _session_pages():
            if session.archived_at is not None:
                continue
            checkpoint = self.store.checkpoint(session.session_id)
            if checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL or not isinstance(checkpoint.payload, Mapping):
                continue
            composition_id = checkpoint.payload.get("composition_id")
            if not isinstance(composition_id, str) or not composition_id:
                continue
            record = self.store.background_action(composition_id)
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
            self._deferred_cancellation.cancel_foreground_tool_requests(
                session.session_id,
                composition_id,
                status=request_status,
                stop_cause=stop_cause,
                reason=reason,
            )
            terminal = next(
                (
                    event
                    for event in self.store.events(session.session_id)
                    if event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == composition_id
                ),
                None,
            )
            if terminal is None and not self.settle_foreground_composition(composition_id, reason, status=status):
                continue
            try:
                self.store.complete_background_action(composition_id, status=ContinuationStatus.COMPLETED)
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
        record = self.store.background_action(composition_id)
        if record is None:
            return False
        with self.session_lock(record.session_id):
            current = self.store.background_action(composition_id)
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
        composition_id = record.continuation_id
        session = self.store.session(record.session_id)
        checkpoint = self.store.checkpoint(record.session_id)
        if (
            checkpoint is None
            or checkpoint.kind is CheckpointKind.TERMINAL
            or checkpoint.revision_id != self.revision_id
            or checkpoint.run_id != session.run_id
            or record.revision_id != self.revision_id
            or record.owner == ""
            or not isinstance(checkpoint.payload, Mapping)
        ):
            return False
        cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        if cursor.foreground_resume_payload is None:
            request_status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"] = "interrupted"
            stop_cause: StopCause = "owner_cancel" if status == "cancelled" else ("error" if status == "failed" else "shutdown")
            self._deferred_cancellation.cancel_foreground_tool_requests(
                record.session_id,
                composition_id,
                status=request_status,
                stop_cause=stop_cause,
                reason=reason,
            )
            session = self.store.session(record.session_id)
            checkpoint = self.store.checkpoint(record.session_id)
            if (
                checkpoint is None
                or checkpoint.kind is CheckpointKind.TERMINAL
                or checkpoint.revision_id != self.revision_id
                or checkpoint.run_id != session.run_id
                or not isinstance(checkpoint.payload, Mapping)
            ):
                return False
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        events = bound_session_events(self.store, session)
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
                        self._tool_execution.report(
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
                        if isinstance(request_id, str) and request_id not in self._background_execution.terminal_request_ids(events):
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
            self._commit_pipeline.commit(execution, SessionStatus.WAITING, CheckpointKind.READY, *settlement_events)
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
            self._commit_pipeline.commit_public_staged(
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
                for event in self.store.events(record.session_id)
            )
        return True

    def _commit_tool_wait_events(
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
        self.store.commit_staged(
            session_id,
            expected_sequence=expected_session.last_event_sequence,
            expected_run_id=expected_session.run_id,
            run_id=run_id or expected_session.run_id or uuid4().hex,
            revision_id=self.revision_id,
            events=self._commit_pipeline.stamp_fact_owners(events),
            status=target_status,
            checkpoint_kind=target_checkpoint_kind,
            checkpoint_payload=checkpoint_payload,
        )
        self.notify_commit()
