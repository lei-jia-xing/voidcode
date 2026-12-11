"""Lifecycle transforms for disabling or forking the subagents plugin."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.capabilities.worktrees import load_worktree_for_child, remove_worktree
from voidcode.sdk._client_rewind_models import IrreversibleEffectSummary
from voidcode.sdk.plugin import SessionForkContext

from .state import DelegationState


def prepare_subagents_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Child/group mappings survive untouched as history.

    Children are core-owned, not leases; running children block the switch, and the
    mappings resume control on re-enable.
    """
    _ = (scope, scope_key, tip_sequence)
    return state


def prepare_subagents_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Keep only delegated children that survived the causal fork cut."""
    if not state:
        return state
    decoded = DelegationState.from_payload(state)
    surviving_ids = set(fork_context.forked_children)
    children = {child_id: record for child_id, record in decoded.children.items() if child_id in surviving_ids}
    groups: dict[str, tuple[str, ...]] = {}
    for group_id, members in decoded.groups.items():
        kept = tuple(member for member in members if member in children)
        if kept:
            groups[group_id] = kept
    return DelegationState(children=children, groups=groups).to_payload()


def _scan_subagent_worktrees(
    fork_context: SessionForkContext,
    *,
    cleanup: bool,
) -> tuple[IrreversibleEffectSummary, ...]:
    workspace = fork_context.workspace
    if workspace is None or fork_context.is_child:
        return ()
    candidate_ids: list[str] = []
    seen: set[str] = set()
    for pruned in fork_context.pruned_children.values():
        if pruned.source_child_id not in seen:
            seen.add(pruned.source_child_id)
            candidate_ids.append(pruned.source_child_id)
    for cancelled_id in fork_context.cancelled_children:
        if cancelled_id not in seen:
            seen.add(cancelled_id)
            candidate_ids.append(cancelled_id)
    if not candidate_ids:
        return ()

    reports: list[IrreversibleEffectSummary] = []
    for child_id in candidate_ids:
        wt = load_worktree_for_child(workspace, child_id)
        if wt is None:
            continue
        if wt.merge_status == "conflict":
            reports.append(
                IrreversibleEffectSummary(
                    session_id=child_id,
                    tool_name="subagents.worktree",
                    effects=("worktree_conflict_preserved",),
                    count=1,
                )
            )
            continue
        if cleanup:
            try:
                remove_worktree(wt)
            except OSError, ValueError:
                reports.append(
                    IrreversibleEffectSummary(
                        session_id=child_id,
                        tool_name="subagents.worktree",
                        effects=("worktree_cleanup_failed",),
                        count=1,
                    )
                )
    return tuple(reports)


def inspect_subagents_fork_effects(
    fork_context: SessionForkContext,
) -> tuple[IrreversibleEffectSummary, ...]:
    """Report isolated child worktree conflicts that rewind will preserve past the cut."""
    return _scan_subagent_worktrees(fork_context, cleanup=False)


def settle_subagents_fork_effects(
    fork_context: SessionForkContext,
) -> tuple[IrreversibleEffectSummary, ...]:
    """Clean non-conflict worktrees for pruned/cancelled children after a rewind fork commits."""
    return _scan_subagent_worktrees(fork_context, cleanup=True)
