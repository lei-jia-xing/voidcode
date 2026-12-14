"""Causal session rewind points, plans, and fork execution.

Owns rewind orchestration over the pure plan builders in ``_rewind_plan``:
settle active effects, fork the tree at a cut, and report the receipt.
"""

from __future__ import annotations

import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ...sdk._client_common import validated_session_id
from ...sdk._client_rewind_models import RewindPlanReceipt, RewindPoint, RewindReceipt
from ...sdk.hooks import StopCause
from ..events import CHILD_MESSAGE_OWNER
from ..execution import bound_session_events
from ..local_store import LOCAL_DIRECTORY, copy_session_local_dir
from ..plugins import PluginRuntime
from ..storage.store import SessionRecord, SessionStatus, SqliteStore, StoreConflict
from ._rewind import list_rewind_points, summarize_abandoned_branch
from ._rewind_plan import CausalRewindPlan, build_causal_rewind_plan, build_fork_child_specs


class SessionRewindHost(Protocol):
    """Core capabilities required by causal rewind orchestration."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def state_dir(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...

    def notify_commit(self) -> None: ...

    def cancel_session(self, session_id: str, reason: str, *, cause: StopCause) -> bool: ...

    def claim_reserved_child(self, child_id: str, reason: str) -> bool: ...


class SessionRewindManager:
    """Rewind points, plan inspection, and causal fork execution."""

    def __init__(self, host: SessionRewindHost) -> None:
        self._host = host

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        """List committed user prompts where ``session_id`` may fork backward."""
        self._host.ensure_open()
        session = self._host.session(session_id)
        if session.parent_session_id is not None:
            raise ValueError("delegated child sessions cannot be rewound directly")
        events = bound_session_events(self._host.store, session)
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
        with self._host.session_lock(session_id):
            self._host.ensure_open()
            source = self._host.session(session_id)
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            plan = build_causal_rewind_plan(
                self._host.store,
                self._host.plugin_runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                workspace=self._host.workspace,
            )
            return plan.to_plan_receipt()

    def _settle_rewind_active_effects(
        self,
        plan: CausalRewindPlan,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Cancel active processes and descendant subagents invalidated by ``plan`` before forking."""
        processes = self._host.plugin_runtime.processes
        cancelled_procs: list[str] = []
        cancelled_procs.extend(processes.cancel_session_processes(plan.source_session_id, after_sequence=plan.through_sequence))
        for child in plan.surviving_children:
            cancelled_procs.extend(processes.cancel_session_processes(child.source_child_id, after_sequence=child.through_sequence))
        for pruned_sid in plan.pruned_physical_children:
            cancelled_procs.extend(processes.cancel_session_processes(pruned_sid, after_sequence=None))

        cancelled_children: list[str] = []
        for cid in plan.active_descendants:
            rec = self._host.store.session(cid)
            if rec.status is SessionStatus.IDLE and rec.run_id is None:
                if self._host.claim_reserved_child(cid, "parent rewind cancellation"):
                    cancelled_children.append(cid)
                continue
            stopped = self._host.cancel_session(cid, "parent rewind cancellation", cause="owner_cancel")
            pending = self._host.store.cancel_pending_continuations(cid, CHILD_MESSAGE_OWNER)
            if stopped or pending > 0:
                cancelled_children.append(cid)

        # Per-descendant settle budget: children stop sequentially, so one slow
        # child must not consume the budget of those settling after it.
        for cid in plan.active_descendants:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = self._host.store.session(cid)
                if cur.status not in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    break
                time.sleep(0.01)
            if self._host.store.session(cid).status in (SessionStatus.RUNNING, SessionStatus.WAITING):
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
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        """Create a derived idle session tree (parent, surviving children, and states) at a rewind cut."""
        validated_session_id(session_id)
        fork_id = uuid4().hex if new_session_id is None else validated_session_id(new_session_id)
        if fork_id == session_id:
            raise ValueError("new_session_id must differ from session_id")
        with self._host.session_lock(session_id):
            self._host.ensure_open()
            source = self._host.session(session_id)
            source.require_unarchived()
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            if source.status is SessionStatus.RUNNING:
                raise ValueError("cannot rewind a running session; cancel the active run first")
            runtime = self._host.plugin_runtime
            cancelled_children: list[str] = []
            cancelled_procs: list[str] = []
            plan = build_causal_rewind_plan(
                self._host.store,
                runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                fork_id=fork_id,
                workspace=self._host.workspace,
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
                source = self._host.session(session_id)
                if source.status is SessionStatus.RUNNING:
                    raise ValueError("cannot rewind a running session; cancel the active run first")
                plan = build_causal_rewind_plan(
                    self._host.store,
                    runtime,
                    source,
                    before_sequence=before_sequence,
                    through_sequence=through_sequence,
                    fork_id=fork_id,
                    workspace=self._host.workspace,
                    max_child_cuts=settled_child_cuts or None,
                )

            effective_branch_summary: str | None = None
            if branch_summary is not None:
                trimmed = branch_summary.strip()
                if not trimmed:
                    raise ValueError("branch_summary must be non-empty text when provided")
                if len(trimmed.encode("utf-8")) > 4096:
                    raise ValueError("branch_summary exceeds 4096-byte bound")
                effective_branch_summary = trimmed
            elif carry_summary:
                effective_branch_summary = summarize_abandoned_branch(
                    bound_session_events(self._host.store, source),
                    after_sequence=plan.through_sequence,
                )

            created: SessionRecord | None = None
            for _attempt in range(3):
                recorded = self._host.store.workspace_current(str(self._host.workspace)) or self._host.revision_id
                try:
                    created = self._host.store.fork_session_tree(
                        source_session_id=session_id,
                        new_session_id=fork_id,
                        workspace=str(self._host.workspace),
                        revision_id=recorded,
                        through_sequence=plan.through_sequence,
                        rewound_user_sequence=plan.rewound_user_sequence,
                        turn_count=plan.turn_count,
                        expected_last_event_sequence=plan.expected_last_event_sequence,
                        root_prepared_states=plan.root_prepared_states,
                        children=build_fork_child_specs(plan),
                        branch_summary=effective_branch_summary,
                    )
                    break
                except StoreConflict:
                    source = self._host.session(session_id)
                    if source.status is SessionStatus.RUNNING:
                        raise ValueError("cannot rewind a running session; cancel the active run first") from None
                    plan = build_causal_rewind_plan(
                        self._host.store,
                        runtime,
                        source,
                        before_sequence=before_sequence,
                        through_sequence=through_sequence,
                        fork_id=fork_id,
                        workspace=self._host.workspace,
                        max_child_cuts=settled_child_cuts or None,
                    )
                    continue
            if created is None:
                raise StoreConflict(f"could not rewind session {session_id!r}: the workspace revision kept moving")
            local_root = self._host.state_dir / LOCAL_DIRECTORY
            copy_session_local_dir(local_root, session_id, created.session_id)
            for child_spec in build_fork_child_specs(plan):
                copy_session_local_dir(local_root, child_spec.source_child_id, child_spec.physical_child_id)
            all_cancelled_children = tuple(dict.fromkeys([*cancelled_children, *plan.active_descendants]))
            settled_fork_effects = runtime.settle_fork_effects(
                plan.to_root_fork_context(
                    workspace=self._host.workspace,
                    cancelled_children=all_cancelled_children,
                )
            )
            session = self._host.store.session_row(created.session_id)
            self._host.notify_commit()
            effects = plan.to_effect_summary(
                cancelled_children=tuple(dict.fromkeys(cancelled_children)),
                cancelled_processes=tuple(dict.fromkeys(cancelled_procs)),
                extra_irreversible_effects=settled_fork_effects,
            )
            return RewindReceipt(
                session=session,
                source_session_id=session_id,
                through_sequence=plan.through_sequence,
                rewound_user_sequence=plan.rewound_user_sequence,
                restored_prompt=plan.restored_prompt,
                restored_images=plan.restored_images,
                effects=effects,
                branch_summary=effective_branch_summary,
            )
