"""Scoped service Protocols implemented by the runtime and consumed by plugins.

Facet definitions live in :mod:`_state_protocols`, :mod:`_read_protocols`, and
:mod:`_exec_protocols`; this module preserves the complete ``protocols`` surface
and defines the composed :class:`PluginServices` union.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ._exec_protocols import ProcessServices, SuspendServices
from ._read_protocols import (
    ArtifactServices,
    BudgetServices,
    ConfigPluginEntry,
    ConfigSummary,
    HistoryPageView,
    HistoryServices,
    HookCatalogEntry,
    ObserverCatalogEntry,
    ToolServices,
)
from ._state_protocols import (
    BackgroundContext,
    ChildServices,
    ScheduledWorkServices,
    StateServices,
    ToolSourceServices,
)

__all__ = [
    "ArtifactServices",
    "BackgroundContext",
    "BudgetServices",
    "ChildServices",
    "ConfigPluginEntry",
    "ConfigSummary",
    "HistoryPageView",
    "HistoryServices",
    "HookCatalogEntry",
    "ObserverCatalogEntry",
    "PluginServices",
    "ProcessServices",
    "ScheduledWorkServices",
    "StateServices",
    "SuspendServices",
    "ToolServices",
    "ToolSourceServices",
]


@runtime_checkable
class PluginServices(
    StateServices,
    ChildServices,
    HistoryServices,
    BudgetServices,
    ProcessServices,
    ArtifactServices,
    ToolServices,
    ScheduledWorkServices,
    SuspendServices,
    Protocol,
):
    """The full scoped-services union available to a plugin handler during lease callback.

    Plugins depend on facets; only the runtime implements this composition.
    """

    ...
