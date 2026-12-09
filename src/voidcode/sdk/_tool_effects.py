"""Declared tool effects and their shared governance classifications."""

from __future__ import annotations

from collections.abc import Collection
from enum import StrEnum


class ToolEffect(StrEnum):
    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"
    NETWORK = "network"
    SPAWN = "spawn"
    SESSION = "session"


EXTERNAL_MUTATION_EFFECTS = frozenset({ToolEffect.WRITE, ToolEffect.EXECUTE, ToolEffect.SPAWN})
#: Effects a restrictive (read-only) stance refuses. SPAWN is not here: delegation creates no
#: privilege by itself because a restricted owner may only spawn a child that inherits the
#: restriction (the core enforces the child's stance at the spawn service).
RESTRICTED_DENIAL_EFFECTS = frozenset({ToolEffect.WRITE, ToolEffect.EXECUTE})
_MUTATING_OR_STATE_EFFECTS = EXTERNAL_MUTATION_EFFECTS | {ToolEffect.SESSION}


def has_external_mutations(effects: frozenset[ToolEffect]) -> bool:
    return not effects.isdisjoint(EXTERNAL_MUTATION_EFFECTS)


def denied_under_restriction(effects: frozenset[ToolEffect]) -> bool:
    """Whether a read-only stance refuses this declared effect set."""
    return not effects.isdisjoint(RESTRICTED_DENIAL_EFFECTS)


def is_read_tier(effects: frozenset[ToolEffect]) -> bool:
    """Declared external read scope, independent of execution/resource effects."""
    if not effects or ToolEffect.WRITE in effects or ToolEffect.SESSION in effects:
        return False
    return ToolEffect.READ in effects or not has_external_mutations(effects)


def is_read_only_network_query(effects: Collection[ToolEffect]) -> bool:
    """Whether declared ``NETWORK`` usage is strictly paired with ``READ`` and free of mutations/state changes."""
    return _is_read_only_network(frozenset(effects))


def _is_read_only_network(effects: frozenset[str]) -> bool:
    return ToolEffect.NETWORK in effects and ToolEffect.READ in effects and effects.isdisjoint(_MUTATING_OR_STATE_EFFECTS)


def classify_external_tool_effects(
    effect_names: Collection[str],
    *,
    has_non_write_changes: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Partition committed tool effects into ``(irreversible_effects, read_only_network_effects)``."""
    names = frozenset(effect_names)
    irreversible: set[str] = set()
    read_network: tuple[str, ...] = ()
    if ToolEffect.EXECUTE.value in names:
        irreversible.add(ToolEffect.EXECUTE.value)
    if ToolEffect.NETWORK.value in names:
        if _is_read_only_network(names):
            read_network = ("network_read",)
        else:
            irreversible.add(ToolEffect.NETWORK.value)
    if has_non_write_changes and ToolEffect.WRITE.value not in names:
        irreversible.add("workspace_merge")
    return tuple(sorted(irreversible)), read_network
