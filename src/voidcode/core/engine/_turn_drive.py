"""Governed drive loop: provider dispatch, native batches, approvals, and stops."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from uuid import uuid4

from ...sdk.codec import decode_provider_result, decode_tool_call, encode_provider_result, encode_tool_call
from ...sdk.provider import ProviderExecutionError, ProviderReasoningEffort, ProviderTurnRequest
from ...sdk.services import BudgetExhaustion
from ...sdk.tools import ToolDiagnostics, ToolFailure, extract_diff_preview
from ..coverage import fit_output_tokens_to_context_window
from ..events import EventType
from ..execution import RewriteStep, ToolIntentPayload, _Cursor, _Execution, committed_event, pending_tool_call, wire_object
from ..storage.store import CheckpointKind, ContinuationStatus, EventDraft, RootBudgetExhausted, SessionOverlayRecord, SessionStatus
from ._loop_guard import ToolCallLoopGuard, last_completed_native_batch
from ._provider_turn import TurnStreamMixin
from ._turn_contracts import MODEL_CONFIGURATION_GUIDANCE, CoreResult
from ._turn_policy import ToolApprovalAction, ToolApprovalState, TurnPolicyMixin, decide_tool_approval
from .governance import request_window, tool_schema_characters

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


class TurnDriveMixin(TurnStreamMixin, TurnPolicyMixin):
    """The governed drive loop over provider turns and native tool batches."""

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
                        continue
                    try:
                        self._host.commit(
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
            if cursor.batch_sequence is None and cursor.deferred_sequence is None:
                # A staged activation applies only here: the whole previous native batch has been
                # reported and committed, so no result can mix generations, and the request is
                # consumed durably in the same transaction as the switch.
                pending_request = self._host.pending_activation_request(execution)
                if pending_request is not None:
                    outcome = self._host.activate(
                        session_id=execution.session.session_id,
                        source="model",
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
                        self._host.commit(execution, SessionStatus.WAITING, CheckpointKind.READY)
                        return self.result(execution)
                    self._host.commit(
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
                    return self.result(execution)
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
                    return self.stop(execution, message, stop_cause="limit_reached", budget_exhaustion=exhaustion)

                budget_stop = self.budget_admission(execution)
                if budget_stop is not None:
                    return budget_stop

                # Safe boundary: every member of the previous native batch is reported and
                # committed, so messages addressed to this running session may join THIS run
                # before the next provider dispatch. Never across an in-flight tool call, an
                # approval checkpoint, or a token stream.
                self._host.merge_child_messages(execution)

                with self._host.dispatch("provider") as dispatch_snapshot:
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
                    window = request_window(messages, request.available_tools)
                    allocation = execution.projection_allocation
                    allocation_payload: dict[str, object] | None = None
                    if allocation is not None:
                        allocation_payload = dict(allocation.as_payload())
                        allocation_payload["ineffective_tools"] = execution.allocation_ineffective_tools
                    try:
                        intent_events = self._host.commit(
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

                    t0 = time.monotonic()
                    first_token_ms: list[int] = []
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
                        self._host.commit(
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
                        self._host.commit(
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
                        self._host.commit(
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
                        self._host.commit(
                            execution,
                            SessionStatus.FAILED,
                            CheckpointKind.TERMINAL,
                            EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                            completed_continuation_id=execution.cursor.continuation_id,
                            completed_continuation_status=ContinuationStatus.FAILED,
                        )
                        return self.fail(execution, "provider returned missing/duplicate native call identities")

                    if invalid_done_reason:
                        self._host.commit(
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
                        self._host.commit(
                            execution,
                            SessionStatus.RUNNING,
                            CheckpointKind.READY,
                            EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                            checkpoint_bindings=(("batch_sequence", EventType.MODEL_TURN),),
                        )
                    elif turn.done_reason == "pause_turn":
                        execution.paused_turn_continuations += 1
                        if execution.paused_turn_continuations > MAX_PAUSED_TURN_CONTINUATIONS:
                            self._host.commit(
                                execution,
                                SessionStatus.FAILED,
                                CheckpointKind.TERMINAL,
                                EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                                completed_continuation_id=execution.cursor.continuation_id,
                                completed_continuation_status=ContinuationStatus.FAILED,
                            )
                            return self.fail(execution, "provider exceeded pause_turn continuation limit")
                        self._host.commit(
                            execution,
                            SessionStatus.RUNNING,
                            CheckpointKind.READY,
                            EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload),
                        )
                        continue
                    else:
                        execution.paused_turn_continuations = 0
                        pending_awaits = [
                            item
                            for item in self._host.unresolved_parent_awaits(execution.session.session_id)
                            if item[1] not in execution.reminded_parent_awaits
                        ]
                        if pending_awaits and (cursor.max_steps is None or cursor.step < cursor.max_steps):
                            execution.reminded_parent_awaits.update(msg_id for _, msg_id, _ in pending_awaits)
                            self._host.commit(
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
                            continue
                        self._host.commit(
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
                    if default_abort.cancelled or (session_abort and session_abort.cancelled):
                        cause = (session_abort.stop_cause if session_abort and session_abort.cancelled else "shutdown") or "user_stop"
                        reason = (session_abort.reason if session_abort and session_abort.cancelled else default_abort.reason) or "cancelled"
                        return self.stop(execution, reason, stop_cause=cause)

            batch, call = pending_tool_call(execution)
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
                            diagnostics=ToolDiagnostics(
                                kind="tool_environment_error", details={"reason": "effective_catalog_failed", "error": str(exc)}
                            ),
                        ),
                    )
                    continue
                if isinstance(expected_digest, str) and expected_digest and expected_digest != execution.effective_tools_digest:
                    self._host.interrupt_batch(execution)
                    continue
            if cursor.deferred_sequence is None and cursor.intent_sequence is None and cursor.batch_sequence is not None:
                batch_turn = decode_provider_result(wire_object(batch.payload["result"], "model turn"))
                remaining_calls = batch_turn.tool_calls[cursor.next_call :]
                readonly_prefix = self._concurrent_readonly_prefix(execution, snapshot, remaining_calls) if len(remaining_calls) > 1 else ()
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
                    continue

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
                continue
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
                continue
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
                continue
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
                continue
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
                    continue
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
            if denial:
                self._host.report(execution, original_call, ToolFailure(original_call.tool_name, denial))
                continue
            approval_required = cursor.intent_sequence is None and self._host.needs_approval(definition)
            approval_policy_satisfied = (
                self._host.has_approval_policy(
                    execution.session.session_id,
                    call.tool_name,
                    call.arguments,
                    definition_digest=effective.digest,
                    target_id=effective.target_id,
                )
                if approval_required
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
                continue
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
                self._host.commit(
                    execution,
                    SessionStatus.WAITING,
                    CheckpointKind.APPROVAL_WAIT,
                    EventDraft(EventType.APPROVAL_REQUESTED, "core", "plugin" if cursor.deferred_sequence is not None else "model", payload),
                    checkpoint_bindings=(("approval_sequence", EventType.APPROVAL_REQUESTED),),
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
                self._host.commit(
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
