"""Lifecycle transforms for disabling or forking the subagents plugin."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.sdk.plugin import SessionForkContext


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
) -> None:
    """Drop pre-rewind delegation state so forked sessions never inherit old-branch children."""
    _ = (state, fork_context)
    return None
