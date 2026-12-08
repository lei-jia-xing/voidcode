"""Owner-state deactivation and causal fork transforms for workflows."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

from voidcode.sdk.plugin import SessionForkContext

from .state import WorkflowNode, WorkflowRun, WorkflowState, _clock_ms, _state_lock


def prepare_workflows_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Park every live run: the driver is gone, children stay core-owned for resume."""
    _ = (scope, scope_key, tip_sequence)
    with _state_lock(scope_key):
        decoded = WorkflowState.from_payload(state) if isinstance(state, Mapping) else WorkflowState(MappingProxyType({}))
        parked = {
            run_id: run.with_status("parked", "workflows disabled; resume after re-enable") if run.status in ("running", "paused") else run
            for run_id, run in decoded.runs.items()
        }
        return WorkflowState(MappingProxyType(parked)).to_payload()


def _fork_node(node: WorkflowNode, *, fork_context: SessionForkContext, run_was_live: bool) -> WorkflowNode:
    child_id = node.child_session_id
    if child_id is not None and not fork_context.is_child:
        in_surviving = child_id in fork_context.forked_children
        pruned_logical_ids = {item.logical_child_id for item in fork_context.pruned_children.values()} | set(fork_context.pruned_children)
        if child_id in pruned_logical_ids or not in_surviving:
            next_status = "interrupted" if node.status in ("pending", "running", "waiting") else node.status
            next_error = "child pruned during session rewind" if node.status in ("pending", "running", "waiting") else node.error
            return replace(node, child_session_id=None, status=next_status, error=next_error)
    if run_was_live and node.status in ("running", "waiting"):
        return replace(
            node,
            status="interrupted",
            error=node.error or "session rewound; resume workflow to rejoin child",
        )
    return node


def prepare_workflows_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Rebind run ownership, clear stale driver action ids, park live runs, and settle fork child nodes."""
    if not state:
        return state
    decoded = WorkflowState.from_payload(state) if isinstance(state, Mapping) else WorkflowState(MappingProxyType({}))
    updated: dict[str, WorkflowRun] = {}
    now = _clock_ms()
    for run_id, run in decoded.runs.items():
        run_was_live = run.status in ("running", "paused")
        nodes = tuple(_fork_node(node, fork_context=fork_context, run_was_live=run_was_live) for node in run.nodes)
        next_status = "parked" if run_was_live else run.status
        next_error = "session rewound; inspect or resume if needed" if run_was_live else run.error
        next_action_id = None if next_status == "parked" else run.action_id
        updated[run_id] = replace(
            run,
            session_id=fork_context.target_session_id,
            status=next_status,
            error=next_error,
            action_id=next_action_id,
            nodes=nodes,
            updated_at=now,
        )
    return WorkflowState(MappingProxyType(updated)).to_payload()
