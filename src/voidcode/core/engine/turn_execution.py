"""Governed turn execution loop coordinating outcomes, provider dispatches, and tool steps.

One TurnDriver facade delegating outcome decisions (``_turn_outcomes``) and
provider dispatch/streaming (``_turn_provider``) over ``TurnExecutionHost``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Literal
from uuid import uuid4

from ...sdk.codec import decode_provider_result, decode_tool_call, encode_tool_call
from ...sdk.hooks import StopCause, ToolPolicyAsk, ToolPolicyDecision, ToolPolicyDeny
from ...sdk.provider import ProviderTurnRequest, ProviderTurnResult
from ...sdk.services import BudgetExhaustion
from ...sdk.tools import ToolCall, ToolDiagnostics, ToolEffect, ToolFailure, extract_diff_preview
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import (
    RewriteStep,
    ToolIntentPayload,
    _Cursor,
    _Execution,
    committed_event,
    find_pending_deferred_request,
    pending_tool_call,
    wire_object,
)
from ..retry import RetryNotice
from ..storage.store import (
    CheckpointBinding,
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    RootBudgetExhausted,
    SessionStatus,
    StoredEvent,
)
from ._loop_guard import ToolCallLoopGuard
from ._turn_contracts import MODEL_CONFIGURATION_GUIDANCE, CoreResult, CoreRunStatus, TurnExecutionHost, TurnExecutionSnapshot
from ._turn_outcomes import (
    TerminalStopDecision,
    ToolApprovalAction,
    ToolApprovalState,
    build_turn_result,
    check_abort_stop,
    check_budget_admission,
    decide_terminal_stop,
    decide_tool_approval,
    fail_turn_execution,
    stop_turn_execution,
)
from ._turn_provider import (
    MAX_PAUSED_TURN_CONTINUATIONS as MAX_PAUSED_TURN_CONTINUATIONS,
)
from ._turn_provider import (
    _ProviderDispatch,
    execute_provider_call,
    setup_provider_dispatch,
    stream_provider_turn,
)
from ._turn_provider import (
    _resolve_overlay_overrides as _resolve_overlay_overrides,
)
from .governance import request_window
from .reload import pending_reload


class TurnDriver:
    """Governed turn execution loop and provider turn streaming manager."""

    def __init__(self, host: TurnExecutionHost) -> None:
        self._host = host

    def stop(
        self,
        execution: _Execution,
        message: str,
        *events: EventDraft,
        stop_cause: StopCause = "user_stop",
        budget_exhaustion: BudgetExhaustion | None = None,
    ) -> CoreResult:
        """Stop a run without replaying an abandoned native batch."""
        return stop_turn_execution(
            self._host,
            execution,
            message,
            *events,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
            result_fn=self.result,
        )

    def fail(self, execution: _Execution, message: str, *events: EventDraft) -> CoreResult:
        return fail_turn_execution(self._host, execution, message, *events, result_fn=self.result)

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
        return build_turn_result(
            self._host,
            execution,
            output=output,
            error=error,
            pending_approval=pending_approval,
            pending_composition=pending_composition,
            pending_ask=pending_ask,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
        )

    def budget_admission(self, execution: _Execution) -> CoreResult | None:
        return check_budget_admission(self._host, execution, fail_fn=self.fail, stop_fn=self.stop)

    def abort_stop(self, execution: _Execution, session_abort: Cancellation | None) -> CoreResult | None:
        """Stop the run when the core or its session was cancelled."""
        return check_abort_stop(self._host, execution, session_abort, stop_fn=self.stop)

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
        effective = self._host.governance.catalog(execution, snapshot).bindings.get(call.tool_name)
        if effective is None:
            return False
        definition = effective.definition
        if not frozenset(definition.effects).issubset({ToolEffect.READ}):
            return False
        if effective.tool is None:
            return False
        if self._host.governance.denial(call, effective, read_only=effective_read_only) is not None:
            return False
        if snapshot.plugin_runtime.pre_tool_hooks_for(call.tool_name, frozenset(definition.effects)):
            return False
        if snapshot.plugin_runtime.tool_policy_owner_for(call.tool_name, frozenset(definition.effects)) is not None:
            return False
        if self._host.governance.needs_approval(definition) and not self._host.governance.has_approval_policy(
            execution.session.session_id,
            call.tool_name,
            call.arguments,
            definition_digest=effective.digest,
            target_id=effective.target_id,
            path_argument_keys=definition.path_argument_keys,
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
        on_retry: Callable[[RetryNotice], None] | None = None,
    ) -> ProviderTurnResult:
        """Aggregate one provider stream into propose_turn's turn shape, with progress."""
        return stream_provider_turn(
            self._host,
            snapshot,
            execution,
            request,
            provider_name=provider_name,
            dispatch_id=dispatch_id,
            dispatch_sequence=dispatch_sequence,
            first_token_ms=first_token_ms,
            on_retry=on_retry,
        )

    def _claim_deferred(self, execution: _Execution) -> CoreResult | Literal["continue"] | None:
        cursor = execution.cursor
        request = self.next_deferred(execution)
        if request is not None:
            cursor.deferred_sequence = request.sequence
            raw_depth = request.payload.get("depth", 0)
            cursor.deferred_depth = raw_depth if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) else 0
            if cursor.deferred_authority_missing:
                call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
                self._host.tool_execution.report(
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
        request = pending_reload(execution)
        if request is not None:
            manager = self._host.reload_manager
            if manager is None:
                raise ValueError("capability activation is unavailable")
            manager.apply(execution.session, request)
            current = self._host.store.session(execution.session.session_id)
            self._host.commit_pipeline.reconcile_execution_events(execution, upto=current.last_event_sequence, session=current)
            snapshot = self._host.snapshot
        cursor = execution.cursor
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
        guard: ToolCallLoopGuard,
        session_abort: Cancellation | None,
        default_abort: Cancellation,
    ) -> _ProviderDispatch | CoreResult:
        return setup_provider_dispatch(
            self._host,
            execution,
            dispatch_snapshot,
            guard,
            session_abort,
            default_abort,
            fail_fn=self.fail,
            abort_stop_fn=self.abort_stop,
            budget_admission_fn=self.budget_admission,
        )

    def _call_provider(
        self,
        dispatch_snapshot: TurnExecutionSnapshot,
        execution: _Execution,
        dispatch: _ProviderDispatch,
        intent_seq: int,
    ) -> CoreResult | Literal["continue"] | None:
        return execute_provider_call(
            self._host,
            dispatch_snapshot,
            execution,
            dispatch,
            intent_seq,
            stream_fn=self.stream_provider_turn,
            stop_fn=self.stop,
            fail_fn=self.fail,
            result_fn=self.result,
        )

    def _drive_one_tool_call(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        session_abort: Cancellation | None,
        batch: StoredEvent,
        call: ToolCall,
    ) -> CoreResult | Literal["continue"]:
        cursor = execution.cursor
        if cursor.batch_sequence is not None and execution.catalog is None:
            expected_digest = batch.payload.get("tool_catalog_digest")
            try:
                catalog = self._host.governance.catalog(execution, snapshot)
            except Exception as exc:
                self._host.tool_execution.report(
                    execution,
                    call,
                    ToolFailure(
                        call.tool_name,
                        f"effective tool catalog failed: {exc}",
                        diagnostics=ToolDiagnostics(kind="tool_environment_error", details={"reason": "effective_catalog_failed", "error": str(exc)}),
                    ),
                )
                return "continue"
            if isinstance(expected_digest, str) and expected_digest and expected_digest != catalog.digest:
                self._host.tool_execution.interrupt_batch(execution)
                return "continue"
        if cursor.deferred_sequence is None and cursor.intent_sequence is None and cursor.batch_sequence is not None:
            batch_turn = decode_provider_result(wire_object(batch.payload["result"], "model turn"))
            remaining_calls = batch_turn.tool_calls[cursor.next_call :]
            readonly_prefix = self.concurrent_readonly_prefix(execution, snapshot, remaining_calls) if len(remaining_calls) > 1 else ()
            if len(readonly_prefix) > 1:
                catalog = self._host.governance.catalog(execution, snapshot)
                stopped = self._host.tool_execution.invoke_readonly_batch(
                    execution, readonly_prefix, tuple(catalog.bindings[c.tool_name] for c in readonly_prefix)
                )
                if stopped is not None:
                    return stopped
                return "continue"

        if cursor.deferred_sequence is not None and batch.payload["expected_revision"] != snapshot.revision_id:
            self._host.tool_execution.report(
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
            self._host.tool_execution.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is outside this session's profile scope",
                    diagnostics=ToolDiagnostics(kind="tool_unavailable", details={"reason": "outside_profile_scope"}),
                ),
            )
            return "continue"
        if cursor.deferred_origin_tools is not None and call.tool_name not in cursor.deferred_origin_tools:
            self._host.tool_execution.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is outside the captured origin scope",
                    diagnostics=ToolDiagnostics(kind="tool_unavailable", details={"reason": "outside_origin_scope"}),
                ),
            )
            return "continue"
        effective = self._host.governance.catalog(execution, snapshot).bindings.get(call.tool_name)
        if effective is None:
            self._host.tool_execution.report(
                execution,
                call,
                ToolFailure(
                    call.tool_name,
                    "tool is not in the active capability revision",
                    diagnostics=ToolDiagnostics(kind="tool_unavailable", details={"reason": "not_in_active_revision"}),
                ),
            )
            return "continue"
        definition = effective.definition
        if cursor.deferred_sequence is not None:
            expected_binding_digest = batch.payload.get("definition_digest")
            if isinstance(expected_binding_digest, str) and expected_binding_digest and expected_binding_digest != effective.digest:
                self._host.tool_execution.report(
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
        allow_local_uris = self._host.governance.allows_local_uri_in_overlay(
            execution.session.session_id,
            cursor.deferred_origin_readonly,
        )
        denial = self._host.governance.denial(call, effective, read_only=effective_read_only, allow_local_uris=allow_local_uris)
        if denial is None:
            gate = self._host.governance.gate_decision(execution, snapshot, call, readonly=effective_read_only, allow_rewrite=not pinned)
            denial = gate.denial
            if denial is None:
                call = gate.call
                if gate.rewrites:
                    rewrites = gate.rewrites
                    # Re-govern the rewritten call (tool identity unchanged).
                    denial = self._host.governance.denial(call, effective, read_only=effective_read_only, allow_local_uris=allow_local_uris)
            late_abort = self.abort_stop(execution, session_abort)
            if late_abort is not None:
                return late_abort
        policy_owner: str | None = None
        policy_decision: ToolPolicyDecision | None = None
        if denial is None and cursor.intent_sequence is None:
            ruled = self._host.governance.tool_policy_decision(execution, snapshot, call, effective, restrictive=effective_read_only, phase="initial")
            if ruled is not None:
                policy_owner, policy_decision = ruled
                if isinstance(policy_decision, ToolPolicyDeny):
                    denial = f"tool policy {policy_owner} denied the call: {policy_decision.reason}"
        if denial:
            self._host.tool_execution.report(execution, original_call, ToolFailure(original_call.tool_name, denial))
            return "continue"
        policy_ask = policy_decision if isinstance(policy_decision, ToolPolicyAsk) else None
        approval_required = policy_ask is not None or (
            policy_decision is None and cursor.intent_sequence is None and self._host.governance.needs_approval(definition, call.arguments)
        )
        # Session grants satisfy only the core approval decision. A policy Ask is
        # the policy's own ruling: it always parks (and refuses while unattended),
        # never silently executes under a grant written for the core decision.
        approval_policy_satisfied = (
            self._host.governance.has_approval_policy(
                execution.session.session_id,
                call.tool_name,
                call.arguments,
                definition_digest=effective.digest,
                target_id=effective.target_id,
                path_argument_keys=definition.path_argument_keys,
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
            self._host.tool_execution.report(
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
            if effective.tool is None:
                manager = self._host.reload_manager
                if manager is None:
                    raise ValueError("capability activation is unavailable")
                payload["target_revision_id"] = manager.pin()
            self._host.commit_pipeline.commit(
                execution,
                SessionStatus.WAITING,
                CheckpointKind.APPROVAL_WAIT,
                EventDraft(EventType.APPROVAL_REQUESTED, "core", "plugin" if cursor.deferred_sequence is not None else "model", payload),
                checkpoint_bindings=(CheckpointBinding("approval_sequence", EventType.APPROVAL_REQUESTED),),
            )
            return self.result(execution, pending_approval=payload)
        stopped = self._host.tool_execution.invoke(execution, call, effective, original_call=original_call, rewrites=rewrites)
        if stopped is not None:
            return stopped
        if execution.accepted_yield_output is not None and cursor.batch_sequence is None and cursor.deferred_sequence is None:
            yielded_output = execution.accepted_yield_output
            execution.accepted_yield_output = None
            execution.paused_turn_continuations = 0
            with self._host.dispatch("session_end") as end_snapshot:
                end_events = self._host.governance.lifecycle_events(execution, end_snapshot, "session_end", status="completed")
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
        guard = ToolCallLoopGuard()
        while True:
            # The process abort stays on self; the live run abort lives in the registry.
            session_abort = self._host.active_abort(execution.session.session_id)
            default_abort = self._host.default_abort
            if stopped := self.abort_stop(execution, session_abort):
                return stopped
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
                self._host.delegation.merge_child_messages(execution)

                with self._host.dispatch("provider") as dispatch_snapshot:
                    setup = self._dispatch_setup(execution, dispatch_snapshot, guard, session_abort=session_abort, default_abort=default_abort)
                    if isinstance(setup, CoreResult):
                        return setup
                    window = request_window(setup.request.messages, setup.request.available_tools)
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
                                    **setup.identity,
                                    "start_time_ms": setup.start_time_ms,
                                    "logical_turn": execution.cursor.logical_turn,
                                    # Measured inventory of this exact request: a client
                                    # panel reads facts here instead of estimating tokens.
                                    "request_window": window.as_payload(),
                                    "tool_catalog_digest": setup.catalog_digest,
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

                    settled = self._call_provider(dispatch_snapshot, execution, setup, intent_seq)
                    if settled == "continue":
                        continue
                    if settled is not None:
                        return settled
                    if stopped := self.abort_stop(execution, session_abort):
                        return stopped

            batch, call = pending_tool_call(execution)
            outcome = self._drive_one_tool_call(execution, snapshot, session_abort, batch, call)
            if outcome == "continue":
                continue
            return outcome


__all__ = (
    "CoreResult",
    "CoreRunStatus",
    "MODEL_CONFIGURATION_GUIDANCE",
    "TerminalStopDecision",
    "ToolApprovalAction",
    "ToolApprovalState",
    "TurnDriver",
    "TurnExecutionHost",
    "TurnExecutionSnapshot",
    "decide_terminal_stop",
    "decide_tool_approval",
)
