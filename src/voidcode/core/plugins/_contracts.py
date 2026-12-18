"""Public invocation contracts shared by the plugin runtime and its callers."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import jsonschema
from jsonschema.protocols import Validator
from referencing import Registry

from voidcode.sdk._ask_validation import SuspendAsk
from voidcode.sdk._schema_cache import check_draft202012_schema
from voidcode.sdk.codec import encode_tool_definition
from voidcode.sdk.commands import CommandDescriptor, CommandResult
from voidcode.sdk.foreground import SuspendComposition
from voidcode.sdk.json_values import json_wire_object, own_json_object
from voidcode.sdk.plugin import StateScope
from voidcode.sdk.provider import (
    ProviderAbortSignal,
)
from voidcode.sdk.services import (
    ChildPublicationDraft,
    PluginBudget,
)
from voidcode.sdk.services._read_protocols import HookCatalogEntry, ObserverCatalogEntry
from voidcode.sdk.tools import (
    Change,
    PydanticTool,
    Tool,
    ToolDefinition,
    ToolResult,
)
from voidcode.sdk.views import ViewCatalogEntry

from ..storage.store import (
    EventDraft,
    ObserverReceiptRecord,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    canonical_json,
)


@dataclass(frozen=True, slots=True)
class PluginSource:
    """One configured plugin a generation loads: its root and factory config."""

    root: Path
    plugin_id: str
    config: Mapping[str, object] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.root, Path):
            object.__setattr__(self, "root", Path(self.root))
        if not isinstance(self.plugin_id, str) or not self.plugin_id:
            raise ValueError("plugin source requires a non-empty plugin id")
        object.__setattr__(self, "config", own_json_object(self.config))


@dataclass
class LeaseStaging:
    """Per-invocation scratch work, frozen together and committed as one atomic unit."""

    state: dict[tuple[StateScope, str], StagedStateUpdate] = field(default_factory=dict)
    events: list[EventDraft] = field(default_factory=list)
    continuations: list[StagedContinuationDraft] = field(default_factory=list)
    cancellations: list[StagedCancellation] = field(default_factory=list)
    observer_receipts: list[ObserverReceiptRecord] = field(default_factory=list)
    budget: PluginBudget | None | Literal["clear"] = None
    observations: list[Change] = field(default_factory=list)
    reports_complete: bool | None = None
    child_publication: ChildPublicationDraft | None = None
    #: Dedicated suspend-intent slot, never an EventDraft, so it is uncommittable by
    #: construction. Set by the suspend services immediately before raising SuspendPark;
    #: a normal return with this set is a swallowed suspension and fails visibly.
    suspend: SuspendAsk | SuspendComposition | None = None
    op_counter: int = 0

    def freeze(self) -> FrozenStaged:
        """Freeze all staged side effects and observations into one immutable snapshot."""
        return FrozenStaged(
            state=tuple(self.state.values()),
            events=tuple(self.events),
            continuations=tuple(self.continuations),
            cancellations=tuple(self.cancellations),
            observer_receipts=tuple(self.observer_receipts),
            budget=self.budget,
            observations=tuple(self.observations) if self.observations or self.reports_complete else None,
        )


@dataclass(frozen=True, slots=True)
class LeaseIdentity:
    """The immutable authority one invocation runs under."""

    token: str
    owner: str
    session_id: str
    workspace: Path
    run_id: str
    revision_id: str
    invocation_id: str
    readonly: bool
    root_action_id: str | None = None
    initial_root_budget: int | None = None
    origin_visible_tools: tuple[str, ...] | None = None
    origin_readonly: bool | None = None
    foreground_composition_id: str | None = None
    progress_invocation_id: str | None = None
    progress_run_id: str | None = None
    actor: str = "model"
    #: Hook leases cannot start nested work.
    hook: bool = False
    #: The lease may stage internal session work (state, events, budget, continuations).
    internal_work: bool = False
    invocation_depth: int = 0
    #: True only for tool-callback leases opened by PluginRuntime.invoke; suspension
    #: services refuse every other lease (hooks, commands, views, background drivers).
    tool_callback: bool = False

    @property
    def internal_restricted(self) -> bool:
        """Whether this lease refuses internal session work."""
        return self.readonly and not self.internal_work


@dataclass(slots=True)
class LeaseCatalog:
    """An invocation and its reader leases share one lazy view of the batch."""

    bindings: Mapping[str, EffectiveTool] | None = None
    snapshot: CatalogSnapshot | None = None


@dataclass
class LeaseContext:
    identity: LeaseIdentity
    staging: LeaseStaging = field(default_factory=LeaseStaging)
    catalog: LeaseCatalog = field(default_factory=LeaseCatalog)
    revoked: bool = False
    abort_signal: ProviderAbortSignal | None = None
    #: Unregister handle for the abort-signal cancel mirror, cleared at revoke.
    cancel_subscription: Callable[[], None] | None = None
    opened_thread_id: int = field(default_factory=threading.get_ident, init=False, repr=False)


@dataclass(frozen=True, slots=True)
class EffectiveTool:
    """One provider-visible tool bound to its exact runtime target for a dispatch."""

    definition: ToolDefinition
    tool: Tool | None
    owner: str
    target_id: str
    digest: str = field(init=False)
    definition_characters: int = field(init=False)
    validator: Validator | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        definition = self.definition
        schema = json_wire_object(definition.input_schema)
        if isinstance(self.tool, PydanticTool) and schema != json_wire_object(self.tool.argument_schema()):
            raise ValueError(f"Plugin {self.owner} tool {definition.name} argument schema must match its Pydantic declaration")
        output = json_wire_object(definition.output_schema) if definition.output_schema else None
        for kind, value in (("input", schema), ("output", output)):
            if value:
                try:
                    check_draft202012_schema(value)
                except jsonschema.SchemaError as exc:
                    raise ValueError(f"Plugin {self.owner} tool {definition.name} has an invalid {kind} schema: {exc.message}") from exc
        validator = jsonschema.Draft202012Validator(schema, registry=Registry()) if schema else None
        encoded = encode_tool_definition(definition)
        payload = {"owner": self.owner, "target_id": self.target_id, "definition": encoded}
        object.__setattr__(self, "definition_characters", len(canonical_json(encoded)))
        object.__setattr__(self, "validator", validator)
        object.__setattr__(self, "digest", hashlib.sha256(canonical_json(payload).encode()).hexdigest())


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Bindings for authorization and their visible subset for discovery."""

    bindings: Mapping[str, EffectiveTool]
    visible: Mapping[str, EffectiveTool]
    commands: tuple[CommandDescriptor, ...]
    providers: tuple[str, ...]
    views: tuple[ViewCatalogEntry, ...]
    queries: tuple[str, ...]
    observers: tuple[ObserverCatalogEntry, ...]
    hooks: tuple[HookCatalogEntry, ...]

    def tool_schema_characters(self, tools: tuple[ToolDefinition, ...]) -> int:
        """Count full definitions at admission and measure deferred stubs as advertised."""
        total = 0
        for tool in tools:
            binding = self.visible[tool.name]
            total += binding.definition_characters if tool is binding.definition else len(canonical_json(encode_tool_definition(tool)))
        return total

    @property
    def digest(self) -> str:
        payload = [{"name": name, "digest": tool.digest} for name, tool in self.visible.items()]
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class FrozenStaged:
    """One invocation lease's frozen staged work."""

    state: tuple[StagedStateUpdate, ...] = ()
    events: tuple[EventDraft, ...] = ()
    continuations: tuple[StagedContinuationDraft, ...] = ()
    cancellations: tuple[StagedCancellation, ...] = ()
    observer_receipts: tuple[ObserverReceiptRecord, ...] = ()
    budget: PluginBudget | None | Literal["clear"] = None
    #: None means no reliable report. An empty tuple means the supervisor observed no host changes.
    observations: tuple[Change, ...] | None = None

    def budget_updates(self, *, default_owner: str) -> tuple[StagedBudgetUpdate, ...]:
        """Translate staged clear/set budget mutations into durable update drafts."""
        if self.budget == "clear":
            return (StagedBudgetUpdate(owner=default_owner, action="clear"),)
        if isinstance(self.budget, PluginBudget):
            return (StagedBudgetUpdate(owner=self.budget.owner, action="set", budget=self.budget),)
        return ()

    def observations_only(self) -> FrozenStaged:
        """Keep only supervisor filesystem observations (world truth that survives throws/cancels)."""
        return FrozenStaged(observations=self.observations) if self.observations is not None else EMPTY_STAGED

    def events_and_observations_only(self) -> FrozenStaged:
        """Keep only audit events and supervisor observations (for preserve_cancelled_result commands)."""
        if not self.events and self.observations is None:
            return EMPTY_STAGED
        return FrozenStaged(events=self.events, observations=self.observations)


EMPTY_STAGED = FrozenStaged()


@dataclass(frozen=True, slots=True)
class ToolInvocationOutcome:
    result: ToolResult
    staged: FrozenStaged = EMPTY_STAGED
    child_publication: ChildPublicationDraft | None = None


class ToolSuspension(BaseException):
    """A tool callback suspended with frozen staged work for the engine to park.

    Raised only by PluginRuntime.invoke's SuspendPark clause, caught only by the
    engine's park-commit site. Carries the suspend intent plus the frozen staged
    outcome; the invoke boundary never writes the store.
    """

    def __init__(self, park: SuspendAsk | SuspendComposition, staged: FrozenStaged) -> None:
        super().__init__(str(park))
        self.park = park
        self.staged = staged


@dataclass(frozen=True, slots=True)
class CommandInvocationOutcome:
    result: CommandResult
    staged: FrozenStaged = EMPTY_STAGED
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class CallbackChanges:
    staged_state: tuple[StagedStateUpdate, ...] = ()
    staged_events: tuple[EventDraft, ...] = ()
    staged_continuations: tuple[StagedContinuationDraft, ...] = ()
    staged_cancellations: tuple[StagedCancellation, ...] = ()
    staged_budgets: tuple[StagedBudgetUpdate, ...] = ()
    errors: tuple[dict[str, str], ...] = ()
