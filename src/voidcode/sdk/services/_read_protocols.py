"""History, tool dispatch, artifact/resource, and budget service Protocols."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .artifacts import ArtifactPageReader, ArtifactReference, ToolInvocationReceipt
from .budgets import PluginBudget, SessionUsageReport
from .common import PAGE_BYTES
from .model_query import StructuredModelResult
from .projections import EventView, SessionInfo

if TYPE_CHECKING:
    from ..commands import CommandDescriptor
    from ..hooks import FactPage
    from ..resources import (
        ResourceEnumPage,
        ResourceEnumRequest,
        ResourcePage,
        ResourceReadRequest,
        ResourceSchemeCaps,
        ResourceSearchPage,
        ResourceSearchRequest,
    )
    from ..tools import ToolDefinition, ToolVisibility
    from ..trace import SessionTraceReport
    from ..transcript import ContextHistory, TranscriptEntry, TranscriptPage
    from ..views import ViewCatalogEntry


class HistoryPageView(Protocol):
    """Structural view of the core history page for SDK signatures.

    The SDK cannot import core (see test_sdk_direction); ``core.history_renderer``
    owns the HistoryPage dataclass and satisfies this shape. Sync is checker-
    enforced: FakeServices subclasses PluginServices, so ty verifies the
    dataclass against this protocol on every override.
    """

    @property
    def text(self) -> str: ...

    @property
    def next_after_sequence(self) -> int: ...

    @property
    def next_offset(self) -> int: ...

    @property
    def truncated(self) -> bool: ...


@runtime_checkable
class HistoryServices(Protocol):
    """Committed-history reads: facts, events, transcripts, sessions and descendants."""

    def read_facts(self, *, after_sequence: int = 0, limit: int = 100) -> FactPage:
        """Read typed committed facts using the same decoder as live observers.

        Limits count source events (1..200). Advance next_sequence even for empty
        pages; has_more, not the fact count, determines whether to continue.
        Recorded facts must satisfy the current contract; incomplete records raise.
        """
        ...

    def read_context_history(self, *, after_sequence: int = 0, limit: int = 600) -> ContextHistory:
        """Read one page of the certified source prefix (1..2000 records) for compaction.

        ``after_sequence`` is exclusive: the page starts at the first source record after
        it. Pages preserve event order and whole records; every ``safe_boundary`` certifies
        the prefix from the session's first source record through that sequence, never a
        page suffix. ``reached_end`` means the page reaches the session's current last
        record. Advance with the last record's sequence; an empty page that is not at the
        end is a contract violation. The core revalidates any declared projection
        independently when it is submitted.
        """
        ...

    def read_transcript(self, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        """Read committed conversation records, scoped to the calling session.

        ``limit`` bounds source events (1..200). The page has a soft 64 KiB
        source-payload budget: an oversized first record is returned whole on
        its own so every message remains reachable. Advance the source cursor
        even on empty pages. This does not apply the current window projection.
        """
        ...

    def trace(self, *, since_sequence: int = 0, until_sequence: int | None = None, include_children: bool = True) -> SessionTraceReport:
        """Project this session's committed events into a hierarchical span tree.

        The same projection the client trace surface renders: usage facts, tool
        invocations, and child-run spans with truncation accounting. Scoped to
        the calling session; ``include_children`` folds delegated descendants in.
        """
        ...

    def latest_event(self, event_type: str, run_id: str | None = None) -> TranscriptEntry | None:
        """Newest decoded conversation record of one event type in the calling session.

        A reverse lookup for callers that need the latest record of a kind without
        paging the whole transcript. Returns None when the session has no such
        event; a stored payload that no longer decodes fails loudly like any read.
        """
        ...

    def read_events(
        self,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        include_payload: bool = True,
    ) -> tuple[EventView, ...]:
        """Read this session's committed events, bounded in count and payload size."""
        ...

    def session_info(self) -> SessionInfo:
        """Facts about the bound session: status, run, revision, lineage, approval, chain budget.

        One row read of this session's own record; the chain budget it reports is the caller's
        root chain, which is what bounds delegation and nested invocation.
        """
        ...

    def read_child_history(
        self,
        child_session_id: str,
        *,
        after_sequence: int = 0,
        offset: int = 0,
        limit: int = 100,
    ) -> HistoryPageView:
        """Render one bounded Markdown transcript page for an owned child session."""
        ...

    def read_session_history(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        offset: int = 0,
        limit: int = 100,
        page_bytes: int = PAGE_BYTES,
    ) -> HistoryPageView:
        """Render one bounded Markdown transcript page for the bound session or an owned descendant.

        ``page_bytes`` bounds the rendered text (1..40960); callers needing a
        smaller presentation page pass a smaller budget and follow the returned
        cursor. The default preserves the existing 40 KiB page.
        """
        ...


@dataclass(frozen=True, slots=True)
class ObserverCatalogEntry:
    """One plugin's admitted fact subscriptions: owner plus the fact kinds it observes."""

    owner: str
    kinds: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class HookCatalogEntry:
    """One plugin's admitted hook surfaces (pre_tool, post_tool, tool_policy, context, lifecycle)."""

    owner: str
    hooks: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConfigPluginEntry:
    """One admitted plugin source in the effective execution configuration."""

    id: str
    root: str


@dataclass(frozen=True, slots=True)
class ConfigSummary:
    """The revision's effective execution configuration, secrets excluded by construction.

    Prepared by the core from its neutral execution config and admission: model target,
    reasoning effort, policy, spawn quota, and admitted plugin sources. Provider
    credentials and product-layer settings (sandbox, TUI) are not execution
    configuration and never appear here.
    """

    model: str | None
    reasoning_effort: str | None
    approval_mode: str
    read_only: bool
    max_root_children: int
    plugins: tuple[ConfigPluginEntry, ...]


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """One session's admitted catalog as bound for a lease: every admitted tool with the
    visible subset marked, plus the admitted commands, provider ids, views, and query names.

    Assembled by the core at callback time from the active revision's snapshot and the
    session's visibility predicate — the same source ``tool_definition`` answers from.
    Internal plumbing type for the catalog services below, not a plugin-facing DTO.
    """

    tools: tuple[ToolDefinition, ...]
    visible_tools: tuple[str, ...]
    commands: tuple[CommandDescriptor, ...]
    providers: tuple[str, ...]
    views: tuple[ViewCatalogEntry, ...]
    queries: tuple[str, ...]
    #: ``(tool name, owner plugin id)`` for every static/native tool above; ``"core"`` for
    #: reserved native tools. Dynamically contributed tools are not in this snapshot.
    tool_owners: tuple[tuple[str, str], ...] = ()
    observers: tuple[ObserverCatalogEntry, ...] = ()
    hooks: tuple[HookCatalogEntry, ...] = ()


@runtime_checkable
class ToolServices(Protocol):
    """Capability invocation and discovery: tools, plugin queries and model turns."""

    def tool_definition(self, name: str) -> ToolDefinition | None:
        """The definition of ``name`` from the active revision's dispatch snapshot, with this
        session's visibility applied.

        Answered by the core, never copied: it is the same snapshot and the same predicate
        dispatch advertises with, so the reserved core surface, the session's profile scope, and
        the effective read-only stance are all honored without a second catalog. ``None`` covers
        both an unknown name and a name this session may not see.
        """
        ...

    def tool_definition_status(self, name: str) -> ToolVisibility:
        """Classify ``name`` for this session without ambiguity: ``"visible"`` (admitted and
        visible — ``tool_definition`` answers it), ``"invisible"`` (admitted but hidden by this
        session's profile scope or effective read-only stance), or ``"unknown"`` (not admitted
        in the active revision at all). Same predicate as ``tool_definition``; the reason the
        status is invisible is deliberately not exposed.
        """
        ...

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        """Every admitted tool definition visible to this session, in catalog order.

        The model-facing set (profile scope and read-only stance applied), but with real
        definitions — deferred tools appear in full here, not as model-facing stubs.
        """
        ...

    def tool_owner(self, name: str) -> str | None:
        """The plugin id that admitted ``name`` (``"core"`` for reserved native tools).

        Covers the static/native catalog only: ``None`` for unknown names and for
        dynamically contributed tools, whose ownership is a dispatch-time binding fact.
        Identity metadata only — it does not imply the tool is visible to this session;
        use ``tool_definition_status`` for standing.
        """
        ...

    def config_summary(self) -> ConfigSummary:
        """The active revision's effective execution configuration (secrets excluded)."""
        ...

    def list_observers(self) -> tuple[ObserverCatalogEntry, ...]:
        """Every admitted fact subscription in this generation, by owner.

        Generation-static: subscriptions freeze at admission, so this enumeration is a
        read-only mirror — there is no dynamic subscribe/unsubscribe surface.
        """
        ...

    def list_hooks(self) -> tuple[HookCatalogEntry, ...]:
        """Every admitted hook declaration in this generation, by owner.

        Covers pre_tool / post_tool gates, context and context-transform callbacks,
        and session lifecycle hooks. Generation-static, like ``list_observers``.
        """
        ...

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        """Every admitted command (reserved core commands included), in catalog order."""
        ...

    def list_providers(self) -> tuple[str, ...]:
        """Provider ids admitted in the active revision, in registration order."""
        ...

    def list_views(self) -> tuple[ViewCatalogEntry, ...]:
        """Every admitted view's catalog identity (name + owner), without rendering any."""
        ...

    def list_queries(self) -> tuple[str, ...]:
        """Names of read-only plugin queries admitted in the active revision."""
        ...

    def request_activation(self, reason: str = "") -> None:
        """Stage a capability activation from inside this invocation.

        The live ``voidcode.toml`` is re-admitted as a new generation at the next
        safe turn boundary (the same staged path as the reserved ``reload`` tool):
        nothing changes mid-batch, the switch is one atomic generation swap, and
        refusals are recorded durably like any activation refusal. This is the
        self-bootstrap seam: write new plugin sources first, then request.

        Refused visibly when the calling lease is a hook lease or read-only, when
        ``reason`` exceeds the reserved-tool bound (500 chars), or when this core
        was opened without reload capability. The calling tool's own governance
        still applies; staging is not an approval bypass for the work itself.
        """
        ...

    def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
        """Ask the runtime for a named query another admitted plugin answers.

        Queries are runtime-local, read-only conveniences between trusted plugins (see
        ``PluginQuery``): the answering handler runs in this runtime process, receives the caller's
        lease-provided session and workspace, and returns one bounded JSON object or ``None`` for
        "no answer". No core governance is involved, so a query answers questions, never
        performs work. A name nobody answers raises ``QueryUnavailable``; every other failure
        (handler bug, malformed shape, oversized answer) raises visibly and is never confused
        with "unavailable".
        """
        ...

    def invoke_tool(
        self,
        name: str,
        arguments: Mapping[str, object] | None = None,
        *,
        expected_revision: str,
    ) -> ToolInvocationReceipt:
        """Stage an invocation of another tool through the session's admission pipeline."""
        ...

    def model_query(self, prompt: str, *, model: str | None = None, max_output_tokens: int | None = None, include_context: bool = False) -> str:
        """One tool-free provider turn; optionally read the current context without extending it.

        The provider's actual usage is charged once to this session's usage report
        and any active owner budget. An exhausted budget refuses the call before
        dispatch, missing usage stays unknown, and a usage fact that cannot be
        recorded fails the call. The invoking lease's abort signal cancels the
        provider request; a cancelled turn raises ``ModelQueryCancelled`` and never
        returns an answer. Typed failures also cover ``ModelQueryBudgetExhausted``,
        ``ModelQueryContextFailed``, ``ModelQueryUnavailable``,
        ``ModelQueryModelUnavailable``, ``ModelQueryPromptTooLong``, and
        ``ModelQueryToolCalls``; callers classify by type, never message text.
        """
        ...

    def model_query_structured(
        self,
        prompt: str,
        *,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
    ) -> StructuredModelResult:
        """One tool-free provider turn parsed and validated against ``result_schema``.

        Same governance, budget, usage, and cancellation as ``model_query``: the call
        enters the same dispatch path and usage accounting. ``result_schema`` is a
        JSON Schema (Draft 2020-12) describing one JSON object; the returned
        ``StructuredModelResult`` carries either validated ``data`` or a callable
        ``parse_error`` — never silent success. Cancellation, budget exhaustion,
        and provider errors propagate as exceptions, exactly as ``model_query``.
        """
        ...


@runtime_checkable
class ArtifactServices(ArtifactPageReader, Protocol):
    """Artifacts and scheme resources: spill/read content-addressed blobs and dispatch registered readers."""

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        """Return explicitly declared capabilities in stable scheme order; undeclared readers are omitted."""
        ...

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        """Dispatch one ``scheme://`` URI to its registering provider's reader.

        Runs synchronously inside this invocation under a provider-owner,
        read-only sub-lease (caller's session/workspace/revision). Returns
        ``None`` when the provider knows no such resource. An unregistered
        scheme raises ``ResourceUnavailable``; declared paging restrictions
        raise ``ResourceUnsupported``; malformed pages raise
        ``ResourceContractError``. Handler bugs and backend failures raise
        visibly and are never confused with "unavailable" or ``None``.
        """
        ...

    def enumerate_resource(self, request: ResourceEnumRequest) -> ResourceEnumPage | None:
        """Enumerate one caller-scoped resource URI using its declared reader capability.

        Returns ``None`` when the requested scope does not exist; an empty page
        means the scope exists but has no members. Unknown schemes raise
        ``ResourceUnavailable``, known schemes without enumeration raise
        ``ResourceUnsupported``, and malformed pages raise
        ``ResourceContractError``. Reader failures propagate unchanged.
        """
        ...

    def search_resource(self, request: ResourceSearchRequest) -> ResourceSearchPage | None:
        """Search one caller-scoped resource URI using its declared reader capability.

        Returns ``None`` when the requested scope does not exist; an empty page
        means the scope exists but has no matches. Unknown schemes raise
        ``ResourceUnavailable``, known schemes without search raise
        ``ResourceUnsupported``, and malformed pages raise
        ``ResourceContractError``. Reader failures propagate unchanged.
        """
        ...

    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        """Store bytes under their own content address and return the reference to them.

        The artifact exists (immutably) before any fact that references it commits, so a result
        carrying a reference can never point at missing bytes. Spilling touches only the core's
        own store: a read-only lease may spill output it could not otherwise carry, a hook lease
        (an observer) may not.
        """
        ...

    def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
        """Store a byte stream atomically under its digest.

        The host validates each chunk, enforces its artifact-store bound while writing, and
        discards an incomplete spill on cancellation, revocation, or producer failure. No
        reference is returned until all chunks have been durably published.
        """
        ...


@runtime_checkable
class BudgetServices(Protocol):
    """Metering and owner budgets: usage reports and budget constraints."""

    def get_usage(self, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        """Fetch truthful aggregate token usage and elapsed time, windowed by dispatch sequence."""
        ...

    def get_budget(self) -> PluginBudget | None:
        """Fetch active budget limits for the bound owner."""
        ...

    def set_budget(
        self,
        *,
        since_sequence: int,
        max_input_tokens: int | None = None,
        max_output_tokens: int | None = None,
        max_total_tokens: int | None = None,
        max_cost_usd: float | None = None,
        max_elapsed_seconds: float | None = None,
    ) -> None:
        """Stage an owner-scoped budget constraint bound to this session and owner from baseline."""
        ...

    def clear_budget(self) -> None:
        """Stage removal of the bound owner's budget constraint."""
        ...
