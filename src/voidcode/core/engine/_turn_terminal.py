"""Terminal turn outcomes: cancellation stop, failure, and result construction."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Literal

from ...sdk.client import BudgetExhaustion
from ...sdk.codec import decode_tool_call, encode_tool_result
from ...sdk.hooks import StopCause
from ...sdk.tools import ToolFailure
from ..events import EventType
from ..execution import _Cursor, _Execution, committed_event, wire_object
from ..storage.store import CheckpointKind, ContinuationStatus, EventDraft, SessionStatus, StoreConflict, StoredEvent
from ._turn_contracts import CoreResult, TurnDriverState


class TurnTerminalMixin(TurnDriverState):
    """Terminal turn outcomes: stop, fail, and result construction."""

    def stop(
        self,
        execution: _Execution,
        message: str,
        *,
        stop_cause: StopCause = "user_stop",
        budget_exhaustion: BudgetExhaustion | None = None,
    ) -> CoreResult:
        """Stop a run without replaying an abandoned native batch."""
        cursor = execution.cursor
        bridge_cursor = cursor
        bridge_request: StoredEvent | None = None
        bridge_action_key: Literal["background_action_id", "foreground_composition_id"] | None = None
        bridge_action_id: str | None = None
        bridge_request_id: str | None = None
        if bridge_cursor.deferred_sequence is not None:
            candidate = committed_event(execution, bridge_cursor.deferred_sequence, EventType.TOOL_DEFERRED)
            background_id = candidate.payload.get("background_action_id")
            foreground_id = candidate.payload.get("foreground_composition_id")
            if isinstance(background_id, str):
                if bridge_cursor.deferred_action_id != background_id:
                    raise StoreConflict("deferred background request identity changed before stop")
                bridge_action_key = "background_action_id"
                bridge_action_id = background_id
            elif isinstance(foreground_id, str):
                if bridge_cursor.composition_id != foreground_id:
                    raise StoreConflict("deferred foreground request identity changed before stop")
                bridge_action_key = "foreground_composition_id"
                bridge_action_id = foreground_id
            if bridge_action_key is not None:
                bridge_request = candidate
                request_id = candidate.payload.get("request_id")
                if not isinstance(request_id, str) or not request_id:
                    raise StoreConflict("deferred request has no stable request id")
                bridge_request_id = request_id
        bridge_not_dispatched = bridge_request is not None and bridge_cursor.intent_sequence is None
        if cursor.foreground_resume_payload is not None:
            parent_payload = cursor.foreground_resume_payload
            cursor.stop_cause = stop_cause
            if cursor.batch_sequence is not None or cursor.deferred_sequence is not None:
                self._host.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
            cursor = _Cursor.model_validate(parent_payload)
            execution.cursor = cursor
            cursor.stop_cause = stop_cause
        cursor.stop_cause = stop_cause
        deliberate = stop_cause in ("user_stop", "owner_cancel")
        skip_batch_interrupt = bridge_not_dispatched and bridge_action_key == "background_action_id"
        if (
            (deliberate or bridge_request is not None or cursor.composition_id is not None)
            and not skip_batch_interrupt
            and (cursor.batch_sequence is not None or cursor.deferred_sequence is not None)
        ):
            self._host.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
        checkpoint_kind = CheckpointKind.TERMINAL if deliberate else CheckpointKind.INTERRUPTED
        self._host.cancel_pending_continuations(execution.session.session_id, "core")
        stop_payload: dict[str, object] = {
            "reason": message,
            "stop_cause": stop_cause,
            "logical_turn": cursor.logical_turn,
            **({"budget_exhaustion": asdict(budget_exhaustion)} if budget_exhaustion is not None else {}),
            **self._host.measured_run_elapsed_fields(execution),
        }
        if bridge_request_id is not None and bridge_action_id is not None and bridge_action_key is not None:
            stop_payload["deferred_request_id"] = bridge_request_id
            stop_payload[bridge_action_key] = bridge_action_id
        if cursor.composition_id is not None:
            stop_payload["foreground_composition_id"] = cursor.composition_id
        stop_event = EventDraft(EventType.RUN_INTERRUPTED, "core", "core", stop_payload)
        terminal_events: list[EventDraft] = []
        if bridge_not_dispatched and bridge_action_key == "background_action_id" and bridge_request is not None:
            if budget_exhaustion is not None and stop_cause == "limit_reached":
                terminal_status: Literal["cancelled", "interrupted", "budget_exhausted"] = "budget_exhausted"
            elif deliberate:
                terminal_status = "cancelled"
            else:
                terminal_status = "interrupted"
            terminal_payload: dict[str, object] = {
                "request_id": bridge_request_id,
                "background_action_id": bridge_action_id,
                "owner": bridge_request.payload.get("requester", ""),
                "revision_id": bridge_request.payload.get("expected_revision", ""),
                "tool_name": decode_tool_call(wire_object(bridge_request.payload["call"], "deferred tool call")).tool_name,
                "status": terminal_status,
                "reason": message,
                "stop_cause": stop_cause,
            }
            if budget_exhaustion is not None:
                terminal_payload["budget_exhaustion"] = asdict(budget_exhaustion)
            terminal_events.append(EventDraft(EventType.TOOL_DEFERRED_CANCELLED, "core", "plugin", terminal_payload))
            cursor.deferred_sequence = None
            cursor.deferred_depth = 0
            cursor.deferred_action_id = None
            cursor.deferred_origin_tools = None
            cursor.deferred_origin_readonly = None
            cursor.deferred_authority_missing = False
            cursor.batch_sequence = None
            cursor.next_call = 0
            cursor.intent_sequence = None
            cursor.approval_sequence = None
        if cursor.composition_id is not None:
            terminal_ids = {
                event.payload.get("request_id")
                for event in execution.events
                if event.event_type == EventType.TOOL_DEFERRED_CANCELLED
                or (event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED} and event.payload.get("deferred") is True)
            }
            terminal_ids.update(event.payload.get("request_id") for event in terminal_events if event.event_type == EventType.TOOL_DEFERRED_CANCELLED)
            terminal_status = (
                "budget_exhausted"
                if budget_exhaustion is not None and stop_cause == "limit_reached"
                else "cancelled"
                if deliberate
                else "interrupted"
            )
            for request in execution.events:
                request_id = request.payload.get("request_id")
                if (
                    request.event_type != EventType.TOOL_DEFERRED
                    or request.payload.get("foreground_composition_id") != cursor.composition_id
                    or request.payload.get("result_delivery") != "requester"
                    or not isinstance(request_id, str)
                    or request_id in terminal_ids
                ):
                    continue
                call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
                payload: dict[str, object] = {
                    "request_id": request_id,
                    "foreground_composition_id": cursor.composition_id,
                    "owner": request.payload.get("requester", ""),
                    "revision_id": request.payload.get("expected_revision", ""),
                    "tool_name": call.tool_name,
                    "status": terminal_status,
                    "reason": message,
                    "stop_cause": stop_cause,
                }
                if budget_exhaustion is not None:
                    payload["budget_exhaustion"] = asdict(budget_exhaustion)
                intent_exists = any(
                    event.event_type == EventType.TOOL_INTENT and event.payload.get("batch_sequence") == request.sequence
                    for event in execution.events
                )
                if intent_exists:
                    payload["execution"] = {
                        "cancellation_signalled": stop_cause in {"user_stop", "owner_cancel", "shutdown"},
                        "execution_stopped": False,
                        "side_effect_state": "unknown",
                    }
                terminal_events.append(EventDraft(EventType.TOOL_DEFERRED_CANCELLED, "core", "plugin", payload))
                terminal_ids.add(request_id)
            if cursor.composition_sequence is not None and not any(
                event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == cursor.composition_id
                for event in execution.events
            ):
                composition_request = committed_event(execution, cursor.composition_sequence, EventType.COMPOSITION_REQUESTED)
                tool_name = composition_request.payload.get("tool_name")
                if not isinstance(tool_name, str) or not tool_name:
                    raise StoreConflict("foreground composition has no tool identity at stop")
                terminal_events.append(
                    EventDraft(
                        EventType.COMPOSITION_SETTLED,
                        "core",
                        "core",
                        {
                            "composition_id": cursor.composition_id,
                            "owner": composition_request.payload.get("owner", ""),
                            "revision_id": composition_request.payload.get("revision_id", ""),
                            "tool_name": tool_name,
                            "status": "cancelled" if deliberate else "interrupted",
                            "result": encode_tool_result(ToolFailure(tool_name, message)),
                        },
                    )
                )
        terminal_events.append(stop_event)
        # A stop is this run's terminal event too: the hook outcome rides the same atomic
        # commit as RUN_INTERRUPTED, and the durable per-run guard prevents a duplicate
        # end when this session is later resumed under a new run identity.
        terminal_events.extend(
            self._host.lifecycle_events(
                execution,
                self._host.snapshot,
                "session_end",
                status="interrupted",
                error=message,
            )
        )
        if deliberate and cursor.continuation_id is not None:
            self._host.commit(
                execution,
                SessionStatus.INTERRUPTED,
                checkpoint_kind,
                *terminal_events,
                completed_continuation_id=cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.CANCELLED,
            )
        else:
            self._host.commit(execution, SessionStatus.INTERRUPTED, checkpoint_kind, *terminal_events)
        return self.result(
            execution,
            error=message,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
        )

    def fail(self, execution: _Execution, message: str) -> CoreResult:
        execution.cursor.stop_cause = "error"
        self._host.commit(
            execution,
            SessionStatus.FAILED,
            CheckpointKind.TERMINAL,
            EventDraft(
                EventType.RUN_FAILED,
                "core",
                "core",
                {"error": message, "logical_turn": execution.cursor.logical_turn, **self._host.measured_run_elapsed_fields(execution)},
            ),
            *self._host.lifecycle_events(execution, self._host.snapshot, "session_end", status="failed", error=message),
            completed_continuation_id=execution.cursor.continuation_id,
            completed_continuation_status=ContinuationStatus.FAILED,
        )
        return self.result(execution, error=message, stop_cause="error")

    def _pending_composition(self, execution: _Execution) -> Mapping[str, object] | None:
        cursor = execution.cursor
        composition_id = cursor.composition_id
        composition_sequence = cursor.composition_sequence
        if composition_sequence is None and isinstance(cursor.foreground_resume_payload, Mapping):
            composition_id = cursor.foreground_resume_payload.get("composition_id")
            composition_sequence = cursor.foreground_resume_payload.get("composition_sequence")
        if not isinstance(composition_id, str) or type(composition_sequence) is not int:
            return None
        event = next(
            (item for item in execution.events if item.sequence == composition_sequence and item.event_type == EventType.COMPOSITION_REQUESTED),
            None,
        )
        if event is None or event.payload.get("composition_id") != composition_id:
            return None
        return dict(event.payload)

    def result(
        self,
        execution: _Execution,
        *,
        output: str | None = None,
        error: str | None = None,
        pending_approval: Mapping[str, object] | None = None,
        pending_composition: Mapping[str, object] | None = None,
        pending_ask: Mapping[str, object] | None = None,
        stop_cause: StopCause | None = None,
        budget_exhaustion: BudgetExhaustion | None = None,
    ) -> CoreResult:
        if pending_composition is None:
            pending_composition = self._pending_composition(execution)
        return CoreResult(
            execution.session.session_id,
            execution.run_id,
            self._host.revision_id,
            execution.session.status,
            output=output,
            error=error,
            pending_approval=pending_approval,
            pending_composition=pending_composition,
            pending_ask=pending_ask,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
        )
