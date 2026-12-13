"""Coordination of session run and resume lifecycles, pending work, and activations."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from typing import Literal
from uuid import uuid4

from ...sdk._client_run_models import (
    CLIENT_PROMPT_MAX_BYTES,
    ResumeSpec,
)
from ...sdk.json_values import json_wire_object
from ...sdk.provider import ImageAttachment
from ..cancellation import Cancellation
from ..events import EventType
from ..execution import _Cursor, _Execution
from ..log_context import bind_log_context
from ..storage.store import (
    CheckpointKind,
    EventDraft,
    SessionRecord,
    SessionStatus,
    StoreConflict,
)
from ._resume_flow import (
    consume_resume_intent as _consume_resume_intent,
)
from ._resume_flow import (
    drive_pending_activations as _drive_pending_activations,
)
from ._resume_flow import (
    execute_resume,
)
from ._run_contracts import (  # noqa: F401
    ResumedApprovalDecision,
    ResumedApprovalOutcomeKind,
    RunCoordinatorHost,
    _reserved_cancelled,
    _resume_interrupts_batch,
    approval_binding_changed,
    decide_resumed_approval,
)
from .governance import (
    validate_interaction,
    validate_root_action_budget,
    validate_steps,
)
from .turn_execution import CoreResult


class RunCoordinator:
    """Manages top-level run, resume, follow-up draining, and startup activation cycles."""

    def __init__(self, host: RunCoordinatorHost) -> None:
        self._host = host

    def run(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        max_steps: int | None = None,
        root_action_budget: int | None = None,
        images: tuple[ImageAttachment, ...] = (),
        interaction: Literal["interactive", "unattended"] | None = None,
    ) -> CoreResult:
        return self.run_internal(
            prompt,
            session_id=session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            prompt_max_bytes=CLIENT_PROMPT_MAX_BYTES,
            images=images,
            interaction=interaction,
        )

    def _resolve_root_authorization(
        self,
        session: SessionRecord,
        effective_session_id: str,
        *,
        root_action_budget: int | None,
        child_root_id: str | None,
    ) -> tuple[str, int | None, str | None]:
        """Verify and resolve `(root_id, initial_root_budget, birth_model)` for a fresh run."""
        root_id = child_root_id if child_root_id is not None else uuid4().hex
        if session.parent_session_id is not None:
            if child_root_id is None:
                raise ValueError("child sessions cannot start a new root action; use a parent-authorized child send")
            if self._host.captured_child_root_id(effective_session_id) != child_root_id:
                raise ValueError("child run root action identity does not match its captured birth authorization")
        elif child_root_id is not None:
            raise ValueError("an inherited root action identity is only valid for a child session")

        if child_root_id is None:
            self._host.store.ensure_root_budget(root_id, root_action_budget)
            return root_id, root_action_budget, None

        birth = self._host.raw_birth_record(effective_session_id)
        if birth is None or birth.get("root_id") != root_id:
            raise StoreConflict(f"child {effective_session_id!r} is missing its captured root authorization")
        if "root_action_budget" not in birth:
            raise StoreConflict(f"child {effective_session_id!r} has no captured root budget state")
        birth_budget = birth.get("root_action_budget")
        if birth_budget is not None and (type(birth_budget) is not int or birth_budget < 0):
            raise StoreConflict(f"child {effective_session_id!r} has an invalid captured root budget")
        root_state = self._host.store.root_budget_state(root_id)
        if birth_budget is None:
            if root_state is not None:
                raise StoreConflict("captured uncapped root authorization conflicts with a finite budget row")
        elif root_state is None or root_state[0] < birth_budget:
            raise StoreConflict("captured finite root authorization has no matching durable budget row")
        raw_birth_model = birth.get("model")
        birth_model = raw_birth_model if isinstance(raw_birth_model, str) and raw_birth_model else None
        return root_id, birth_budget, birth_model

    def run_internal(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        max_steps: int | None = None,
        root_action_budget: int | None = None,
        prompt_max_bytes: int,
        images: tuple[ImageAttachment, ...] = (),
        _root_id: str | None = None,
        _refuse_reserved_cancelled: bool = False,
        interaction: Literal["interactive", "unattended"] | None = None,
    ) -> CoreResult:
        # A core-driven child run carries a delegated payload (e.g. a review diff).
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > prompt_max_bytes:
            raise ValueError(f"prompt must be nonempty UTF-8 text within {prompt_max_bytes // 1024} KiB")
        validate_steps(max_steps)
        validate_interaction(interaction)
        validate_root_action_budget(root_action_budget)
        if _root_id is not None and (not isinstance(_root_id, str) or not _root_id or "\0" in _root_id):
            raise ValueError("inherited root action id must be nonempty text without NUL")
        if _root_id is not None and root_action_budget is not None:
            raise ValueError("a child cannot assign a new root action budget")
        if session_id is not None and (not isinstance(session_id, str) or not session_id or len(session_id) > 128 or "\0" in session_id):
            raise ValueError("session_id must be nonempty text within 128 characters without NUL")
        if session_id is not None:
            try:
                active_sess = self._host.store.session(session_id)
                if active_sess.status in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    if root_action_budget is not None:
                        raise ValueError("a queued follow-up cannot assign a new root action budget; resume with an explicit extension")
                    return self._host.queue_followup(active_sess, prompt, max_steps, images=images)
            except KeyError:
                pass
        effective_session_id = uuid4().hex if session_id is None else session_id
        with self._host.session_lock(effective_session_id):
            self._host.ensure_open()
            self._host.default_abort.set_cancelled(False)
            abort = Cancellation()
            run_abort_id = uuid4().hex
            self._host.register_run(effective_session_id, run_abort_id, abort)
            log_scope = ExitStack()
            try:
                log_scope.enter_context(bind_log_context(session_id=effective_session_id, revision_id=self._host.revision_id))
                try:
                    session = self._host.store.session(effective_session_id)
                except KeyError:
                    session = self._host.create_session_row(effective_session_id)
                if session.status in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    if root_action_budget is not None:
                        raise ValueError("a queued follow-up cannot assign a new root action budget; resume with an explicit extension")
                    return self._host.queue_followup(session, prompt, max_steps, images=images)
                self._host.check_session(session)
                if not self._host.admits_fresh_work(session):
                    raise ValueError("unfinished session requires explicit resume")
                root_id, initial_root_budget, birth_model = self._resolve_root_authorization(
                    session,
                    effective_session_id,
                    root_action_budget=root_action_budget,
                    child_root_id=_root_id,
                )
                execution = _Execution(
                    session,
                    _Cursor(root_id=root_id, initial_root_budget=initial_root_budget, max_steps=max_steps, model_override=birth_model),
                    list(self._host.store.events(effective_session_id, limit=session.last_event_sequence)) if session.last_event_sequence else [],
                    run_abort_id,
                    interaction=interaction,
                )
                if _refuse_reserved_cancelled and _reserved_cancelled(execution.events):
                    # A cancel claimed this reserved child before its first run started
                    # (checked under the session lock, so a late driver can never slip
                    # past the claim): report the cancellation instead of starting work.
                    return CoreResult(
                        effective_session_id,
                        "",
                        self._host.revision_id,
                        SessionStatus.INTERRUPTED,
                        error="child was cancelled before its first run",
                        stop_cause="owner_cancel",
                    )
                if session.status is SessionStatus.INTERRUPTED:
                    # Finish the abandoned stopped prefix on its own cursor first,
                    # then start the new user turn with a fresh cursor: it must not
                    # inherit a stale continuation claim or a spent chain budget.
                    previous = self._host.store.checkpoint(effective_session_id)
                    if previous is not None and isinstance(previous.payload, Mapping):
                        execution.cursor = _Cursor.model_validate(json_wire_object(previous.payload))
                        execution.cursor.step = 0
                        execution.cursor.stop_cause = None
                    if execution.cursor.batch_sequence is not None or execution.cursor.deferred_sequence is not None:
                        # The stopped batch is never replayed: report its members before the new turn.
                        self._host.tool_execution.interrupt_batch(execution)
                    # The new user turn has its own root identity and optional authorization.
                    execution.cursor = _Cursor(
                        root_id=root_id, initial_root_budget=initial_root_budget, max_steps=max_steps, model_override=birth_model
                    )
                user_payload: dict[str, object] = {"content": prompt, "trigger": "user"}
                if max_steps is not None:
                    user_payload["max_steps"] = max_steps
                if root_action_budget is not None:
                    user_payload["root_action_budget"] = root_action_budget
                if images:
                    user_payload["images"] = [img.as_payload() for img in images]
                self._host.commit_pipeline.commit(
                    execution,
                    SessionStatus.RUNNING,
                    CheckpointKind.READY,
                    EventDraft(EventType.USER_MESSAGE, "client", "user", user_payload),
                    start_turn=True,
                )
                log_scope.enter_context(bind_log_context(run_id=execution.session.run_id, revision_id=execution.session.active_revision_id))
                result = self._host.turn_driver.drive(execution)
            finally:
                try:
                    self._host.unregister_run(effective_session_id)
                finally:
                    log_scope.close()
        self._host.drain_deferred_requests(effective_session_id)
        self._host.background_drain_pending(effective_session_id)
        self.drive_pending(effective_session_id)
        return result

    def resume(self, session_id: str, spec: ResumeSpec) -> CoreResult:
        return execute_resume(self._host, session_id, spec)

    def drive_pending(self, session_id: str, *, limit: int = 32) -> None:
        """Drive owned queued follow-up work at a safe boundary, outside the run lock.

        Returns nothing on purpose: `run`/`resume` report the result of the
        operation the caller actually requested. Auto-driven run outcomes stay
        observable through durable events, continuation rows (status, output,
        error), and `drain_continuations`. Only "nothing left to claim" is
        absorbable here; malformed checkpoints and invalid payloads must raise.
        """
        if not self._host.auto_drain:
            return
        for _ in range(max(1, limit)):
            claim = self._host.claim_pending_followup(session_id)
            if claim is not None:
                run_res = self._host.execute_claimed_followup(session_id, claim)
                if run_res.status not in ("completed", "idle"):
                    return
                continue
            try:
                results = self._host.drain_continuations(session_id, limit=1, _automatic=True)
            except StoreConflict:
                # No pending or claimed continuation remains: the chain is done.
                return
            if not results:
                return
            if results[-1].run_status not in ("completed", "idle"):
                return

    def drive_pending_activations(self) -> None:
        _drive_pending_activations(self._host, self.consume_resume_intent)

    def consume_resume_intent(self, session_id: str) -> None:
        """Claim and drive one owed continuation, exactly once, on its own captured generation."""
        _consume_resume_intent(self._host, session_id)
