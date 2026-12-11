"""Deferred tool-request cancellation sweeps for stopped actions and compositions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal, Protocol
from uuid import uuid4

from ...sdk.codec import encode_tool_result
from ...sdk.hooks import StopCause
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolFailure
from ..background_execution import BackgroundExecution
from ..events import EventType
from ..execution import (
    DeferredToolRequest,
    _Cursor,
    _Execution,
    bound_session_events,
    committed_event,
    deferred_cancellation_draft,
    pending_tool_call,
)
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    SequenceConflict,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StoreConflict,
)
from ._capability import _Snapshot
from .governance import GovernanceSnapshot

_DEFERRED_CANCEL_STATUS = Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"]


class DeferredCancellationHost(Protocol):
    """Core capabilities required by the deferred-request cancellation sweeps."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def snapshot(self) -> _Snapshot: ...

    @property
    def background_execution(self) -> BackgroundExecution: ...

    def lifecycle_events(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        kind: Literal["session_start", "session_end"],
        *,
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
    ) -> tuple[EventDraft, ...]: ...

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
    ) -> None: ...


class DeferredCancellationManager:
    """Cancellation sweeps for deferred tool requests owned by stopped work."""

    def __init__(self, host: DeferredCancellationHost) -> None:
        self._host = host

    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: _DEFERRED_CANCEL_STATUS,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None:
        self._cancel_deferred_tool_requests(
            session_id,
            action_id,
            action_key="background_action_id",
            status=status,
            stop_cause=stop_cause,
            reason=reason,
        )

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: _DEFERRED_CANCEL_STATUS,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None:
        self._cancel_deferred_tool_requests(
            session_id,
            composition_id,
            action_key="foreground_composition_id",
            status=status,
            stop_cause=stop_cause,
            reason=reason,
        )

    def _cancel_deferred_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        action_key: Literal["background_action_id", "foreground_composition_id"],
        status: _DEFERRED_CANCEL_STATUS,
        stop_cause: StopCause | None,
        reason: str,
    ) -> None:
        while True:
            expected_session = self._host.store.session(session_id)
            events = bound_session_events(self._host.store, expected_session)
            terminal_request_ids = self._host.background_execution.terminal_request_ids(events)
            requests = [
                event
                for event in events
                if event.event_type == EventType.TOOL_DEFERRED
                and event.payload.get(action_key) == action_id
                and event.payload.get("result_delivery") == "requester"
                and event.payload.get("request_id") not in terminal_request_ids
            ]
            if not requests:
                return
            terminal_events: list[EventDraft] = []
            request_intents: dict[int, bool] = {}
            for request in requests:
                decoded = DeferredToolRequest.from_event(request)
                if decoded.request_id is None:
                    continue
                intent_exists = any(
                    event.event_type == EventType.TOOL_INTENT and event.payload.get("batch_sequence") == request.sequence for event in events
                )
                request_intents[request.sequence] = intent_exists
                if status == "cancelled" and intent_exists:
                    continue
                terminal_events.append(
                    deferred_cancellation_draft(
                        decoded,
                        action_key=action_key,
                        action_id=action_id,
                        request_id=decoded.request_id,
                        status=status,
                        reason=reason,
                        stop_cause=stop_cause,
                        dispatched_without_completion=intent_exists and status in {"interrupted", "core_lost"},
                    )
                )
            if not terminal_events:
                return
            checkpoint = self._host.store.checkpoint(session_id)
            checkpoint_payload: Mapping[str, object] | None = None
            checkpoint_kind: CheckpointKind | None = None
            new_status: SessionStatus | None = None
            terminal_run_id: str | None = None
            if checkpoint is not None and checkpoint.kind is not CheckpointKind.TERMINAL and isinstance(checkpoint.payload, Mapping):
                cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
                current_request = next((request for request in requests if request.sequence == cursor.deferred_sequence), None)
                if (
                    current_request is not None
                    and current_request.payload.get(action_key) == action_id
                    and (not request_intents.get(current_request.sequence, False) or status == "core_lost")
                ):
                    approval_id: str | None = None
                    if cursor.approval_sequence is not None:
                        approval = next(
                            (
                                event
                                for event in events
                                if event.sequence == cursor.approval_sequence and event.event_type == EventType.APPROVAL_REQUESTED
                            ),
                            None,
                        )
                        raw_approval_id = None if approval is None else approval.payload.get("request_id")
                        approval_id = raw_approval_id if isinstance(raw_approval_id, str) else None
                    if approval_id is not None and not any(
                        event.event_type == EventType.APPROVAL_DECIDED and event.payload.get("request_id") == approval_id for event in events
                    ):
                        terminal_events.append(
                            EventDraft(
                                EventType.APPROVAL_DECIDED,
                                "core",
                                "core",
                                {"request_id": approval_id, "decision": "deny", "reason": reason},
                            )
                        )
                    if cursor.ask_sequence is not None:
                        ask = next(
                            (event for event in events if event.sequence == cursor.ask_sequence and event.event_type == EventType.ASK_REQUESTED),
                            None,
                        )
                        raw_ask_id = None if ask is None else ask.payload.get("request_id")
                        ask_id = raw_ask_id if isinstance(raw_ask_id, str) else cursor.ask_request_id
                        if isinstance(ask_id, str) and not any(
                            event.event_type == EventType.ASK_ANSWERED and event.payload.get("request_id") == ask_id for event in events
                        ):
                            terminal_events.append(
                                EventDraft(EventType.ASK_ANSWERED, "core", "core", {"request_id": ask_id, "status": "cancelled", "values": {}})
                            )
                    restore_parent = (
                        action_key == "foreground_composition_id"
                        and cursor.foreground_resume_payload is not None
                        and cursor.composition_id == action_id
                    )
                    if restore_parent:
                        parent_cursor = _Cursor.model_validate(cursor.foreground_resume_payload)
                        composition_sequence = parent_cursor.composition_sequence
                        if parent_cursor.composition_id != action_id or composition_sequence is None:
                            raise StoreConflict("foreground cancellation lost its parent composition binding")
                        parent_run_id = expected_session.run_id or checkpoint.run_id
                        if not parent_run_id:
                            raise StoreConflict("foreground cancellation lost its parked run identity")
                        parent_execution = _Execution(expected_session, parent_cursor, events, parent_run_id)
                        composition_request = committed_event(
                            parent_execution,
                            composition_sequence,
                            EventType.COMPOSITION_REQUESTED,
                        )
                        _, parent_call = pending_tool_call(parent_execution)
                        if (
                            composition_request.payload.get("composition_id") != action_id
                            or composition_request.payload.get("tool_name") != parent_call.tool_name
                        ):
                            raise StoreConflict("foreground cancellation no longer matches its parked tool")
                        if not any(
                            event.event_type == EventType.COMPOSITION_SETTLED and event.payload.get("composition_id") == action_id for event in events
                        ):
                            terminal_events.append(
                                EventDraft(
                                    EventType.COMPOSITION_SETTLED,
                                    "core",
                                    "core",
                                    {
                                        "composition_id": action_id,
                                        "owner": composition_request.payload.get("owner", ""),
                                        "revision_id": composition_request.payload.get("revision_id", ""),
                                        "tool_name": parent_call.tool_name,
                                        "status": "cancelled" if status == "cancelled" else "interrupted",
                                        "result": encode_tool_result(ToolFailure(parent_call.tool_name, reason)),
                                    },
                                )
                            )
                        terminal_run_id = parent_run_id
                        checkpoint_payload = parent_cursor.model_dump(mode="json")
                        checkpoint_kind = CheckpointKind.READY
                        new_status = SessionStatus.WAITING
                    else:
                        run_payload: dict[str, object] = {
                            "reason": reason,
                            "logical_turn": cursor.logical_turn,
                            "deferred_request_id": current_request.payload.get("request_id"),
                            action_key: action_id,
                        }
                        if stop_cause is not None:
                            run_payload["stop_cause"] = stop_cause
                        terminal_events.append(EventDraft(EventType.RUN_INTERRUPTED, "core", "core", run_payload))
                        terminal_run_id = expected_session.run_id or (checkpoint.run_id if checkpoint is not None else None) or uuid4().hex
                        execution = _Execution(expected_session, cursor, events, terminal_run_id)
                        terminal_events.extend(
                            self._host.lifecycle_events(
                                execution,
                                self._host.snapshot,
                                "session_end",
                                status="interrupted",
                                error=reason,
                            )
                        )
                        cursor.batch_sequence = None
                        cursor.next_call = 0
                        cursor.intent_sequence = None
                        cursor.approval_sequence = None
                        cursor.ask_sequence = None
                        cursor.ask_request_id = None
                        cursor.deferred_sequence = None
                        cursor.deferred_depth = 0
                        cursor.deferred_action_id = None
                        cursor.deferred_origin_tools = None
                        cursor.deferred_origin_readonly = None
                        cursor.deferred_authority_missing = False
                        checkpoint_payload = cursor.model_dump(mode="json")
                        checkpoint_kind = CheckpointKind.TERMINAL
                        new_status = SessionStatus.INTERRUPTED
            try:
                self._host._commit_tool_wait_events(
                    session_id,
                    expected_session,
                    terminal_events,
                    status=new_status,
                    checkpoint_kind=checkpoint_kind,
                    checkpoint_payload=checkpoint_payload,
                    run_id=terminal_run_id,
                )
                return
            except SequenceConflict:
                continue
