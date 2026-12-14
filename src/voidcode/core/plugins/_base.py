"""Shared state and core-facing accessors for one in-process plugin generation.

`PluginRuntime.__init__` initializes this state; the private capability mixins
inherit these declarations so every concern is checked against one contract.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jsonschema.protocols import Validator

if TYPE_CHECKING:
    from voidcode.sdk.commands import Command, CommandDescriptor
    from voidcode.sdk.hooks import (
        ContextContribution,
        ContextOverflowContext,
        DynamicContextSegment,
        ObservedFactKind,
        PluginFact,
        PostToolDecision,
        PreToolDecision,
        RunLifecycle,
        ToolIntent,
        ToolOutcome,
        ToolPolicyDecision,
        ToolPolicyIntent,
        TurnGuardDecision,
    )
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.plugin import Plugin, PluginQueryCaller
    from voidcode.sdk.provider import ProviderAbortSignal, TurnProvider
    from voidcode.sdk.resources import ResourceReader
    from voidcode.sdk.services import (
        CancelSubtreeReceipt,
        ChildOutcome,
        ChildSendReceipt,
        ChildSessionSnapshot,
        DescendantNode,
        ParentSendReceipt,
        PluginBudget,
        PluginServices,
        SessionUsageReport,
        StructuredModelResult,
    )
    from voidcode.sdk.tools import ToolEffect, ToolSource
    from voidcode.sdk.trace import SessionTraceReport
    from voidcode.sdk.views import PluginView

    from ..artifacts import ArtifactStore
    from ..child_contracts import ChildCompletionReceipt, ChildSpawnRequest, ChildWaitDelivery
    from ..processes import ProcessHost, ProcessRegistry
    from ..sandbox import SandboxBackend
    from ..storage.store import ContinuationRecord, SqliteStore
    from ._contracts import CatalogSnapshot, EffectiveTool, LeaseContext

RESERVED_COMMAND_NAMES: frozenset[str] = frozenset(
    {"run", "resume", "show", "reload", "cancel", "close", "init", "help", "status", "sessions", "catalog"}
)
RESERVED_COMMAND_PREFIXES: tuple[str, ...] = ("core.", "voidcode.")
#: Names the core itself registers, which a plugin can never shadow.
RESERVED_TOOL_NAMES: frozenset[str] = frozenset({"reload"})
#: One plugin query answer stays a small JSON object: it is a read convenience, never a transport.
MAX_QUERY_RESULT_BYTES: Final[int] = 256 * 1024


@dataclass(frozen=True, slots=True)
class PreToolHookEntry:
    callback: Callable[[ToolIntent, ToolContext, PluginServices], PreToolDecision]
    match: tuple[str, ...]
    mutating: bool
    owner: str
    effects: frozenset[ToolEffect] | None


@dataclass(frozen=True, slots=True)
class PostToolHookEntry:
    callback: Callable[[ToolOutcome, ToolContext, PluginServices], PostToolDecision]
    match: tuple[str, ...]
    mutating: bool
    owner: str
    effects: frozenset[ToolEffect] | None


@dataclass(frozen=True, slots=True)
class ToolPolicyEntry:
    callback: Callable[[ToolPolicyIntent, ToolContext, PluginServices], ToolPolicyDecision]
    match: tuple[str, ...]
    effects: frozenset[ToolEffect] | None
    owner: str


@dataclass(frozen=True, slots=True)
class ObserverEntry:
    callback: Callable[[PluginFact, ToolContext, PluginServices], None]
    kinds: tuple[ObservedFactKind, ...]
    owner: str


class PluginRuntimeState:
    """Declarations for the runtime fields plus the narrow core-facing accessors."""

    workspace: Path
    revision_id: str
    process_host: ProcessHost
    processes: ProcessRegistry
    sandbox_backend: SandboxBackend | None
    usage_callback: Callable[[str, int, int | None], SessionUsageReport] | None
    budget_callback: Callable[[str, str], PluginBudget | None] | None
    spawn_child_callback: Callable[[ChildSpawnRequest], str] | None
    find_child_callback: Callable[[str, str, str], str | None] | None
    join_child_callback: Callable[[str, str, float], ChildOutcome] | None
    wait_children_callback: Callable[[str, str, tuple[str, ...], Callable[[], bool]], tuple[ChildWaitDelivery, ...]] | None
    acknowledge_child_completion_callback: Callable[[str, str, str, str], ChildCompletionReceipt | None] | None
    send_child_callback: Callable[[str, str, str, str, bool, Callable[[], bool]], ChildSendReceipt] | None
    send_parent_callback: Callable[[str, str, bool, bool, Callable[[], bool]], ParentSendReceipt] | None
    cancel_child_callback: Callable[[str, str, str], bool] | None
    list_descendants_callback: Callable[[str], tuple[DescendantNode, ...]] | None
    read_child_snapshot_callback: Callable[[str, str], ChildSessionSnapshot | None] | None
    cancel_subtree_callback: Callable[[str, str, str | None, str], CancelSubtreeReceipt] | None
    cancel_background_action_callback: Callable[[str, str, str, str], bool] | None
    model_query_callback: Callable[[str, str, str | None, int | None, bool, str | None, ProviderAbortSignal | None], str] | None
    model_query_structured_callback: (
        Callable[[str, str, Mapping[str, object], str | None, int | None, bool, str | None, ProviderAbortSignal | None], StructuredModelResult] | None
    )
    progress_callback: Callable[[LeaseContext, Mapping[str, object]], None] | None
    catalog_callback: Callable[[LeaseContext], CatalogSnapshot] | None
    trace_callback: Callable[[str, int, int | None, bool], SessionTraceReport] | None
    session_read_only_callback: Callable[[str], bool] | None
    validate_model_callback: Callable[[str], tuple[str, str]] | None
    background_action_notify_callback: Callable[[], None] | None
    background_claim_live_callback: Callable[[ContinuationRecord], bool] | None

    _store: SqliteStore | None
    _artifacts: ArtifactStore | None
    _namespace: str
    _modules: list[str]
    _lease_lock: threading.Lock
    _active_leases: dict[str, LeaseContext]
    _claimed_services: dict[str, set[tuple[str, str]]]
    _cancel_events: dict[str, threading.Event]
    _closed: bool

    _tools: dict[str, EffectiveTool]
    _tool_sources: dict[str, ToolSource]
    _providers: dict[str, tuple[TurnProvider, str]]
    _commands: dict[str, tuple[Command, str]]
    _views: dict[str, tuple[PluginView, str]]
    _context_callbacks: dict[str, Callable[[ToolContext, PluginServices], ContextContribution | None]]
    _context_transform_callbacks: dict[
        str, Callable[[tuple[DynamicContextSegment, ...], ToolContext, PluginServices], tuple[DynamicContextSegment, ...] | None]
    ]
    _context_overflow_callbacks: dict[str, Callable[[ContextOverflowContext, ToolContext, PluginServices], bool]]
    _before_turn_callbacks: dict[str, Callable[[ToolContext, PluginServices], TurnGuardDecision]]
    _post_tool_hooks: list[PostToolHookEntry]
    _pre_tool_hooks: list[PreToolHookEntry]
    _tool_policy: ToolPolicyEntry | None
    _lifecycle_hooks: dict[tuple[str, str], Callable[[RunLifecycle, ToolContext, PluginServices], str | None]]
    _observers: list[ObserverEntry]
    _queries: dict[str, tuple[Callable[[Mapping[str, object], PluginQueryCaller], Mapping[str, object] | None], str]]
    _resource_readers: dict[str, tuple[ResourceReader, str]]
    _plugins: dict[str, Plugin]

    _provider_names: tuple[str, ...]
    _command_descs: tuple[CommandDescriptor, ...]
    _command_map: dict[str, CommandDescriptor]
    _command_map_view: Mapping[str, CommandDescriptor]
    _command_validators: dict[str, Validator | None]
    _command_prep_validators: dict[str, Validator | None]
    _view_names: tuple[str, ...]
    _view_owners: dict[str, str]
    _observer_owners: dict[ObservedFactKind, tuple[str, ...]]

    @property
    def store(self) -> SqliteStore | None:
        return self._store

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def lease_lock(self) -> threading.Lock:
        return self._lease_lock

    def require_store(self) -> SqliteStore:
        if self._store is None:
            raise RuntimeError("Store not attached to PluginRuntime")
        return self._store

    def require_artifacts(self) -> ArtifactStore:
        if self._artifacts is None:
            raise RuntimeError("artifact store is not attached to this runtime")
        return self._artifacts
