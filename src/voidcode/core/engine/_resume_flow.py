"""Resume lifecycle, approval gate settlement, and startup activation recovery."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from typing import Literal
from uuid import uuid4

from ...sdk._client_run_models import ResumeSpec
from ...sdk.codec import decode_tool_call
from ...sdk.hooks import ToolPolicyAsk, ToolPolicyDeny
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolCall, ToolFailure
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import (
    ApprovalRequestPayload,
    ToolIntentPayload,
    _Cursor,
    _Execution,
    committed_event,
    pending_tool_call,
)
from ..log_context import bind_log_context
from ..plugins import EffectiveTool
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    SessionStatus,
    StoreConflict,
)
from ._run_contracts import (
    ResumedApprovalOutcomeKind,
    RunCoordinatorHost,
    _resume_interrupts_batch,
    approval_binding_changed,
    decide_resumed_approval,
)
from .interactive_ask import AskExpired, is_parked_intervening
from .pending import SettlementHooks, finish_resumed_settlement, iter_session_pages, publish_resumed_child
from .turn_execution import CoreResult

logger = logging.getLogger(__name__)


def _apply_resumed_approval(
    host: RunCoordinatorHost,
    execution: _Execution,
    call: ToolCall,
    approval_payload: ApprovalRequestPayload,
    *,
    approval_request_id: str | None,
    decision: str | None,
    reason: str | None,
    grant_session_policy: bool,
) -> CoreResult | None:
    """Record the approval decision and either invoke or fail the parked call."""
    cursor = execution.cursor
    cursor.approval_sequence = None
    policy_rule_id: str | None = None
    resumed_decision: Literal["allow", "deny"] = "allow" if decision == "allow" else "deny"
    if resumed_decision == "allow" and grant_session_policy:
        policy_rule_id = uuid4().hex
        host.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            EventDraft(
                EventType.APPROVAL_POLICY_GRANTED,
                "client",
                "user",
                {
                    "rule_id": policy_rule_id,
                    "tool_name": call.tool_name,
                    "pattern": None,
                    "definition_digest": approval_payload.definition_digest,
                    "target_id": approval_payload.target_id,
                },
            ),
        )
    decided_payload: dict[str, object] = {
        "request_id": approval_request_id,
        "decision": resumed_decision,
    }
    if reason:
        decided_payload["reason"] = reason
    if policy_rule_id is not None:
        decided_payload["policy_rule_id"] = policy_rule_id
    host.commit(
        execution,
        SessionStatus.RUNNING,
        CheckpointKind.READY,
        EventDraft(EventType.APPROVAL_DECIDED, "client", "user", decided_payload),
    )
    effective: EffectiveTool | None = None
    binding_changed = False
    in_visible_scope = False
    static_denial: str | None = None
    gate_denial: str | None = None
    # approved_call: the effective call the user approved. `call`: the original, for
    # identity checks and failure reports. Gates re-ask deny-only on the effective call.
    approved_call = decode_tool_call(approval_payload.encoded_call)
    if resumed_decision == "allow":
        effective = host.catalog_tool(execution, host.snapshot, call.tool_name)
        if effective is None:
            raise ValueError("approved tool is not in the active effective catalog")
        binding_changed = approval_binding_changed(approval_payload, effective)
        if not binding_changed:
            resume_read_only = host.session_read_only(execution.session.session_id) or cursor.deferred_origin_readonly is True
            visible = {tool.name for tool in host.visible_tools(execution, host.snapshot)}
            in_visible_scope = call.tool_name in visible
            if in_visible_scope:
                static_denial = host.denial(approved_call, effective.definition, read_only=resume_read_only)
                if static_denial is None:
                    gate_denial = host.gate_denial(execution, host.snapshot, approved_call, readonly=resume_read_only)
                if static_denial is None and gate_denial is None and approval_payload.policy_owner is not None:
                    ruled = host.tool_policy_decision(
                        execution,
                        host.snapshot,
                        approved_call,
                        effective.definition,
                        effective,
                        restrictive=resume_read_only,
                        phase="resume",
                    )
                    if ruled is not None:
                        policy_owner, policy_decision = ruled
                        if isinstance(policy_decision, ToolPolicyDeny):
                            gate_denial = f"tool policy {policy_owner} denied the call: {policy_decision.reason}"
                        elif isinstance(policy_decision, ToolPolicyAsk):
                            gate_denial = f"tool policy {policy_owner} still requires approval after approval"
    outcome_decision = decide_resumed_approval(
        decision=resumed_decision,
        reason=reason,
        binding_changed=binding_changed,
        in_visible_scope=in_visible_scope,
        static_denial=static_denial,
        gate_denial=gate_denial,
    )
    if outcome_decision.kind is ResumedApprovalOutcomeKind.FAILURE:
        host.report(execution, call, ToolFailure(call.tool_name, outcome_decision.failure_message or "denied"))
        return None
    assert effective is not None
    return host.invoke(execution, approved_call, effective, original_call=call, rewrites=approval_payload.rewrites)


def _settlement_hooks(host: RunCoordinatorHost, session_id: str, drive_pending: Callable[[str], None]) -> SettlementHooks:
    return SettlementHooks(
        store=host.store,
        notify_requested=host.notify_requested,
        publish_child_terminal=host.publish_child_terminal,
        deliver_child_notice=host.deliver_child_notice,
        drain_deferred=lambda: host.drain_deferred_requests(session_id),
        drain_background=lambda: host.background_drain_pending(session_id),
        drive_pending=lambda: drive_pending(session_id),
        notify_child_state_changed=host.notify_child_state_changed,
    )


def execute_resume(
    host: RunCoordinatorHost,
    drive_pending: Callable[[str], None],
    session_id: str,
    spec: ResumeSpec,
) -> CoreResult:
    """Validate and resume a parked checkpoint under its session lock."""
    approval_input = spec.approval_decision
    extension = spec.root_action_extension
    max_steps = spec.max_steps
    interaction = spec.interaction
    approval_request_id = approval_input.request_id if approval_input is not None else None
    decision = approval_input.decision if approval_input is not None else None
    reason = approval_input.reason if approval_input is not None else None
    grant_session_policy = approval_input.grant_session_policy if approval_input is not None else False
    with host.session_lock(session_id):
        host.ensure_open()
        host.default_abort.set_cancelled(False)
        abort = Cancellation()
        run_abort_id = uuid4().hex
        host.register_run(session_id, run_abort_id, abort)
        resumed_notice: tuple[str, str] | None = None
        stopped_result: CoreResult | None = None
        log_scope = ExitStack()
        try:
            log_scope.enter_context(bind_log_context(session_id=session_id, revision_id=host.revision_id))
            session = host.store.session(session_id)
            log_scope.enter_context(bind_log_context(run_id=session.run_id, revision_id=session.active_revision_id))
            host.check_session(session)
            checkpoint = host.store.checkpoint(session_id)
            if checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL:
                raise ValueError("session has no resumable checkpoint")
            if (
                checkpoint.revision_id != host.revision_id
                or checkpoint.run_id != session.run_id
                or checkpoint.last_event_sequence > session.last_event_sequence
            ):
                raise ValueError("checkpoint identity does not match the durable session")
            for ev in host.store.events(session_id, after_sequence=checkpoint.last_event_sequence):
                if not is_parked_intervening(ev):
                    raise ValueError(f"Intervening event {ev.event_type} violates parked checkpoint prefix")
            if "initial_root_budget" not in checkpoint.payload:
                raise ValueError("checkpoint has no captured root budget state")
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
            if not isinstance(cursor.root_id, str) or not cursor.root_id:
                raise ValueError("checkpoint has no captured root action identity")
            if cursor.composition_id is not None and cursor.foreground_resume_payload is None:
                raise ValueError(f"session is waiting for foreground composition {cursor.composition_id!r}")
            driver_action_id = cursor.deferred_action_id or cursor.composition_id
            if driver_action_id is not None:
                action_abort = host.background_abort_event(driver_action_id)
                if action_abort is not None:
                    abort = Cancellation(
                        action_abort,
                        linked_reason="driver action stopped",
                        linked_stop_cause_provider=lambda: host.background_stop_cause(driver_action_id) or "user_stop",
                    )
                    host.register_run(session_id, run_abort_id, abort)
            root_state = host.store.root_budget_state(cursor.root_id)
            if cursor.initial_root_budget is None:
                if root_state is not None:
                    raise StoreConflict("checkpoint captured an uncapped root with a finite budget row")
            elif root_state is None or root_state[0] < cursor.initial_root_budget:
                raise StoreConflict("checkpoint lost its captured finite root authorization")
            if session.parent_session_id is not None:
                host.captured_child_root_id(session_id)
            if max_steps is not None:
                cursor.max_steps = max_steps
            events = list(host.store.events(session_id, limit=session.last_event_sequence)) if session.last_event_sequence else []
            execution = _Execution(session, cursor, events, run_abort_id, interaction=interaction)
            host.project_messages(execution, allow_pending=True)
            if cursor.intent_sequence is not None:
                intent_ev = committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT)
                batch, call = pending_tool_call(execution)
                if not ToolIntentPayload.from_event(intent_ev).matches_call(batch.sequence, call):
                    raise ValueError("pending intent does not match its native batch member")
            approval_payload: ApprovalRequestPayload | None = None
            if cursor.approval_sequence is not None:
                approval = committed_event(execution, cursor.approval_sequence, EventType.APPROVAL_REQUESTED)
                approval_payload = ApprovalRequestPayload.from_event(approval)
                if decision not in {"allow", "deny"} or approval_request_id != approval_payload.request_id:
                    raise ValueError("approval resume requires the exact pending request identity and decision")
                batch, call = pending_tool_call(execution)
                if not approval_payload.matches_call(batch.sequence, call):
                    raise ValueError("pending approval does not match its native batch member")
            elif approval_request_id is not None or decision is not None:
                raise ValueError("session is not waiting for approval")
            if cursor.ask_sequence is not None or cursor.ask_request_id is not None:
                # An ask park resumes only through answer_ask/cancel_ask: a plain
                # resume would re-invoke the parked tool. Refuse while live; when
                # the caller-declared deadline passed, settle the expiry here and
                # fall through so RUN_RESUMED plus _drive continue the run.
                if approval_request_id is not None or decision is not None:
                    raise ValueError("session is not waiting for approval")
                binding = host.ask_binding(execution, cursor)
                if not host.ask_binding_expired(binding):
                    raise ValueError(f"session is waiting for ask {cursor.ask_request_id!r}; answer via ask.answer or ask.cancel")
                host.adopt_ask_terminal(execution, binding, AskExpired())
            resume_payload: dict[str, object] = {"max_steps": max_steps, "trigger": "resume"}
            root_budget_grant: tuple[str, int, str] | None = None
            if extension is not None:
                if not cursor.root_id:
                    raise ValueError("checkpoint has no root action identity to extend")
                resume_payload.update(
                    {
                        "root_id": cursor.root_id,
                        "extend_root_actions": extension.actions,
                        "root_action_grant_id": extension.grant_id,
                    }
                )
                root_budget_grant = (cursor.root_id, extension.actions, extension.grant_id)
            host.commit(
                execution,
                SessionStatus.RUNNING,
                CheckpointKind.READY,
                EventDraft(EventType.RUN_RESUMED, "core", "user", resume_payload),
                root_budget_grant=root_budget_grant,
            )
            if approval_payload is not None:
                stopped_result = _apply_resumed_approval(
                    host,
                    execution,
                    call,
                    approval_payload,
                    approval_request_id=approval_request_id,
                    decision=decision,
                    reason=reason,
                    grant_session_policy=grant_session_policy,
                )
            elif _resume_interrupts_batch(cursor, False):
                host.interrupt_batch(execution)
            elif cursor.intent_sequence is not None:
                intent_ev = committed_event(execution, cursor.intent_sequence, EventType.TOOL_INTENT)
                batch, call = pending_tool_call(execution)
                decoded_intent = ToolIntentPayload.from_event(intent_ev)
                if not decoded_intent.matches_call(batch.sequence, call):
                    raise ValueError("pending intent does not match its native batch member")
                if _resume_interrupts_batch(cursor, decoded_intent.replay_policy == "never"):
                    host.interrupt_batch(execution)
                # A safe read reuses the durable invocation identity below.
            result = stopped_result if stopped_result is not None else host.drive(execution)
            resumed_notice = publish_resumed_child(_settlement_hooks(host, session_id, drive_pending), session, result)
        finally:
            try:
                host.unregister_run(session_id)
            finally:
                log_scope.close()
    finish_resumed_settlement(_settlement_hooks(host, session_id, drive_pending), session=session, notice=resumed_notice)
    return result


def drive_pending_activations(host: RunCoordinatorHost, on_consume_intent: Callable[[str], None]) -> None:
    """Finish resume intents, child drivers, and child messages left across restart.

    Pending model continuations (for example a goal pursuit) are deliberately not
    claimed here: they stay durable until a user run or explicit drain.
    """
    try:
        for session in iter_session_pages(host.store, str(host.workspace)):
            if session.archived_at is not None:
                continue
            if host.closed:
                return
            host.background_reconcile_lost(session.session_id)
            if host.admits_fresh_work(session):
                host.drain_deferred_requests(session.session_id)
            checkpoint = host.store.checkpoint(session.session_id)
            if checkpoint is None or not isinstance(checkpoint.payload, Mapping):
                continue
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
            if not cursor.resume_intent:
                continue
            try:
                on_consume_intent(session.session_id)
            except Exception:
                # The intent stays durable, so the next process retries it; never crash the core.
                logger.warning("startup resume intent failed for session %s", session.session_id, exc_info=True)
                continue
    except Exception:
        logger.warning("startup pending activation scan failed", exc_info=True)
        return
    if not host.auto_drain or host.closed:
        return
    # An accepted spawn may have lost its driver future at close. Continue the exact
    # captured spawn; unstartable reservations become visible terminal facts.
    try:
        notices = host.recover_unstarted_child_drivers()
    except Exception:
        logger.warning("startup unstarted child recovery failed", exc_info=True)
        notices = []
    # A crash can land between a child's terminal run commit and the parent fact that
    # publishes it. Rebuild the outcome from durable events; never rerun child work.
    try:
        notices.extend(host.recover_child_publications())
    except Exception:
        logger.warning("startup child publication recovery failed", exc_info=True)
    for parent_id, notice_id in notices:
        if host.closed:
            return
        host.deliver_child_notice(parent_id, notice_id)
    # Queued follow-ups and notices are durable messages: deliver each exact identity once.
    for session in iter_session_pages(host.store, str(host.workspace)):
        if session.archived_at is not None:
            continue
        if host.closed:
            return
        if not host.admits_fresh_work(session):
            continue
        for _ in range(8):
            message = host.first_child_message(session.session_id)
            if message is None:
                break
            try:
                host.drain_continuations(
                    session.session_id,
                    limit=1,
                    continuation_id=message.continuation_id,
                    _automatic=True,
                )
            except Exception:
                logger.warning("startup child message drain failed for session %s", session.session_id, exc_info=True)
                break


def consume_resume_intent(host: RunCoordinatorHost, session_id: str) -> None:
    """Claim and drive one owed continuation, exactly once, on its own captured generation."""
    with host.session_lock(session_id):
        host.ensure_open()
        if host.has_abort(session_id):
            return
        checkpoint = host.store.checkpoint(session_id)
        if checkpoint is None or not isinstance(checkpoint.payload, Mapping):
            return
        cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        intent = cursor.resume_intent
        if not intent:
            return
        session = host.store.session(session_id)
        if checkpoint.revision_id != host.revision_id or session.active_revision_id != host.revision_id:
            return
        host.default_abort.set_cancelled(False)
        cursor.resume_intent = ""
        events = list(host.store.events(session_id, limit=session.last_event_sequence)) if session.last_event_sequence else []
        execution = _Execution(session, cursor, events, session.run_id or intent)
        try:
            host.commit(
                execution,
                SessionStatus.RUNNING,
                CheckpointKind.READY,
            )
        except StoreConflict:
            return
        abort = Cancellation()
        host.register_run(session_id, execution.run_id, abort)
        try:
            with bind_log_context(
                session_id=session_id,
                run_id=execution.session.run_id,
                revision_id=execution.session.active_revision_id,
            ):
                host.drive(execution)
        finally:
            host.unregister_run(session_id)
