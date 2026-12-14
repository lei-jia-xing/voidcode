"""Offline state maintenance, usage inspection, garbage collection, and branch pruning."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .prune_plan import inspect_prune_plan as inspect_prune_plan
    from .prune_plan import read_prune_plan as read_prune_plan
    from .pruning import DatabaseCompaction as DatabaseCompaction
    from .pruning import PruneBlocked as PruneBlocked
    from .pruning import PruneReceipt as PruneReceipt
    from .pruning import compact_state_database as compact_state_database
    from .pruning import prune_branch as prune_branch
    from .pruning import prune_state_branch as prune_state_branch
    from .state_gc import collect_state_garbage as collect_state_garbage
    from .state_gc import retained_state_files as retained_state_files
    from .state_usage import ArtifactMentions as ArtifactMentions
    from .state_usage import FileUsage as FileUsage
    from .state_usage import StateUsage as StateUsage
    from .state_usage import inspect_state_usage as inspect_state_usage

_EXPORTS: dict[str, str] = {
    "ArtifactMentions": "state_usage",
    "DatabaseCompaction": "pruning",
    "FileUsage": "state_usage",
    "PruneBlocked": "pruning",
    "PruneReceipt": "pruning",
    "StateUsage": "state_usage",
    "collect_state_garbage": "state_gc",
    "compact_state_database": "pruning",
    "inspect_prune_plan": "prune_plan",
    "inspect_state_usage": "state_usage",
    "prune_branch": "pruning",
    "prune_state_branch": "pruning",
    "read_prune_plan": "prune_plan",
    "retained_state_files": "state_gc",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> object:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module_name}", __name__), name)
    globals()[name] = value
    return value
