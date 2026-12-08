"""Lifecycle transforms for disabling or forking the subagents plugin."""

from __future__ import annotations

from collections.abc import Mapping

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
