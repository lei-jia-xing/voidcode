"""Governed turn execution loop and provider turn streaming.

One TurnDriver class: terminal decisions, approval policy, provider streaming,
and the drive loop, over the TurnExecutionHost contract.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import Enum
from typing import Literal
from uuid import uuid4

from ...sdk.codec import decode_provider_result, decode_tool_call, encode_provider_result, encode_tool_call, encode_tool_result
from ...sdk.hooks import StopCause, ToolPolicyAsk, ToolPolicyDecision, ToolPolicyDeny
from ...sdk.provider import (
    ProviderDoneReason,
    ProviderExecutionError,
    ProviderMessage,
    ProviderReasoningEffort,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from ...sdk.services import BudgetExhaustion
from ...sdk.tools import ToolCall, ToolDiagnostics, ToolEffect, ToolFailure, extract_diff_preview
from ..budget import budget_block
from ..cancellation import Cancellation
from ..coverage import fit_output_tokens_to_context_window
from ..events import EventType
from ..execution import (
    DeferredToolRequest,
    RewriteStep,
    ToolIntentPayload,
    _Cursor,
    _Execution,
    committed_event,
    deferred_cancellation_draft,
    find_pending_deferred_request,
    pending_tool_call,
    wire_object,
)
from ..retry import MAX_ATTEMPTS, _backoff_or_raise, _retry_delay_seconds, should_retry
from ..storage.store import (
    CheckpointBinding,
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    RootBudgetExhausted,
    SessionOverlayRecord,
    SessionStatus,
    StoreConflict,
    StoredEvent,
)
from ._loop_guard import ToolCallLoopGuard, last_completed_native_batch
from ._turn_contracts import MODEL_CONFIGURATION_GUIDANCE, CoreResult, CoreRunStatus, TurnExecutionHost, TurnExecutionSnapshot
from .governance import request_window, tool_schema_characters

"""Terminal turn outcomes: cancellation stop, failure, and result construction."""


@dataclass(frozen=True, slots=True)
class TerminalStopDecision:
    """Pure decision outcome for stopping a run before executing transaction commits."""

    deliberate: bool
    interrupt_foreground_batch: bool
    interrupt_active_batch: bool
    skip_batch_interrupt: bool
    emit_bridge_cancellation: bool
    checkpoint_kind: CheckpointKind
    deferred_terminal_status: Literal["cancelled", "interrupted", "budget_exhausted"]


def decide_terminal_stop(
    *,
    stop_cause: StopCause,
    budget_exhaustion: BudgetExhaustion | None,
    foreground_has_pending_batch: bool,
    active_has_pending_batch: bool,
    active_composition_id: str | None,
    bridge_action_key: Literal["background_action_id", "foreground_composition_id"] | None,
    bridge_not_dispatched: bool,
) -> TerminalStopDecision:
    """Classify batch interruption, checkpoint finality, and deferred cancellation status."""
    deliberate = stop_cause in ("user_stop", "owner_cancel")
    skip_batch_interrupt = bridge_not_dispatched and bridge_action_key == "background_action_id"
    interrupt_active_batch = (
        (deliberate or bridge_action_key is not None or active_composition_id is not None) and not skip_batch_interrupt and active_has_pending_batch
    )
    deferred_terminal_status: Literal["cancelled", "interrupted", "budget_exhausted"] = (
        "budget_exhausted" if budget_exhaustion is not None and stop_cause == "limit_reached" else "cancelled" if deliberate else "interrupted"
    )
    return TerminalStopDecision(
        deliberate=deliberate,
        interrupt_foreground_batch=foreground_has_pending_batch,
        interrupt_active_batch=interrupt_active_batch,
        skip_batch_interrupt=skip_batch_interrupt,
        emit_bridge_cancellation=bridge_not_dispatched and bridge_action_key == "background_action_id",
        checkpoint_kind=CheckpointKind.TERMINAL if deliberate else CheckpointKind.INTERRUPTED,
        deferred_terminal_status=deferred_terminal_status,
    )


def _deferred_stop_bridge(
    execution: _Execution,
    bridge_cursor: _Cursor,
) -> tuple[
    DeferredToolRequest | None,
    Literal["background_action_id", "foreground_composition_id"] | None,
    str | None,
    str | None,
]:
    if bridge_cursor.deferred_sequence is None:
        return None, None, None, None
    req = DeferredToolRequest.from_event(committed_event(execution, bridge_cursor.deferred_sequence, EventType.TOOL_DEFERRED))
    action_key: Literal["background_action_id", "foreground_composition_id"] | None = None
    action_id: str | None = None
    if req.background_action_id is not None:
        if bridge_cursor.deferred_action_id != req.background_action_id:
            raise StoreConflict("deferred background request identity changed before stop")
        action_key = "background_action_id"
        action_id = req.background_action_id
    elif req.foreground_composition_id is not None:
        if bridge_cursor.composition_id != req.foreground_composition_id:
            raise StoreConflict("deferred foreground request identity changed before stop")
        action_key = "foreground_composition_id"
        action_id = req.foreground_composition_id
    if action_key is None:
        return None, None, None, None
    if req.request_id is None:
        raise StoreConflict("deferred request has no stable request id")
    return req, action_key, action_id, req.request_id


"""Turn policy: tool approvals, budgets, abort checks, deferred calls, and readonly batch eligibility."""


class ToolApprovalAction(Enum):
    """Action selected by the tool approval gate."""

    INVOKE = "invoke"
    REQUEST = "request"
    REFUSE_UNATTENDED = "refuse_unattended"


@dataclass(frozen=True, slots=True)
class ToolApprovalState:
    """Typed facts needed to decide whether a tool may be invoked."""

    approval_required: bool
    policy_satisfied: bool
    interaction: Literal["interactive", "unattended"] | None


def decide_tool_approval(state: ToolApprovalState) -> ToolApprovalAction:
    """Select invoke, request, or unattended refusal without performing governance I/O."""
    if not state.approval_required or state.policy_satisfied:
        return ToolApprovalAction.INVOKE
    if state.interaction == "unattended":
        return ToolApprovalAction.REFUSE_UNATTENDED
    return ToolApprovalAction.REQUEST


"""Provider turn streaming: aggregate events, decode tool calls, retry before first byte."""


def _tool_calls_from_content(content: str, *, provider_name: str, model_name: str) -> tuple[ToolCall, ...]:
    """Decode one whole-message tool content event into turn tool calls."""
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ProviderExecutionError(
            kind="provider_error",
            provider_name=provider_name,
            model_name=model_name,
            message="provider stream tool content was not JSON",
            retryable=False,
        ) from exc
    if isinstance(payload, Mapping) and isinstance(payload.get("tool_calls"), list):
        items = payload["tool_calls"]
    elif isinstance(payload, Mapping):
        items = [payload]
    else:
        raise ProviderExecutionError(
            kind="provider_error",
            provider_name=provider_name,
            model_name=model_name,
            message="provider stream tool content was not an object",
            retryable=False,
        )
    calls: list[ToolCall] = []
    for item in items:
        if not isinstance(item, Mapping) or not isinstance(item.get("tool_name"), str) or not item["tool_name"]:
            raise ProviderExecutionError(
                kind="provider_error",
                provider_name=provider_name,
                model_name=model_name,
                message="provider stream tool content was malformed",
                retryable=False,
            )
        arguments = item.get("arguments", {})
        if not isinstance(arguments, Mapping):
            raise ProviderExecutionError(
                kind="provider_error",
                provider_name=provider_name,
                model_name=model_name,
                message="provider stream tool content arguments were not an object",
                retryable=False,
            )
        call_id = item.get("tool_call_id")
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            raise ProviderExecutionError(
                kind="provider_error",
                provider_name=provider_name,
                model_name=model_name,
                message="provider stream tool content id was malformed",
                retryable=False,
            )
        calls.append(ToolCall(tool_name=item["tool_name"], arguments=dict(arguments), tool_call_id=call_id))
    return tuple(calls)


def _tool_call_from_entry(entry: Mapping[str, object]) -> ToolCall:
    """One aggregated lifecycle entry into its turn tool call; malformed entries fail the turn."""
    name = entry.get("tool_name")
    arguments = entry.get("arguments")
    call_id = entry.get("tool_call_id")
    if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
        raise ProviderExecutionError(
            kind="provider_error",
            provider_name="",
            model_name="",
            message="provider stream ended with an incomplete tool call",
            retryable=False,
        )
    if call_id is not None and (not isinstance(call_id, str) or not call_id):
        raise ProviderExecutionError(
            kind="provider_error",
            provider_name="",
            model_name="",
            message="provider stream tool call id was malformed",
            retryable=False,
        )
    return ToolCall(tool_name=name, arguments=dict(arguments), tool_call_id=call_id)


"""Governed drive loop: provider dispatch, native batches, approvals, and stops."""


MAX_PAUSED_TURN_CONTINUATIONS = 4


def _resolve_overlay_overrides(
    overlays: Sequence[SessionOverlayRecord],
) -> tuple[str | None, ProviderReasoningEffort | None]:
    model_owners = [row for row in overlays if row.model_override is not None]
    effort_owners = [row for row in overlays if row.reasoning_effort_override is not None]
    unique_models = {row.model_override for row in model_owners}
    unique_efforts = {row.reasoning_effort_override for row in effort_owners}
    if len(unique_models) > 1:
        owners = ", ".join(row.owner for row in model_owners)
        raise ValueError(f"conflicting active overlay model overrides from owners: {owners}")
    if len(unique_efforts) > 1:
        owners = ", ".join(row.owner for row in effort_owners)
        raise ValueError(f"conflicting active overlay reasoning_effort overrides from owners: {owners}")
    model_override = model_owners[0].model_override if model_owners else None
    effort_override = effort_owners[0].reasoning_effort_override if effort_owners else None
    return model_override, effort_override


@dataclass(frozen=True, slots=True)
class _ProviderDispatch:
    """One admitted provider dispatch: the request plus its billing identity."""

    request: ProviderTurnRequest
    messages: tuple[ProviderMessage, ...]
    provider_name: str
    model_name: str
    dispatch_id: str
    start_time_ms: int
    effective_abort: Cancellation


class TurnDriver:
    """Governed turn execution loop and provider turn streaming manager."""

    def __init__(self, host: TurnExecutionHost) -> None:
        self._host = host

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
        bridge_request, bridge_action_key, bridge_action_id, bridge_request_id = _deferred_stop_bridge(execution, bridge_cursor)
        bridge_not_dispatched = bridge_request is not None and bridge_cursor.intent_sequence is None
        foreground_resume = cursor.foreground_resume_payload
        foreground_has_pending_batch = foreground_resume is not None and (cursor.batch_sequence is not None or cursor.deferred_sequence is not None)
        final_cursor = _Cursor.model_validate(foreground_resume) if foreground_resume is not None else cursor
        decision = decide_terminal_stop(
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
            foreground_has_pending_batch=foreground_has_pending_batch,
            active_has_pending_batch=(final_cursor.batch_sequence is not None or final_cursor.deferred_sequence is not None),
            active_composition_id=final_cursor.composition_id,
            bridge_action_key=bridge_action_key,
            bridge_not_dispatched=bridge_not_dispatched,
        )
        if foreground_resume is not None:
            cursor.stop_cause = stop_cause
            if decision.interrupt_foreground_batch:
                self._host.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
            cursor = final_cursor
            execution.cursor = cursor
        cursor.stop_cause = stop_cause
        if decision.interrupt_active_batch:
            self._host.interrupt_batch(execution, budget_exhaustion=budget_exhaustion)
        self._host.cancel_pending_continuations(execution.session.session_id, "core")
        stop_payload: dict[str, object] = {
            "reason": message,
            "stop_cause": stop_cause,
            "logical_turn": cursor.logical_turn,
            **({"budget_exhaustion": asdict(budget_exhaustion)} if budget_exhaustion is not None else {}),
            **self._host.measured_run_elapsed_fields(execution, now_ms=self._host.now_ms()),
        }
        if bridge_request_id is not None and bridge_action_id is not None and bridge_action_key is not None:
            stop_payload["deferred_request_id"] = bridge_request_id
            stop_payload[bridge_action_key] = bridge_action_id
        if cursor.composition_id is not None:
            stop_payload["foreground_composition_id"] = cursor.composition_id
        stop_event = EventDraft(EventType.RUN_INTERRUPTED, "core", "core", stop_payload)
        terminal_events: list[EventDraft] = []
        if decision.emit_bridge_cancellation and bridge_request is not None and bridge_action_id is not None and bridge_request_id is not None:
            terminal_events.append(
                deferred_cancellation_draft(
                    bridge_request,
                    action_key="background_action_id",
                    action_id=bridge_action_id,
                    request_id=bridge_request_id,
                    status=decision.deferred_terminal_status,
                    reason=message,
                    stop_cause=stop_cause,
                    budget_exhaustion=budget_exhaustion,
                )
            )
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
            for request in execution.events:
                if request.event_type != EventType.TOOL_DEFERRED:
                    continue
                req = DeferredToolRequest.from_event(request)
                if (
                    req.foreground_composition_id != cursor.composition_id
                    or req.result_delivery != "requester"
                    or req.request_id is None
                    or req.request_id in terminal_ids
                ):
                    continue
                intent_exists = any(
                    event.event_type == EventType.TOOL_INTENT and event.payload.get("batch_sequence") == request.sequence
                    for event in execution.events
                )
                terminal_events.append(
                    deferred_cancellation_draft(
                        req,
                        action_key="foreground_composition_id",
                        action_id=cursor.composition_id,
                        request_id=req.request_id,
                        status=decision.deferred_terminal_status,
                        reason=message,
                        stop_cause=stop_cause,
                        budget_exhaustion=budget_exhaustion,
                        dispatched_without_completion=intent_exists,
                    )
                )
                terminal_ids.add(req.request_id)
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
                            "status": "cancelled" if decision.deliberate else "interrupted",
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
        if decision.deliberate and cursor.continuation_id is not None:
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.INTERRUPTED,
                decision.checkpoint_kind,
                *terminal_events,
                completed_continuation_id=cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.CANCELLED,
            )
        else:
            self._host.commit_pipeline.commit(execution, SessionStatus.INTERRUPTED, decision.checkpoint_kind, *terminal_events)
        return self.result(
            execution,
            error=message,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
        )

    def fail(self, execution: _Execution, message: str) -> CoreResult:
        execution.cursor.stop_cause = "error"
        self._host.commit_pipeline.commit(
            execution,
            SessionStatus.FAILED,
            CheckpointKind.TERMINAL,
            EventDraft(
                EventType.RUN_FAILED,
                "core",
                "core",
                {
                    "error": message,
                    "logical_turn": execution.cursor.logical_turn,
                    **self._host.measured_run_elapsed_fields(execution, now_ms=self._host.now_ms()),
                },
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

    def budget_admission(self, execution: _Execution) -> CoreResult | None:
        """Refuse dispatch when an active owner budget is already satisfied.

        Each metric is checked independently with its own unknown flag: a known
        input total with an unknown output total must still obey an input cap,
        and only the caps whose metric is genuinely unknown fail visibly.
        """
        for budget in self._host.session_budgets(execution.session.session_id):
            report = self._host.get_session_usage(
                execution.session.session_id,
                since_sequence=budget.since_sequence,
                session=execution.session,
            )
            block = budget_block(report, budget)
            if block is None:
                continue
            if block.unknown or block.exhaustion is None:
                return self.fail(execution, block.message)
            return self.stop(execution, block.message, stop_cause="limit_reached", budget_exhaustion=block.exhaustion)
        return None

    def abort_stop(self, execution: _Execution, session_abort: Cancellation | None) -> CoreResult | None:
        """Stop the run when the core or its session was cancelled."""
        if session_abort is not None and session_abort.cancelled:
            return self.stop(execution, session_abort.reason or "cancelled", stop_cause=session_abort.stop_cause or "user_stop")
        default_abort = self._host.default_abort
        if default_abort.cancelled:
            return self.stop(execution, default_abort.reason or "cancelled", stop_cause=default_abort.stop_cause or "shutdown")
        return None

    def next_deferred(self, execution: _Execution) -> StoredEvent | None:
        """Unsettled requests of this chain, in commit order; no synthetic provider turns."""
        pending = find_pending_deferred_request(
            execution.events,
            root_id=execution.cursor.root_id,
            background_action_id=execution.cursor.deferred_action_id,
            foreground_composition_id=execution.cursor.composition_id,
        )
        return None if pending is None else pending.event

    def _is_concurrent_readonly_call(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        *,
        scope: frozenset[str] | set[str] | tuple[str, ...] | None,
        effective_read_only: bool,
    ) -> bool:
        if scope is not None and call.tool_name not in scope:
            return False
        if execution.cursor.deferred_origin_tools is not None and call.tool_name not in execution.cursor.deferred_origin_tools:
            return False
        effective = self._host.catalog_tool(execution, snapshot, call.tool_name)
        if effective is None:
            return False
        definition = effective.definition
        if not frozenset(definition.effects).issubset({ToolEffect.READ}):
            return False
        if call.tool_name in snapshot.native_tools:
            return False
        if self._host.denial(call, definition, read_only=effective_read_only) is not None:
            return False
        matcher = getattr(snapshot.plugin_runtime, "pre_tool_hooks_for", None)
        if matcher is not None:
            if matcher(call.tool_name, frozenset(definition.effects)):
                return False
        elif any(call.tool_name in hook[1] or "*" in hook[1] for hook in snapshot.plugin_runtime.pre_tool_hooks):
            return False
        if snapshot.plugin_runtime.tool_policy_owner_for(call.tool_name, frozenset(definition.effects)) is not None:
            return False
        if self._host.needs_approval(definition) and not self._host.has_approval_policy(
            execution.session.session_id,
            call.tool_name,
            call.arguments,
            definition_digest=effective.digest,
            target_id=effective.target_id,
        ):
            return False
        return True

    def concurrent_readonly_prefix(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        calls: Sequence[ToolCall],
    ) -> tuple[ToolCall, ...]:
        """Return the contiguous leading prefix of approval-free ``READ`` calls before any barrier."""
        scope = execution.session.tool_allowlist
        effective_read_only = self._host.session_read_only(execution.session.session_id) or execution.cursor.deferred_origin_readonly is True
        prefix: list[ToolCall] = []
        for call in calls:
            if not self._is_concurrent_readonly_call(
                execution,
                snapshot,
                call,
                scope=scope,
                effective_read_only=effective_read_only,
            ):
                break
            prefix.append(call)
        return tuple(prefix)

    def stream_provider_turn(
        self,
        snapshot: TurnExecutionSnapshot,
        execution: _Execution,
        request: ProviderTurnRequest,
        *,
        provider_name: str,
        dispatch_id: str,
        dispatch_sequence: int,
        first_token_ms: list[int] | None = None,
    ) -> ProviderTurnResult:
        """Aggregate one provider stream into propose_turn's turn shape, with progress.

        Pre-first-byte retries are supported when the adapter/network failure is retryable.
        Once any bytes or tokens flow, retries are forbidden to prevent duplicate outputs.
        """
        session_id = execution.session.session_id
        for attempt in range(1, MAX_ATTEMPTS + 1):
            numbered = replace(request, attempt=attempt)
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            calls: dict[int, dict[str, object]] = {}
            contents: list[str] = []
            metadata: dict[str, object] = {}
            usage = None
            done_reason: ProviderDoneReason = "unknown"
            finish_reason_reported = False
            saw_done = False
            bytes_flowed = False
            stream_t0 = time.monotonic()

            def _mark_first_byte(started: float = stream_t0) -> None:
                nonlocal bytes_flowed
                if not bytes_flowed:
                    bytes_flowed = True
                    if first_token_ms is not None and not first_token_ms:
                        first_token_ms.append(max(0, int((time.monotonic() - started) * 1000)))

            try:
                for event in snapshot.plugin_runtime.stream_turn(numbered, provider=provider_name):
                    if event.kind == "delta" and event.text:
                        _mark_first_byte()
                        if event.channel == "reasoning":
                            reasoning_parts.append(event.text)
                            self._host.report_provider_progress(
                                session_id,
                                run_id=execution.run_id,
                                dispatch_id=dispatch_id,
                                dispatch_sequence=dispatch_sequence,
                                channel="reasoning",
                                text_delta=event.text,
                            )
                        else:
                            text_parts.append(event.text)
                            self._host.report_provider_progress(
                                session_id,
                                run_id=execution.run_id,
                                dispatch_id=dispatch_id,
                                dispatch_sequence=dispatch_sequence,
                                channel="text",
                                text_delta=event.text,
                            )
                    elif event.kind == "tool_call_start":
                        # Do not set bytes_flowed on bare tool_call_start: if the stream
                        # drops before any delta or content arrives, pre-first-byte retry is safe.
                        ordinal = event.tool_call_ordinal if event.tool_call_ordinal is not None else len(calls)
                        calls[ordinal] = {
                            "tool_call_id": event.tool_call_id,
                            "tool_name": event.tool_name,
                            "arguments": {},
                        }
                    elif event.kind == "tool_call_delta":
                        if event.arguments_delta:
                            _mark_first_byte()
                    elif event.kind == "tool_call_end":
                        _mark_first_byte()
                        ordinal = event.tool_call_ordinal if event.tool_call_ordinal is not None else len(calls)
                        entry = calls.setdefault(ordinal, {})
                        if event.tool_call_id is not None:
                            entry["tool_call_id"] = event.tool_call_id
                        if event.tool_name is not None:
                            entry["tool_name"] = event.tool_name
                        entry["arguments"] = dict(event.parsed_arguments or {})
                    elif event.kind == "content" and event.channel == "tool" and event.text:
                        _mark_first_byte()
                        contents.append(event.text)
                    elif event.kind == "error":
                        raise ProviderExecutionError(
                            kind=event.error_kind or "provider_error",
                            provider_name=provider_name,
                            model_name=request.model_name or "unknown",
                            message=event.error or "provider stream failed",
                            retryable=event.retryable,
                            retry_after=event.retry_after,
                        )
                    elif event.kind == "done":
                        saw_done = True
                        if event.done_reason is not None:
                            done_reason = event.done_reason
                        if event.usage is not None:
                            usage = event.usage
                        if event.metadata:
                            metadata.update(event.metadata)
                            finish_reason_reported = bool(event.metadata.get("finish_reason_reported", finish_reason_reported))
                if not saw_done:
                    raise ProviderExecutionError(
                        kind="provider_error",
                        provider_name=provider_name,
                        model_name=request.model_name or "unknown",
                        message="provider stream ended without a terminal event",
                        retryable=not bytes_flowed,
                    )
                try:
                    tool_calls = tuple(_tool_call_from_entry(entry) for _, entry in sorted(calls.items()))
                except ProviderExecutionError as exc:
                    raise ProviderExecutionError(
                        kind=exc.kind,
                        provider_name=provider_name,
                        model_name=request.model_name or "unknown",
                        message=exc.message,
                        retryable=False,
                    ) from exc
                for content in contents:
                    tool_calls += _tool_calls_from_content(content, provider_name=provider_name, model_name=request.model_name or "unknown")
                return ProviderTurnResult(
                    tool_calls=tool_calls,
                    output="".join(text_parts),
                    reasoning="".join(reasoning_parts) or None,
                    usage=usage,
                    done_reason=done_reason,
                    finish_reason_reported=finish_reason_reported,
                    metadata=metadata or None,
                )
            except ProviderExecutionError as exc:
                if bytes_flowed or not should_retry(exc) or attempt >= MAX_ATTEMPTS:
                    raise
                _backoff_or_raise(
                    request.abort_signal,
                    _retry_delay_seconds(exc, attempt),
                    provider=provider_name,
                    model=request.model_name or "unknown",
                )
        raise AssertionError("unreachable: retry loop always returns or raises")

    def _claim_deferred(self, execution: _Execution) -> CoreResult | Literal["continue"] | None:
        cursor = execution.cursor
        request = self.next_deferred(execution)
        if request is not None:
            cursor.deferred_sequence = request.sequence
            raw_depth = request.payload.get("depth", 0)
            cursor.deferred_depth = raw_depth if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) else 0
            if cursor.deferred_authority_missing:
                call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
                self._host.report(
                    execution,
                    call,
                    ToolFailure(
                        call.tool_name,
                        "deferred tool request lacks captured origin authorization",
                        diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "missing_origin_authorization"}),
                    ),
                )
                return "continue"
            try:
                self._host.commit_pipeline.commit(
                    execution,
                    SessionStatus.RUNNING,
                    CheckpointKind.READY,
                    reserve_root=True,
                )
            except RootBudgetExhausted as exc:
                exhaustion = BudgetExhaustion(
                    dimension="root_actions",
                    source="root_action_budget",
                    limit=exc.budget,
                    consumed=exc.reserved,
                    remaining=max(0, exc.budget - exc.reserved),
                    continue_with="extend_root_actions",
                )
                message = f"root action budget exhausted: consumed {exc.reserved} of {exc.budget}, remaining 0"
                if request.payload.get("result_delivery") == "requester" and (
                    request.payload.get("background_action_id") is not None or request.payload.get("foreground_composition_id") is not None
                ):
                    return self.stop(execution, message, stop_cause="limit_reached", budget_exhaustion=exhaustion)
                cursor.deferred_sequence = None
                cursor.deferred_depth = 0
                return self.stop(execution, message, stop_cause="limit_reached", budget_exhaustion=exhaustion)

        return None

    def _apply_staged_activation(self, execution: _Execution, *, snapshot: TurnExecutionSnapshot) -> tuple[CoreResult | None, TurnExecutionSnapshot]:
        self._host.stage_queued_activation_requests(execution)
        cursor = execution.cursor
        # A staged activation applies only here: the whole previous native batch has been
        # reported and committed, so no result can mix generations, and the request is
        # consumed durably in the same transaction as the switch.
        pending_request = self._host.pending_activation_request(execution)
        if pending_request is not None:
            outcome = self._host.activate(
                session_id=execution.session.session_id,
                source=str(pending_request.get("source") or "model"),
                request_id=str(pending_request.get("request_id", "")),
                target_revision_id=str(pending_request.get("target_revision_id", "")),
            )
            if outcome["activated"]:
                # This run is the automatic continuation the activation implied; the
                # next commit persists the consumed intent.
                execution.cursor.resume_intent = ""
            execution.session = self._host.store.session(execution.session.session_id)
            execution.events = list(self._host.store.events(execution.session.session_id))
            cursor = execution.cursor
            snapshot = self._host.snapshot
        if cursor.deferred_only:
            if cursor.foreground_resume_payload is not None:
                parent_run_id = cursor.foreground_resume_run_id
                if parent_run_id is None or parent_run_id != execution.session.run_id:
                    raise ValueError("foreground deferred checkpoint lost its parent run identity")
                execution.cursor = _Cursor.model_validate(cursor.foreground_resume_payload)
                execution.run_id = parent_run_id
                self._host.commit_pipeline.commit(execution, SessionStatus.WAITING, CheckpointKind.READY)
                return (self.result(execution), snapshot)
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.COMPLETED,
                CheckpointKind.TERMINAL,
                EventDraft(
                    EventType.RUN_COMPLETED,
                    "core",
                    "plugin",
                    {
                        "output": None,
                        "logical_turn": cursor.logical_turn,
                        **self._host.measured_run_elapsed_fields(execution, now_ms=self._host.now_ms()),
                    },
                ),
            )
            return (self.result(execution), snapshot)
        if cursor.max_steps is not None and cursor.step >= cursor.max_steps:
            exhaustion = BudgetExhaustion(
                dimension="provider_turns",
                source="max_steps",
                limit=cursor.max_steps,
                consumed=cursor.step,
                remaining=max(0, cursor.max_steps - cursor.step),
                continue_with="resume_with_max_steps",
            )
            message = f"provider turn cap exhausted: consumed {cursor.step} of {cursor.max_steps}, remaining 0"
            return (self.stop(execution, message, stop_cause="limit_reached", budget_exhaustion=exhaustion), snapshot)

        return (None, snapshot)

    def _dispatch_setup(
        self,
        execution: _Execution,
        dispatch_snapshot: TurnExecutionSnapshot,
        session_abort: Cancellation | None,
        default_abort: Cancellation,
    ) -> _ProviderDispatch | CoreResult:
        cursor = execution.cursor
        if not execution.lifecycle_started:
            self._host.lifecycle_events(execution, dispatch_snapshot, "session_start")
            execution.lifecycle_started = True
        try:
            overlays = self._host.session_overlay_records(execution.session.session_id)
            overlay_model, overlay_effort = _resolve_overlay_overrides(overlays)
        except ValueError as exc:
            return self.fail(execution, str(exc))
        if execution.cursor.model_override is not None:
            model = execution.cursor.model_override
            reasoning_effort = dispatch_snapshot.config.reasoning_effort
        else:
            model = overlay_model or dispatch_snapshot.config.model
            reasoning_effort = overlay_effort if overlay_effort is not None else dispatch_snapshot.config.reasoning_effort
        if model is None:
            return self.fail(execution, MODEL_CONFIGURATION_GUIDANCE)
        try:
            provider_name, model_name = self._host.validate_model_target(model, snapshot=dispatch_snapshot)
        except ValueError as exc:
            return self.fail(execution, str(exc))
        # Settle any earlier dispatch of this run that never completed BEFORE
        # context assembly: observers see unknown usage exactly once, and any
        # budget they set (even a zero cap) or cancellation they raise is
        # already durable when the admission checks below read it.
        self._host.settle_unsettled_dispatches(execution)
        guard = execution.loop_guard
        if not isinstance(guard, ToolCallLoopGuard):
            guard = ToolCallLoopGuard()
            execution.loop_guard = guard
        completed_batch = last_completed_native_batch(execution.events)
        if completed_batch is not None and completed_batch[0] != execution.last_guarded_batch_sequence:
            b_seq, b_calls, b_results, b_interrupted = completed_batch
            execution.last_guarded_batch_sequence = b_seq
            guard_action = guard.record_batch(b_calls, b_results, interrupted_count=b_interrupted)
            if guard_action is not None:
                if guard_action.kind == "abort":
                    return self.fail(execution, guard_action.message)
                execution.ephemeral_steering.append(guard_action.message)
        try:
            visible_tools = self._host.visible_tools(execution, dispatch_snapshot, refresh=True)
            schema_chars = tool_schema_characters(visible_tools)
            messages = self._host.project_messages(
                execution,
                model=model,
                tool_schema_characters=schema_chars,
            )
        except ValueError as exc:
            return self.fail(execution, str(exc))
        except (OSError, RuntimeError) as exc:
            # Critical context/admission failure: the run finishes durably
            # failed before any intent is committed or provider is billed.
            return self.fail(execution, f"context assembly failed: {type(exc).__name__}: {exc}")

        limits = dispatch_snapshot.plugin_runtime.provider_model_limits(provider_name, model_name)
        allocation = execution.projection_allocation
        prompt_tokens_est: int | None = None
        if (
            allocation is not None
            and allocation.rate_tokens_per_char is not None
            and allocation.rate_tokens_per_char > 0
            and not any(m.images for m in messages)
        ):
            wire_chars = sum(len(m.content or "") + len(m.reasoning or "") for m in messages) + schema_chars
            prompt_tokens_est = max(1, math.ceil(wire_chars * allocation.rate_tokens_per_char))
        fitted_max_output = fit_output_tokens_to_context_window(
            limits=limits,
            prompt_tokens_estimate=prompt_tokens_est,
        )

        effective_abort = session_abort or default_abort
        request = ProviderTurnRequest(
            messages=messages,
            available_tools=visible_tools,
            raw_model=model,
            provider_name=provider_name,
            model_name=model_name,
            reasoning_effort=reasoning_effort,
            abort_signal=effective_abort,
            metadata={"session_id": execution.session.session_id},
            max_output_tokens=fitted_max_output,
        )

        dispatch_id = uuid4().hex
        start_time_ms = self._host.now_ms()
        # Final admission: context assembly may have taken a long RPC, so
        # re-check cancellation and budgets immediately before the native
        # call that reserves the root step and bills the provider.
        late_abort = self.abort_stop(execution, session_abort)
        if late_abort is not None:
            return late_abort
        late_budget = self.budget_admission(execution)
        if late_budget is not None:
            return late_budget
        # A fresh provider dispatch is a new logical turn. The current
        # native batch keeps this identity (checkpointed), so approvals,
        # tool reports, and resumes all attribute to the same turn.
        cursor.logical_turn = uuid4().hex

        return _ProviderDispatch(
            request=request,
            messages=tuple(messages),
            provider_name=provider_name,
            model_name=model_name,
            dispatch_id=dispatch_id,
            start_time_ms=start_time_ms,
            effective_abort=effective_abort,
        )

    def _call_provider(
        self,
        dispatch_snapshot: TurnExecutionSnapshot,
        execution: _Execution,
        request: ProviderTurnRequest,
        *,
        provider_name: str,
        model_name: str,
        dispatch_id: str,
        intent_seq: int,
        effective_abort: Cancellation,
        first_token_ms: list[int],
    ) -> tuple[ProviderTurnResult, int] | CoreResult:
        t0 = time.monotonic()
        try:
            if dispatch_snapshot.plugin_runtime.provider_supports_streaming(provider_name):
                turn = self.stream_provider_turn(
                    dispatch_snapshot,
                    execution,
                    request,
                    provider_name=provider_name,
                    dispatch_id=dispatch_id,
                    dispatch_sequence=intent_seq,
                    first_token_ms=first_token_ms,
                )
            else:
                turn = dispatch_snapshot.plugin_runtime.propose_turn(request, provider=provider_name)
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        except ProviderExecutionError as exc:
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.INTERRUPTED,
                CheckpointKind.INTERRUPTED,
                EventDraft(
                    EventType.PROVIDER_INTERRUPTED,
                    "core",
                    "core",
                    {
                        "error": str(exc),
                        "unknown_usage": True,
                        "dispatch_sequence": intent_seq,
                        "dispatch_id": dispatch_id,
                        "elapsed_ms": elapsed_ms,
                        "provider": provider_name,
                        "model": model_name,
                    },
                ),
            )
            # Only a real cancellation may report a user decision; a provider
            # failure is a service failure, never a user stop.
            if effective_abort.cancelled:
                return self.stop(
                    execution,
                    str(exc),
                    stop_cause=effective_abort.stop_cause or "user_stop",
                )
            return self.fail(execution, f"provider failed: {exc}")
        except Exception as exc:
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.INTERRUPTED,
                CheckpointKind.INTERRUPTED,
                EventDraft(
                    EventType.PROVIDER_INTERRUPTED,
                    "core",
                    "core",
                    {
                        "error": str(exc),
                        "unknown_usage": True,
                        "dispatch_sequence": intent_seq,
                        "dispatch_id": dispatch_id,
                        "elapsed_ms": elapsed_ms,
                        "provider": provider_name,
                        "model": model_name,
                    },
                ),
            )
            return self.fail(execution, f"provider failed: {type(exc).__name__}: {exc}")

        return (turn, elapsed_ms)

    def _settle_model_turn(
        self,
        execution: _Execution,
        turn: ProviderTurnResult,
        dispatch_snapshot: TurnExecutionSnapshot,
        *,
        intent_seq: int,
        dispatch_id: str,
        elapsed_ms: int,
        first_token_ms: list[int],
        provider_name: str,
        model_name: str,
        effective_abort: Cancellation,
    ) -> CoreResult | Literal["continue"] | None:
        cursor = execution.cursor
        cursor.step += 1

        ids = [call.tool_call_id for call in turn.tool_calls]
        has_duplicate_or_missing_ids = any(not identity for identity in ids) or len(ids) != len(set(ids))
        invalid_done_reason = turn.done_reason not in {"stop", "tool_calls", "completed", "pause_turn"}

        model_turn_payload: dict[str, object] = {
            "result": encode_provider_result(turn),
            "dispatch_sequence": intent_seq,
            "dispatch_id": dispatch_id,
            "elapsed_ms": elapsed_ms,
            "provider": provider_name,
            "model": model_name,
            "tool_catalog_digest": execution.effective_tools_digest,
        }
        if first_token_ms:
            model_turn_payload["ttft_ms"] = first_token_ms[0]
        if effective_abort.cancelled and turn.done_reason == "cancelled":
            # A provider may acknowledge cancellation with a typed result
            # instead of raising. Preserve its measured result/usage, then
            # settle the actual user stop rather than inventing a failure.
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.INTERRUPTED,
                CheckpointKind.INTERRUPTED,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
            )
            return self.stop(
                execution,
                effective_abort.reason or "run cancelled",
                stop_cause=effective_abort.stop_cause or "user_stop",
            )

        if has_duplicate_or_missing_ids:
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.FAILED,
                CheckpointKind.TERMINAL,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                completed_continuation_id=execution.cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.FAILED,
            )
            return self.fail(execution, "provider returned missing/duplicate native call identities")

        if invalid_done_reason:
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.FAILED,
                CheckpointKind.TERMINAL,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                completed_continuation_id=execution.cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.FAILED,
            )
            return self.fail(execution, f"provider did not complete its turn: {turn.done_reason}")

        if turn.tool_calls:
            # A native batch starts at its first member, and the checkpoint
            # references this exact appended turn in the same transaction:
            # a crash can never leave a batch event without its checkpoint ref.
            execution.paused_turn_continuations = 0
            cursor.next_call = 0
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.RUNNING,
                CheckpointKind.READY,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                checkpoint_bindings=(CheckpointBinding("batch_sequence", EventType.MODEL_TURN),),
            )
        elif turn.done_reason == "pause_turn":
            execution.paused_turn_continuations += 1
            if execution.paused_turn_continuations > MAX_PAUSED_TURN_CONTINUATIONS:
                self._host.commit_pipeline.commit(
                    execution,
                    SessionStatus.FAILED,
                    CheckpointKind.TERMINAL,
                    EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                    completed_continuation_id=execution.cursor.continuation_id,
                    completed_continuation_status=ContinuationStatus.FAILED,
                )
                return self.fail(execution, "provider exceeded pause_turn continuation limit")
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.RUNNING,
                CheckpointKind.READY,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
            )
            return "continue"
        else:
            execution.paused_turn_continuations = 0
            pending_awaits = [
                item for item in self._host.unresolved_parent_awaits(execution.session.session_id) if item[1] not in execution.reminded_parent_awaits
            ]
            if pending_awaits and (cursor.max_steps is None or cursor.step < cursor.max_steps):
                execution.reminded_parent_awaits.update(msg_id for _, msg_id, _ in pending_awaits)
                self._host.commit_pipeline.commit(
                    execution,
                    SessionStatus.RUNNING,
                    CheckpointKind.READY,
                    EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                )
                details = "; ".join(f"{child_id} ({preview})" for child_id, _msg_id, preview in pending_awaits)
                execution.ephemeral_steering.append(
                    f"[Stalled child notice: delegated child session(s) awaiting your reply: {details}. "
                    "Reply via task(operation='send', ...) or cancel them before ending your turn.]"
                )
                return "continue"
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.COMPLETED,
                CheckpointKind.TERMINAL,
                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                EventDraft(
                    EventType.RUN_COMPLETED,
                    "core",
                    "core",
                    {
                        "logical_turn": execution.cursor.logical_turn,
                        **self._host.measured_run_elapsed_fields(execution, now_ms=self._host.now_ms()),
                    },
                ),
                *self._host.lifecycle_events(execution, dispatch_snapshot, "session_end", status="completed"),
                completed_continuation_id=execution.cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.COMPLETED,
            )
            return self.result(execution, output=turn.output, stop_cause="completed")

        return None

    def _drive_one_tool_call(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        session_abort: Cancellation | None,
        batch: StoredEvent,
        call: ToolCall,
    ) -> CoreResult | Literal["continue"]:
        cursor = execution.cursor
        if cursor.batch_sequence is not None and execution.effective_tools is None:
            expected_digest = batch.payload.get("tool_catalog_digest")
            try:
                self._host.visible_tools(execution, snapshot, refresh=True)
            except Exception as exc:
                self._host.report(
                    execution,
                    call,
                    ToolFailure(
                        call.tool_name,
                        f"effective tool catalog failed: {exc}",
                        diagnostics=ToolDiagnostics(kind="tool_environment_error", details={"reason": "effective_catalog_failed", "error": str(exc)}),
                    ),
                )
                return "continue"
            if isinstance(expected_digest, str) and expected_digest and expected_digest != execution.effective_tools_digest:
                self._host.interrupt_batch(execution)
                return "continue"
        if cursor.deferred_sequence is None and cursor.intent_sequence is None and cursor.batch_sequence is not None:
            batch_turn = decode_provider_result(wire_object(batch.payload["result"], "model turn"))
            remaining_calls = batch_turn.tool_calls[cursor.next_call :]
            readonly_prefix = self.concurrent_readonly_prefix(execution, snapshot, remaining_calls) if len(remaining_calls) > 1 else ()
            if len(readonly_prefix) > 1:
                bindings = tuple(self._host.catalog_tool(execution, snapshot, c.tool_name) for c in readonly_prefix)
                assert all(binding is not None for binding in bindings)
                stopped = self._host.invoke_readonly_batch(
                    execution,
                    readonly_prefix,
                    tuple(binding for binding in bindings if binding is not None),
                )
                if stopped is not None:
                    return stopped
                return "continue"

        if cursor.deferred_sequence is not None and batch.payload["expected_revision"] != snapshot.revision_id:
            self._host.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "requested tool belongs to a different capability revision",
                    diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "capability_revision_mismatch"}),
                ),
            )
            return "continue"
        scope = execution.session.tool_allowlist
        if scope is not None and call.tool_name not in scope:
            self._host.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is outside this session's profile scope",
                    diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "outside_profile_scope"}),
                ),
            )
            return "continue"
        if cursor.deferred_origin_tools is not None and call.tool_name not in cursor.deferred_origin_tools:
            self._host.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is outside the captured origin scope",
                    diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "outside_origin_scope"}),
                ),
            )
            return "continue"
        effective = self._host.catalog_tool(execution, snapshot, call.tool_name)
        if effective is None:
            self._host.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is not in the active capability revision",
                    diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "not_in_active_revision"}),
                ),
            )
            return "continue"
        definition = effective.definition
        if cursor.deferred_sequence is not None:
            expected_binding_digest = batch.payload.get("definition_digest")
            if isinstance(expected_binding_digest, str) and expected_binding_digest and expected_binding_digest != effective.digest:
                self._host.report(
                    execution,
                    call,
                    ToolFailure(
                        call.tool_name,
                        "deferred tool binding changed before dispatch",
                        diagnostics=ToolDiagnostics(kind="tool_input_mismatch", details={"reason": "deferred_binding_changed"}),
                    ),
                )
                return "continue"
        effective_read_only = self._host.session_read_only(execution.session.session_id) or cursor.deferred_origin_readonly is True
        original_call = call
        rewrites: tuple[RewriteStep, ...] = ()
        # Intent-resume replays the durable effective call; never re-derive it.
        pinned = cursor.intent_sequence is not None
        if pinned:
            intent_payload = ToolIntentPayload.from_event(committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT))
            if intent_payload.effective_call is not None:
                call = decode_tool_call(wire_object(intent_payload.effective_call, "pinned effective tool call"))
                rewrites = intent_payload.rewrites
        denial = self._host.denial(call, definition, read_only=effective_read_only)
        if denial is None:
            gate = self._host.gate_decision(execution, snapshot, call, readonly=effective_read_only, allow_rewrite=not pinned)
            denial = gate.denial
            if denial is None:
                call = gate.call
                if gate.rewrites:
                    rewrites = gate.rewrites
                    # Re-govern the rewritten call (tool identity unchanged).
                    denial = self._host.denial(call, definition, read_only=effective_read_only)
            late_abort = self.abort_stop(execution, session_abort)
            if late_abort is not None:
                return late_abort
        policy_owner: str | None = None
        policy_decision: ToolPolicyDecision | None = None
        if denial is None and cursor.intent_sequence is None:
            ruled = self._host.tool_policy_decision(
                execution, snapshot, call, definition, effective, restrictive=effective_read_only, phase="initial"
            )
            if ruled is not None:
                policy_owner, policy_decision = ruled
                if isinstance(policy_decision, ToolPolicyDeny):
                    denial = f"tool policy {policy_owner} denied the call: {policy_decision.reason}"
        if denial:
            self._host.report(execution, original_call, ToolFailure(original_call.tool_name, denial))
            return "continue"
        policy_ask = policy_decision if isinstance(policy_decision, ToolPolicyAsk) else None
        approval_required = policy_ask is not None or (
            policy_decision is None and cursor.intent_sequence is None and self._host.needs_approval(definition)
        )
        # Session grants satisfy only the core approval decision. A policy Ask is
        # the policy's own ruling: it always parks (and refuses while unattended),
        # never silently executes under a grant written for the core decision.
        approval_policy_satisfied = (
            self._host.has_approval_policy(
                execution.session.session_id,
                call.tool_name,
                call.arguments,
                definition_digest=effective.digest,
                target_id=effective.target_id,
            )
            if approval_required and policy_decision is None
            else False
        )
        approval_action = decide_tool_approval(
            ToolApprovalState(
                approval_required=approval_required,
                policy_satisfied=approval_policy_satisfied,
                interaction=execution.interaction,
            )
        )
        if approval_action is ToolApprovalAction.REFUSE_UNATTENDED:
            # D3: an unattended run refuses the approval park at the
            # park-commit site with a typed failure and continues; the
            # model sees explicit unsupported, never a hang or a fabricated allow.
            self._host.report(
                execution,
                original_call,
                ToolFailure(original_call.tool_name, f"approval is unsupported while unattended; {original_call.tool_name} was not executed"),
            )
            return "continue"
        if approval_action is ToolApprovalAction.REQUEST:
            # User approves the effective call; original+rewrites keep resume identity.
            payload = {
                "request_id": uuid4().hex,
                "batch_sequence": batch.sequence,
                "call": encode_tool_call(call),
                "owner": effective.owner,
                "definition_digest": effective.digest,
                "target_id": effective.target_id,
            }
            if rewrites:
                payload["original_call"] = encode_tool_call(original_call)
                payload["rewrites"] = [step.as_payload() for step in rewrites]
            if policy_ask is not None:
                payload["policy_owner"] = policy_owner
                payload["policy_question"] = policy_ask.question
                if policy_ask.preview is not None:
                    payload["policy_preview"] = policy_ask.preview
            if definition.approval_preview is not None:
                preview = extract_diff_preview(call.arguments, spec=definition.approval_preview)
                if preview is not None:
                    payload["approval_preview"] = preview.as_payload()
            if call.tool_name in snapshot.native_tools:
                # Pin the exact candidate this approval is about, before the user is asked:
                # admission imports nothing, and after approval the already-pinned artifact
                # is activated, so editing the workspace source in between cannot change it.
                target_revision_id, _admission = self._host.prepare_activation_target()
                payload["target_revision_id"] = target_revision_id
                payload["activation_pending"] = True
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.WAITING,
                CheckpointKind.APPROVAL_WAIT,
                EventDraft(EventType.APPROVAL_REQUESTED, "core", "plugin" if cursor.deferred_sequence is not None else "model", payload),
                checkpoint_bindings=(CheckpointBinding("approval_sequence", EventType.APPROVAL_REQUESTED),),
            )
            return self.result(execution, pending_approval=payload)
        stopped = self._host.invoke(execution, call, effective, original_call=original_call, rewrites=rewrites)
        if stopped is not None:
            return stopped
        if execution.accepted_yield_output is not None and cursor.batch_sequence is None and cursor.deferred_sequence is None:
            yielded_output = execution.accepted_yield_output
            execution.accepted_yield_output = None
            execution.paused_turn_continuations = 0
            with self._host.dispatch("session_end") as end_snapshot:
                end_events = self._host.lifecycle_events(execution, end_snapshot, "session_end", status="completed")
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.COMPLETED,
                CheckpointKind.TERMINAL,
                EventDraft(
                    EventType.RUN_COMPLETED,
                    "core",
                    "core",
                    {
                        "output": yielded_output,
                        "accepted_yield": True,
                        "logical_turn": execution.cursor.logical_turn,
                        **self._host.measured_run_elapsed_fields(execution, now_ms=self._host.now_ms()),
                    },
                ),
                *end_events,
                completed_continuation_id=execution.cursor.continuation_id,
                completed_continuation_status=ContinuationStatus.COMPLETED,
            )
            return self.result(execution, output=yielded_output, stop_cause="completed")

        return "continue"

    def drive(self, execution: _Execution) -> CoreResult:
        while True:
            # The process abort stays on self; the live run abort lives in the registry.
            session_abort = self._host.active_abort(execution.session.session_id)
            default_abort = self._host.default_abort
            if (session_abort and session_abort.cancelled) or default_abort.cancelled:
                cause = (session_abort.stop_cause if session_abort and session_abort.cancelled else "shutdown") or "user_stop"
                reason = (session_abort.reason if session_abort and session_abort.cancelled else default_abort.reason) or "cancelled"
                return self.stop(execution, reason, stop_cause=cause)
            snapshot = self._host.snapshot
            cursor = execution.cursor
            if cursor.batch_sequence is None and cursor.deferred_sequence is None:
                claimed = self._claim_deferred(execution)
                if claimed == "continue":
                    continue
                if claimed is not None:
                    return claimed
            if cursor.batch_sequence is None and cursor.deferred_sequence is None:
                stopped, snapshot = self._apply_staged_activation(execution, snapshot=snapshot)
                if stopped is not None:
                    return stopped
                budget_stop = self.budget_admission(execution)
                if budget_stop is not None:
                    return budget_stop

                # Safe boundary: every member of the previous native batch is reported and
                # committed, so messages addressed to this running session may join THIS run
                # before the next provider dispatch. Never across an in-flight tool call, an
                # approval checkpoint, or a token stream.
                self._host.merge_child_messages(execution)

                with self._host.dispatch("provider") as dispatch_snapshot:
                    setup = self._dispatch_setup(execution, dispatch_snapshot, session_abort=session_abort, default_abort=default_abort)
                    if isinstance(setup, CoreResult):
                        return setup
                    request = setup.request
                    messages = setup.messages
                    provider_name = setup.provider_name
                    model_name = setup.model_name
                    dispatch_id = setup.dispatch_id
                    start_time_ms = setup.start_time_ms
                    effective_abort = setup.effective_abort
                    window = request_window(messages, request.available_tools)
                    allocation = execution.projection_allocation
                    allocation_payload: dict[str, object] | None = None
                    if allocation is not None:
                        allocation_payload = dict(allocation.as_payload())
                        allocation_payload["ineffective_tools"] = execution.allocation_ineffective_tools
                    try:
                        intent_events = self._host.commit_pipeline.commit(
                            execution,
                            SessionStatus.RUNNING,
                            CheckpointKind.READY,
                            EventDraft(
                                EventType.PROVIDER_INTENT,
                                "core",
                                "core",
                                {
                                    "attempt": cursor.step,
                                    "provider": provider_name,
                                    "model": model_name,
                                    "dispatch_id": dispatch_id,
                                    "start_time_ms": start_time_ms,
                                    "logical_turn": execution.cursor.logical_turn,
                                    # Measured inventory of this exact request: a client
                                    # panel reads facts here instead of estimating tokens.
                                    "request_window": window.as_payload(),
                                    "tool_catalog_digest": execution.effective_tools_digest,
                                    # The sizing decision behind the tool projections above.
                                    "projection_allocation": allocation_payload,
                                },
                            ),
                            reserve_root=True,
                        )
                    except RootBudgetExhausted as exc:
                        exhaustion = BudgetExhaustion(
                            dimension="root_actions",
                            source="root_action_budget",
                            limit=exc.budget,
                            consumed=exc.reserved,
                            remaining=max(0, exc.budget - exc.reserved),
                            continue_with="extend_root_actions",
                        )
                        message = f"root action budget exhausted: consumed {exc.reserved} of {exc.budget}, remaining 0"
                        return self.stop(execution, message, stop_cause="limit_reached", budget_exhaustion=exhaustion)
                    intent_seq = next(ev.sequence for ev in intent_events if ev.event_type == EventType.PROVIDER_INTENT)

                    first_token_ms: list[int] = []
                    called = self._call_provider(
                        dispatch_snapshot,
                        execution,
                        request,
                        provider_name=provider_name,
                        model_name=model_name,
                        dispatch_id=dispatch_id,
                        intent_seq=intent_seq,
                        effective_abort=effective_abort,
                        first_token_ms=first_token_ms,
                    )
                    if isinstance(called, CoreResult):
                        return called
                    turn, elapsed_ms = called

                    settled = self._settle_model_turn(
                        execution,
                        turn,
                        dispatch_snapshot,
                        intent_seq=intent_seq,
                        dispatch_id=dispatch_id,
                        elapsed_ms=elapsed_ms,
                        first_token_ms=first_token_ms,
                        provider_name=provider_name,
                        model_name=model_name,
                        effective_abort=effective_abort,
                    )
                    if settled == "continue":
                        continue
                    if settled is not None:
                        return settled
                    if default_abort.cancelled or (session_abort and session_abort.cancelled):
                        cause = (session_abort.stop_cause if session_abort and session_abort.cancelled else "shutdown") or "user_stop"
                        reason = (session_abort.reason if session_abort and session_abort.cancelled else default_abort.reason) or "cancelled"
                        return self.stop(execution, reason, stop_cause=cause)

            batch, call = pending_tool_call(execution)
            outcome = self._drive_one_tool_call(execution, snapshot, session_abort, batch, call)
            if outcome == "continue":
                continue
            return outcome


__all__ = (
    "CoreResult",
    "CoreRunStatus",
    "MODEL_CONFIGURATION_GUIDANCE",
    "TurnDriver",
    "TurnExecutionHost",
    "TurnExecutionSnapshot",
)
