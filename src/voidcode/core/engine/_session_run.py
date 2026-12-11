"""Session run/resume entry points and deferred-request draining."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Literal
from uuid import uuid4

from ...sdk._client_common import validated_session_id
from ...sdk._client_run_models import ResumeSpec
from ...sdk.provider import ImageAttachment
from ...sdk.services import ArtifactPage
from ..cancellation import Cancellation
from ..execution import _Cursor, _Execution, bound_session_events, find_pending_deferred_request
from ..storage.store import CheckpointKind, SessionRecord, SessionStatus, StoreConflict
from ._lifecycle import CoreLifecycle
from .turn_execution import CoreResult


class CoreSessionRun(CoreLifecycle):
    """Run, resume, ask-answer, and deferred-request entry points."""

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        """Read immutable workspace artifact bytes, never a caller-supplied path."""
        self.ensure_open()
        return self._projection.read(sha256, offset=offset, limit=limit)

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
        return self._run_coordinator.run(
            prompt,
            session_id=session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            images=images,
            interaction=interaction,
        )

    def _run(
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
        return self._run_coordinator._run(
            prompt,
            session_id=session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            prompt_max_bytes=prompt_max_bytes,
            images=images,
            _root_id=_root_id,
            _refuse_reserved_cancelled=_refuse_reserved_cancelled,
            interaction=interaction,
        )

    def resume(self, session_id: str, spec: ResumeSpec | None = None) -> CoreResult:
        validated_session_id(session_id)
        return self._run_coordinator.resume(session_id, spec or ResumeSpec())

    def answer_ask(
        self,
        session_id: str,
        request_id: str,
        values: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> CoreResult:
        """Adopt one client's answer for the session's live ask and continue the run."""
        return self._interactive_ask.answer_ask(session_id, request_id, values, expected_revision=expected_revision)

    def cancel_ask(self, session_id: str, request_id: str, *, expected_revision: str) -> CoreResult:
        """Adopt one client's cancellation for the session's live ask and continue the run."""
        return self._interactive_ask.cancel_ask(session_id, request_id, expected_revision=expected_revision)

    def sweep_expired_asks(self) -> None:
        """Settle caller-declared ask expiries due now; one bad session never stops the sweep."""
        self._interactive_ask.sweep_expired_asks()

    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None:
        """Run committed deferred requests after their caller's callback lease has returned."""
        with self._session_lock(session_id):
            while True:
                self.ensure_open()
                session = self.session(session_id)
                checkpoint = self.store.checkpoint(session_id)
                foreground_parked = (
                    foreground_composition_id is not None
                    and session.status is SessionStatus.WAITING
                    and checkpoint is not None
                    and checkpoint.kind is not CheckpointKind.TERMINAL
                    and checkpoint.run_id == session.run_id
                    and checkpoint.payload.get("composition_id") == foreground_composition_id
                )
                if not self.admits_fresh_work(session) and not foreground_parked:
                    return
                events = bound_session_events(self.store, session)
                decoded = find_pending_deferred_request(
                    events,
                    background_action_id=background_action_id,
                    foreground_composition_id=foreground_composition_id,
                )
                if decoded is None:
                    return
                request_action_id = decoded.background_action_id
                request_foreground_id = decoded.foreground_composition_id
                action_id = decoded.action_id
                if action_abort is not None and action_abort.is_set():
                    if action_id is not None:
                        action_stop_cause = self._background.abort_cause(action_id)
                        status = "cancelled" if action_stop_cause == "owner_cancel" else "interrupted"
                        cancel_requests = (
                            self.cancel_foreground_tool_requests if request_foreground_id is not None else self.cancel_background_tool_requests
                        )
                        cancel_requests(
                            session_id,
                            action_id,
                            status=status,
                            stop_cause=action_stop_cause,
                            reason="driver stopped before deferred dispatch",
                        )
                    return
                root_id = decoded.root_id or ("" if action_id else uuid4().hex)
                root_budget = decoded.root_action_budget
                origin_tools = decoded.origin_visible_tools
                origin_readonly = decoded.origin_readonly
                authority_missing = decoded.authority_missing
                foreground_resume_run_id: str | None = None
                resume_payload: Mapping[str, object] | None = None
                raw_owner: object | None = None
                if request_foreground_id is not None:
                    if not foreground_parked or checkpoint is None or not isinstance(checkpoint.payload, Mapping):
                        raise StoreConflict("foreground deferred request lost its parked composition checkpoint")
                    foreground_resume_run_id = session.run_id
                    if not foreground_resume_run_id:
                        raise StoreConflict("foreground deferred request lost its parent run identity")
                    resume_payload = dict(checkpoint.payload)
                    raw_owner = checkpoint.payload.get("composition_owner")
                execution = _Execution(
                    session,
                    _Cursor(
                        root_id=root_id,
                        initial_root_budget=root_budget,
                        deferred_only=True,
                        deferred_action_id=request_action_id,
                        deferred_origin_tools=origin_tools,
                        deferred_origin_readonly=origin_readonly,
                        deferred_authority_missing=authority_missing,
                        logical_turn=uuid4().hex,
                        composition_id=request_foreground_id,
                        composition_owner=raw_owner if isinstance(raw_owner, str) else None,
                        foreground_resume_payload=resume_payload,
                        foreground_resume_run_id=foreground_resume_run_id,
                    ),
                    events,
                    foreground_resume_run_id if foreground_resume_run_id is not None else uuid4().hex,
                )
                if action_abort is None:
                    abort = Cancellation()
                else:
                    abort = Cancellation(
                        action_abort,
                        linked_reason="driver stopped",
                        linked_stop_cause_provider=lambda action_id=action_id or "": self._background.stop_cause(action_id),
                    )
                self._cancellations.register_run(session_id, execution.run_id, abort)
                try:
                    self._commit_pipeline.commit(execution, SessionStatus.RUNNING, CheckpointKind.READY)
                    result = self._turn_driver.drive(execution)
                finally:
                    self._cancellations.unregister_run(session_id)
                if result.status not in ("completed", "idle"):
                    return

    def create_session(self, session_id: str | None = None) -> SessionRecord:
        """Create a new durable session in idle state bound to workspace and active revision."""
        self.ensure_open()
        sid = uuid4().hex if session_id is None else session_id
        return self._create_session_row(sid)

    def _create_session_row(self, session_id: str) -> SessionRecord:
        """Create a session on the workspace's recorded revision, retrying if it moves first."""
        for _attempt in range(3):
            recorded = self.store.workspace_current(str(self.workspace)) or self.revision_id
            try:
                return self.store.create_session(session_id, str(self.workspace), recorded)
            except StoreConflict:
                continue
        raise StoreConflict(f"could not create session {session_id!r}: the workspace revision kept moving")
