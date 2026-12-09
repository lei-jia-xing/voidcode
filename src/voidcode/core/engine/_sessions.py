"""Session, run, resume, transcript, usage, follow-up, ask, and approval entry points.

Every method resolves session truth and revision eligibility before delegating to
the runtime component that owns the work. The lifecycle base supplies state,
locks, and the dispatch fence."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from typing import Literal
from uuid import uuid4

from ...sdk.client import (
    ApprovalPolicyRule,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    QueuedFollowup,
    ResumeSpec,
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
    SessionRow,
    validated_session_id,
)
from ...sdk.json_values import json_wire_object
from ...sdk.maintenance import PrunePlan, StateGcPlan
from ...sdk.provider import ImageAttachment
from ...sdk.services import ArtifactPage, PluginBudget, SessionUsageReport
from ...sdk.trace import SessionTraceReport, compute_output_tps
from ...sdk.transcript import ContextHistory, TranscriptPage
from ..cancellation import Cancellation
from ..events import CHILD_MESSAGE_OWNER
from ..execution import _Cursor, _Execution, bound_session_events, find_pending_deferred_request
from ..state_gc import collect_state_garbage
from ..storage.prune_plan import inspect_prune_plan
from ..storage.store import CheckpointKind, EventDraft, SessionRecord, SessionStatus, StoreConflict, StoredEvent
from ._lifecycle import CoreLifecycle
from ._rewind import list_rewind_points
from ._rewind_plan import CausalRewindPlan, build_causal_rewind_plan, build_fork_child_specs
from .followup import ClaimedFollowup, FollowupSubmission
from .interactive_ask import AskBinding, AskOutcome, is_ask_binding_expired
from .turn_execution import CoreResult


class CoreSessions(CoreLifecycle):
    """Session, run, resume, transcript, usage, follow-up, ask, and approval entry points."""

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

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        """List committed user prompts where ``session_id`` may fork backward."""
        self.ensure_open()
        session = self.session(session_id)
        if session.parent_session_id is not None:
            raise ValueError("delegated child sessions cannot be rewound directly")
        events = bound_session_events(self.store, session)
        return list_rewind_points(events)

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        """Read-only causal effect plan for rewinding ``session_id`` without mutating sessions or processes."""
        validated_session_id(session_id)
        with self._session_lock(session_id):
            self.ensure_open()
            source = self.session(session_id)
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            plan = build_causal_rewind_plan(
                self.store,
                self._snapshot.plugin_runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                workspace=self.workspace,
            )
            return plan.to_plan_receipt()

    def _settle_rewind_active_effects(
        self,
        plan: CausalRewindPlan,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Cancel active processes and descendant subagents invalidated by ``plan`` before forking."""
        processes = self._snapshot.plugin_runtime.processes
        cancelled_procs: list[str] = []
        cancelled_procs.extend(processes.cancel_session_processes(plan.source_session_id, after_sequence=plan.through_sequence))
        for child in plan.surviving_children:
            cancelled_procs.extend(processes.cancel_session_processes(child.source_child_id, after_sequence=child.through_sequence))
        for pruned_sid in plan.pruned_physical_children:
            cancelled_procs.extend(processes.cancel_session_processes(pruned_sid, after_sequence=None))

        cancelled_children: list[str] = []
        for cid in plan.active_descendants:
            rec = self.store.session(cid)
            if rec.status is SessionStatus.IDLE and rec.run_id is None:
                if self._delegation._claim_reserved_child(cid, "parent rewind cancellation"):
                    cancelled_children.append(cid)
                continue
            stopped = self.cancel_session(cid, "parent rewind cancellation", cause="owner_cancel")
            pending = self.store.cancel_pending_continuations(cid, CHILD_MESSAGE_OWNER)
            if stopped or pending > 0:
                cancelled_children.append(cid)

        deadline = time.monotonic() + 5.0
        for cid in plan.active_descendants:
            while time.monotonic() < deadline:
                cur = self.store.session(cid)
                if cur.status not in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    break
                time.sleep(0.01)
            cur = self.store.session(cid)
            if cur.status in (SessionStatus.RUNNING, SessionStatus.WAITING):
                raise StoreConflict(f"descendant child session {cid!r} is still stopping; retry rewind")
        return tuple(dict.fromkeys(cancelled_children)), tuple(dict.fromkeys(cancelled_procs))

    def rewind_session(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        cancel_active: bool = True,
    ) -> RewindReceipt:
        """Create a derived idle session tree (parent, surviving children, and states) at a rewind cut."""
        validated_session_id(session_id)
        fork_id = uuid4().hex if new_session_id is None else validated_session_id(new_session_id)
        if fork_id == session_id:
            raise ValueError("new_session_id must differ from session_id")
        with self._session_lock(session_id):
            self.ensure_open()
            source = self.session(session_id)
            source.require_unarchived()
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            if source.status is SessionStatus.RUNNING:
                raise ValueError("cannot rewind a running session; cancel the active run first")
            runtime = self._snapshot.plugin_runtime
            cancelled_children: list[str] = []
            cancelled_procs: list[str] = []
            plan = build_causal_rewind_plan(
                self.store,
                runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                fork_id=fork_id,
                workspace=self.workspace,
            )
            if (plan.active_descendants or plan.active_processes) and not cancel_active:
                active_parts: list[str] = []
                if plan.active_descendants:
                    active_parts.append(f"descendant session(s) {', '.join(plan.active_descendants)}")
                if plan.active_processes:
                    active_parts.append(f"background process(es) {', '.join(plan.active_processes)}")
                raise ValueError(f"cannot rewind while {' and '.join(active_parts)} remain active; retry with cancel_active=True")
            settled_child_cuts: dict[str, int] = {}
            if plan.active_descendants or plan.active_processes:
                active_set = set(plan.active_descendants)
                for surviving in plan.surviving_children:
                    if surviving.source_child_id in active_set:
                        settled_child_cuts[surviving.source_child_id] = surviving.through_sequence
                settled_children, settled_procs = self._settle_rewind_active_effects(plan)
                cancelled_children.extend(settled_children)
                cancelled_procs.extend(settled_procs)
                source = self.session(session_id)
                if source.status is SessionStatus.RUNNING:
                    raise ValueError("cannot rewind a running session; cancel the active run first")
                plan = build_causal_rewind_plan(
                    self.store,
                    runtime,
                    source,
                    before_sequence=before_sequence,
                    through_sequence=through_sequence,
                    fork_id=fork_id,
                    workspace=self.workspace,
                    max_child_cuts=settled_child_cuts or None,
                )

            created: SessionRecord | None = None
            for _attempt in range(3):
                recorded = self.store.workspace_current(str(self.workspace)) or self.revision_id
                try:
                    created = self.store.fork_session_tree(
                        source_session_id=session_id,
                        new_session_id=fork_id,
                        workspace=str(self.workspace),
                        revision_id=recorded,
                        through_sequence=plan.through_sequence,
                        rewound_user_sequence=plan.rewound_user_sequence,
                        turn_count=plan.turn_count,
                        expected_last_event_sequence=plan.expected_last_event_sequence,
                        root_prepared_states=plan.root_prepared_states,
                        children=build_fork_child_specs(plan),
                    )
                    break
                except StoreConflict:
                    source = self.session(session_id)
                    if source.status is SessionStatus.RUNNING:
                        raise ValueError("cannot rewind a running session; cancel the active run first") from None
                    plan = build_causal_rewind_plan(
                        self.store,
                        runtime,
                        source,
                        before_sequence=before_sequence,
                        through_sequence=through_sequence,
                        fork_id=fork_id,
                        workspace=self.workspace,
                        max_child_cuts=settled_child_cuts or None,
                    )
                    continue
            if created is None:
                raise StoreConflict(f"could not rewind session {session_id!r}: the workspace revision kept moving")
            all_cancelled_children = tuple(dict.fromkeys([*cancelled_children, *plan.active_descendants]))
            settled_fork_effects = runtime.settle_fork_effects(
                plan.to_root_fork_context(
                    workspace=self.workspace,
                    cancelled_children=all_cancelled_children,
                )
            )
            summary, created_at, updated_at = self.store.session_meta(created.session_id)
            fork_origin = self.store.session_fork_origin(created.session_id)
            self.notify_commit()
            effects = plan.to_effect_summary(
                cancelled_children=tuple(dict.fromkeys(cancelled_children)),
                cancelled_processes=tuple(dict.fromkeys(cancelled_procs)),
                extra_irreversible_effects=settled_fork_effects,
            )
            return RewindReceipt(
                session=SessionRow(
                    session_id=created.session_id,
                    workspace=created.workspace,
                    status=created.status.value,
                    active_revision_id=created.active_revision_id,
                    run_id=created.run_id,
                    turn=created.turn,
                    last_event_sequence=created.last_event_sequence,
                    summary=summary,
                    created_at=created_at,
                    updated_at=updated_at,
                    forked_from_session_id=None if fork_origin is None else fork_origin[0],
                    forked_through_sequence=None if fork_origin is None else fork_origin[1],
                ),
                source_session_id=session_id,
                through_sequence=plan.through_sequence,
                rewound_user_sequence=plan.rewound_user_sequence,
                restored_prompt=plan.restored_prompt,
                restored_images=plan.restored_images,
                effects=effects,
            )

    def session(self, session_id: str) -> SessionRecord:
        """Fetch session metadata by ID, verifying workspace."""
        self.ensure_open()
        s = self.store.session(session_id)
        if s.workspace != str(self.workspace):
            raise ValueError("session belongs to another workspace")
        return s

    def sessions(self, *, limit: int = 100, include_archived: bool = False) -> tuple[SessionRecord, ...]:
        """Fetch sessions for this workspace, ordered by updated_at descending, up to limit."""
        self.ensure_open()
        return self.store.sessions(workspace=str(self.workspace), limit=limit, include_archived=include_archived)

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRecord:
        """Archive or restore a root session and its delegated descendants."""
        validated_session_id(session_id)
        with self._session_lock(session_id, blocking=False), self._calls_lock:
            self.ensure_open()
            root = self.session(session_id)
            if root.parent_session_id is not None:
                raise ValueError(f"archive this branch at its root session {root.root_session_id!r}")
            if (root.archived_at is not None) == archived:
                return root
            if self._activating_thread is not None:
                raise StoreConflict("capability activation is in progress; retry the archive change after it settles")
            if archived:
                if any(call.branch_id == session_id for call in self._active_calls.values()):
                    raise StoreConflict(f"session branch {session_id!r} has active work; settle it before archiving")
                processes = self.plugin_runtime.processes
                for member in (root, *self.store.descendant_sessions(session_id)):
                    if self.has_abort(member.session_id) or processes.running_session_processes(member.session_id):
                        raise StoreConflict(f"session {member.session_id!r} has active work; settle it before archiving")
            record = self.store.set_session_archived(session_id, workspace=str(self.workspace), archived=archived)
        self.notify_commit()
        if not archived:
            self._background.notify()
        return record

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        """Inspect a committed branch without pausing the live Core."""
        self.ensure_open()
        return inspect_prune_plan(self.store.path, workspace=str(self.workspace), session_id=validated_session_id(session_id))

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        """Preview reclaimable state files without taking the directory offline."""
        self.ensure_open()
        return collect_state_garbage(self._state_dir, spool_age_days=spool_age_days)

    def plugin_query(self, session_id: str, name: str, arguments: Mapping[str, object]) -> Mapping[str, object] | None:
        """Answer one named read-only plugin query in this workspace's runtime.

        The session lookup verifies the caller's session belongs to this core;
        the answering plugin is selected by the current capability generation,
        so disabling it makes the query unavailable instead of falling back to
        a core-owned file listing.
        """
        self.ensure_open()
        self.session(session_id)
        return self.plugin_runtime.execute_query(name, arguments, session_id=session_id, workspace=self.workspace)

    def show(self, session_id: str, *, events: bool = False) -> dict[str, object]:
        """Return session metadata, active checkpoint, and optional events as JSON-serializable dict."""
        self.ensure_open()
        s = self.session(session_id)
        checkpoint = self.store.checkpoint(session_id)
        payload: dict[str, object] = {
            "session_id": s.session_id,
            "status": s.status.value,
            "run_id": s.run_id,
            "revision_id": s.active_revision_id,
            "turn": s.turn,
            "last_event_sequence": s.last_event_sequence,
            "checkpoint": None if checkpoint is None else {"kind": checkpoint.kind.value, "payload": json_wire_object(checkpoint.payload)},
        }
        if s.archived_at is not None:
            payload["archived_at"] = s.archived_at
        if events:
            payload["events"] = [
                {
                    "sequence": event.sequence,
                    "type": event.event_type,
                    "run_id": event.run_id,
                    "revision_id": event.revision_id,
                    "source": event.source,
                    "actor": event.actor,
                    "payload": json_wire_object(event.payload),
                }
                for event in self.store.events(session_id)
            ]
        return payload

    def events_after(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> tuple[StoredEvent, ...]:
        """Bounded tail read of stored events for continuous SSE streaming."""
        self.ensure_open()
        self.session(session_id)
        return self.store.events_after(session_id, after_sequence=after_sequence, limit=limit)

    def tail_window(self, session_id: str, *, after_sequence: int = 0, tail_limit: int) -> tuple[int, int]:
        """Return ``(start_after_sequence, skipped_events)`` covering at most ``tail_limit`` newest events."""
        self.ensure_open()
        self.session(session_id)
        return self.store.tail_window(session_id, after_sequence=after_sequence, tail_limit=tail_limit)

    def recent_user_prompts(self, session_id: str, *, until_sequence: int, limit: int = 100) -> tuple[str, ...]:
        """Return recent non-empty user prompts at or before ``until_sequence``."""
        self.ensure_open()
        self.session(session_id)
        return self.store.recent_user_prompts(session_id, until_sequence=until_sequence, limit=limit)

    def latest_model_turn_metrics(self, session_id: str, *, until_sequence: int) -> tuple[int | None, float | None]:
        """Return ``(input_tokens, output_tps)`` for the newest ``MODEL_TURN`` at or before ``until_sequence``."""
        self.ensure_open()
        self.session(session_id)
        row = self.store.latest_model_turn_before(session_id, until_sequence=until_sequence)
        if row is None:
            return None, None
        raw_result = row.payload.get("result")
        usage = raw_result.get("usage") if isinstance(raw_result, Mapping) else None
        raw_in = usage.get("input_tokens") if isinstance(usage, Mapping) else None
        raw_out = usage.get("output_tokens") if isinstance(usage, Mapping) else None
        input_tokens = raw_in if type(raw_in) is int and raw_in >= 0 else None
        output_tokens = raw_out if type(raw_out) is int and raw_out >= 0 else None
        raw_elapsed = row.payload.get("elapsed_ms")
        raw_ttft = row.payload.get("ttft_ms")
        elapsed_ms = raw_elapsed if type(raw_elapsed) is int and raw_elapsed >= 0 else None
        ttft_ms = raw_ttft if type(raw_ttft) is int and raw_ttft >= 0 else None
        return input_tokens, compute_output_tps(output_tokens, elapsed_ms=elapsed_ms, ttft_ms=ttft_ms)

    def transcript_page(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        """One bounded transcript page; advance to next_sequence while has_more, even when empty."""
        self.ensure_open()
        self.session(session_id)
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self.plugin_runtime.transcript_page(session_id, after_sequence, limit)

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        """One bounded context prefix from the session's first record."""
        self.ensure_open()
        self.session(session_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self.plugin_runtime.context_history(session_id, limit)

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        """Calculate truthful token usage metrics strictly from immutable core facts."""
        self.ensure_open()
        s = self.session(session_id)
        return self._get_session_usage(session_id, since_sequence, until_sequence, session=s)

    def _get_session_usage(
        self,
        session_id: str,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        *,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        resolved = self.session(session_id) if session is None else session
        return self._usage.report(resolved, since_sequence=since_sequence, until_sequence=until_sequence)

    def prefix_usage(self, session_id: str, *, through_sequence: int) -> SessionUsageReport:
        """Compute cumulative usage for completion/query events at or before ``through_sequence``."""
        self.ensure_open()
        session = self.session(session_id)
        return self._usage.committed_prefix_report(session, through_sequence=through_sequence)

    def get_session_usage(
        self,
        session_id: str,
        *,
        since_sequence: int | None = None,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        seq = 0 if since_sequence is None else since_sequence
        return self._get_session_usage(session_id, since_sequence=seq, session=session)

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        """Project immutable session events into a hierarchical Span tree and truncation metrics."""
        self.ensure_open()
        session = self.session(session_id)
        return self._trace.report(
            session,
            since_sequence=since_sequence,
            until_sequence=until_sequence,
            include_children=include_children,
        )

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        """List pending user follow-ups for one session in FIFO order."""
        self.ensure_open()
        self.session(session_id)
        rows = self.store.pending_followups(session_id)
        return FollowupListReceipt(
            session_id=session_id,
            revision_id=self.revision_id,
            followups=tuple(
                QueuedFollowup(
                    continuation_id=row.continuation_id,
                    prompt=row.prompt,
                    revision_id=row.revision_id,
                    created_at=row.created_at,
                    max_steps=row.max_steps,
                    image_count=row.image_count,
                )
                for row in rows
            ),
        )

    def withdraw_followup(
        self,
        session_id: str,
        continuation_id: str,
        *,
        expected_revision: str,
    ) -> FollowupWithdrawReceipt:
        """Withdraw one pending user follow-up before claim, bound to the displayed revision."""
        self.ensure_open()
        self._check_expected_revision(expected_revision)
        if not isinstance(continuation_id, str) or not continuation_id.strip() or "\0" in continuation_id:
            raise ValueError("continuation_id must be nonempty text without NUL")
        self.session(session_id)
        record = self.store.withdraw_pending_followup(
            session_id,
            continuation_id,
            expected_revision=expected_revision,
            revision_id=self.revision_id,
        )
        self.notify_commit()
        self._delegation.notify_child_state_changed()
        return FollowupWithdrawReceipt(
            session_id=session_id,
            continuation_id=record.continuation_id,
            revision_id=self.revision_id,
            prompt=record.prompt,
            max_steps=record.max_steps,
            image_count=record.image_count,
            withdrawn=True,
        )

    def record_followup_event(
        self,
        session_id: str,
        event: EventDraft,
        *,
        run_id: str | None = None,
    ) -> None:
        self.store.append_session_event_at_tip(
            session_id,
            revision_id=self.revision_id,
            event=event,
            run_id=run_id,
        )
        self.notify_commit()

    def queue_followup(
        self,
        session: SessionRecord,
        prompt: str,
        max_steps: int | None,
        *,
        images: tuple[ImageAttachment, ...] = (),
    ) -> CoreResult:
        return self._followup.queue_followup(
            session,
            FollowupSubmission(prompt=prompt, max_steps=max_steps, images=images),
        )

    def execute_claimed_followup(self, session_id: str, claim: ClaimedFollowup) -> CoreResult:
        return self._followup.execute_claimed_followup(session_id, claim)

    def claim_pending_followup(self, session_id: str) -> ClaimedFollowup | None:
        return self._followup.claim_pending_followup(session_id)

    def ask_binding(self, execution: _Execution, cursor: _Cursor) -> AskBinding:
        return self._interactive_ask.resolve_ask_binding(execution, cursor)

    def ask_binding_expired(self, binding: AskBinding) -> bool:
        return is_ask_binding_expired(binding)

    def adopt_ask_terminal(self, execution: _Execution, binding: AskBinding, outcome: AskOutcome) -> None:
        self._interactive_ask.adopt_ask_terminal(execution, binding, outcome)

    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool:
        policies = self.store.approval_policies(session_id)
        for policy in policies:
            target_tool = policy.get("tool_name")
            if target_tool not in ("*", tool_name):
                continue
            policy_digest = policy.get("definition_digest")
            policy_target = policy.get("target_id")
            if isinstance(policy_digest, str) and policy_digest and policy_digest != definition_digest:
                continue
            if isinstance(policy_target, str) and policy_target and policy_target != target_id:
                continue
            pattern = policy.get("pattern")
            if pattern is None:
                return True
            pattern_str = str(pattern)
            path = arguments.get("path")
            if isinstance(path, str) and (path.startswith(pattern_str) or path == pattern_str):
                return True
            command = arguments.get("command")
            if isinstance(command, str) and (command.startswith(pattern_str) or command == pattern_str):
                return True
            for val in arguments.values():
                if isinstance(val, str) and (val.startswith(pattern_str) or val == pattern_str):
                    return True
        return False

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        self.session(session_id)
        raw_list = self.store.approval_policies(session_id)
        res: list[ApprovalPolicyRule] = []
        for item in raw_list:
            raw_created = item.get("created_at")
            created_at = int(raw_created) if isinstance(raw_created, (int, float, str)) else 0
            res.append(
                ApprovalPolicyRule(
                    rule_id=str(item["rule_id"]),
                    tool_name=str(item["tool_name"]),
                    pattern=str(item["pattern"]) if item.get("pattern") is not None else None,
                    created_at=created_at,
                )
            )
        return res

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        with self._session_lock(session_id):
            self.session(session_id).require_unarchived()
            revoked = self.store.revoke_approval_policy(session_id, rule_id, revision_id=self.revision_id)
            if revoked:
                self.notify_commit()
            return revoked

    def session_budgets(self, session_id: str) -> Sequence[PluginBudget]:
        return self.store.session_budgets(session_id)

    def cancel_pending_continuations(self, session_id: str, reason: str) -> None:
        self.store.cancel_pending_continuations(session_id, reason)

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage:
        return self._projection.page(digest, offset, limit)

    def create_session_row(self, session_id: str) -> SessionRecord:
        return self._create_session_row(session_id)
