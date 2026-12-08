"""Owner-state deactivation transform: park live runs for resume after re-enable."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from voidcode.sdk.plugin import SessionForkContext

from .state import WorkflowState, _state_lock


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


def prepare_workflows_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Park live workflow runs at the causal fork point so explicit resume is required."""
    if not state:
        return state
    decoded = WorkflowState.from_payload(state) if isinstance(state, Mapping) else WorkflowState(MappingProxyType({}))
    parked = {
        run_id: run.with_status("parked", "session rewound; inspect or resume if needed") if run.status in ("running", "paused") else run
        for run_id, run in decoded.runs.items()
    }
    _ = fork_context
    return WorkflowState(MappingProxyType(parked)).to_payload()
