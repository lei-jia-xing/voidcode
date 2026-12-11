"""Causal session rewind points, plans, and fork."""

from __future__ import annotations

import time
from uuid import uuid4

from ...sdk._client_common import (
    SessionRow,
    validated_session_id,
)
from ...sdk._client_rewind_models import (
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
)
from ..events import CHILD_MESSAGE_OWNER
from ..execution import bound_session_events
from ..storage.store import SessionRecord, SessionStatus, StoreConflict
from ._lifecycle import CoreLifecycle
from ._rewind import list_rewind_points
from ._rewind_plan import CausalRewindPlan, build_causal_rewind_plan, build_fork_child_specs


class CoreSessionRewind(CoreLifecycle):
    """Rewind points, plan inspection, and causal fork execution."""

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

        # Per-descendant settle budget: children stop sequentially, so one slow
        # child must not consume the budget of those settling after it.
        for cid in plan.active_descendants:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = self.store.session(cid)
                if cur.status not in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    break
                time.sleep(0.01)
            if self.store.session(cid).status in (SessionStatus.RUNNING, SessionStatus.WAITING):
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
