"""Session read projections: records, transcript, usage, trace, and history.

Owns the read-only surface over the store and the usage/trace projectors;
session truth lookup itself (`session`) lives on the lifecycle base.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, get_args

from ...sdk._client_common import validated_session_id
from ...sdk.hooks import ObservedFactKind
from ...sdk.json_values import json_wire_object
from ...sdk.maintenance import PrunePlan, StateGcPlan
from ...sdk.services import SessionUsageReport
from ...sdk.services._read_protocols import CatalogSnapshot, ConfigPluginEntry, ConfigSummary, HookCatalogEntry, ObserverCatalogEntry
from ...sdk.trace import SessionTraceReport, compute_output_tps
from ...sdk.transcript import ContextHistory, TranscriptPage
from ...sdk.views import ViewCatalogEntry
from .._snapshot_contracts import ToolVisibilitySnapshot
from ..plugins import PluginRuntime
from ..state_gc import collect_state_garbage
from ..storage.prune_plan import inspect_prune_plan
from ..storage.store import SessionRecord, SqliteStore, StoredEvent
from ._capability import _Snapshot


class UsageProjectorPort(Protocol):
    """The product-layer usage projection the core reads through."""

    def report(self, session: SessionRecord, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport: ...

    def committed_prefix_report(self, session: SessionRecord, *, through_sequence: int) -> SessionUsageReport: ...


class TraceProjectorPort(Protocol):
    """The product-layer trace projection the core reads through."""

    def report(
        self,
        session: SessionRecord,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport: ...


class SessionReadHost(Protocol):
    """Core capabilities required by the session read projections."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def state_dir(self) -> Path: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...

    @property
    def snapshot(self) -> _Snapshot: ...

    def visible_tool_names_for_session(self, session_id: str, snapshot: ToolVisibilitySnapshot) -> tuple[str, ...]: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...


_FACT_KIND_ORDER = {kind: index for index, kind in enumerate(get_args(ObservedFactKind))}
_HOOK_ORDER = {hook: index for index, hook in enumerate(("pre_tool", "post_tool", "context", "context_transform", "session_start", "session_end"))}


def _observer_entries(runtime: PluginRuntime) -> tuple[ObserverCatalogEntry, ...]:
    by_owner: dict[str, set[str]] = {}
    for kind, owners in runtime.observer_owners.items():
        for owner in owners:
            by_owner.setdefault(owner, set()).add(kind)
    return tuple(
        ObserverCatalogEntry(
            owner=owner,
            kinds=tuple(sorted(kinds, key=lambda kind: (_FACT_KIND_ORDER.get(kind, len(_FACT_KIND_ORDER)), kind))),
        )
        for owner, kinds in sorted(by_owner.items())
    )


def _hook_entries(runtime: PluginRuntime) -> tuple[HookCatalogEntry, ...]:
    by_owner: dict[str, set[str]] = {}

    def add(owner: str, hook: str) -> None:
        by_owner.setdefault(owner, set()).add(hook)

    for owner, _match, _mutating in runtime.pre_tool_hooks:
        add(owner, "pre_tool")
    for owner, _match, _mutating in runtime.post_tool_hooks:
        add(owner, "post_tool")
    if (entry := runtime.tool_policy_entry) is not None:
        add(entry[0], "tool_policy")
    for owner, hook in (*runtime.context_hooks, *runtime.lifecycle_hooks):
        add(owner, hook)
    return tuple(
        HookCatalogEntry(
            owner=owner,
            hooks=tuple(sorted(hooks, key=lambda hook: (_HOOK_ORDER.get(hook, len(_HOOK_ORDER)), hook))),
        )
        for owner, hooks in sorted(by_owner.items())
    )


class SessionReadManager:
    """Read-only session projections over the store and its projectors."""

    def __init__(
        self,
        host: SessionReadHost,
        *,
        usage_projector: UsageProjectorPort | None = None,
        trace_projector: TraceProjectorPort | None = None,
    ) -> None:
        self._host = host
        self._usage = usage_projector
        self._trace = trace_projector

    def _require_usage(self) -> UsageProjectorPort:
        if self._usage is None:
            raise RuntimeError("session usage requires an injected usage projector (open the core through open_core)")
        return self._usage

    def _require_trace(self) -> TraceProjectorPort:
        if self._trace is None:
            raise RuntimeError("session trace requires an injected trace projector (open the core through open_core)")
        return self._trace

    def config_summary(self) -> ConfigSummary:
        """The active revision's effective execution configuration (secrets excluded)."""
        snapshot = self._host.snapshot
        config = snapshot.config
        admission = snapshot.admission
        return ConfigSummary(
            model=config.model,
            reasoning_effort=None if config.reasoning_effort is None else str(config.reasoning_effort),
            approval_mode=config.policy.approval_mode,
            read_only=config.policy.read_only,
            max_root_children=config.max_root_children,
            plugins=(
                tuple(ConfigPluginEntry(id=source.plugin_id, root=str(source.root)) for source in admission.plugins) if admission is not None else ()
            ),
        )

    def catalog_snapshot(self, session_id: str) -> CatalogSnapshot:
        """The admitted catalog for one session: all tools with the visible subset marked."""
        snapshot = self._host.snapshot
        runtime = self._host.plugin_runtime
        return CatalogSnapshot(
            tools=tuple(snapshot.tools),
            visible_tools=self._host.visible_tool_names_for_session(session_id, snapshot),
            commands=tuple(snapshot.commands),
            providers=runtime.providers,
            views=tuple(ViewCatalogEntry(name=name, owner=runtime.view_owner(name)) for name in runtime.views),
            queries=runtime.query_names(),
            tool_owners=tuple((definition.name, snapshot.owner_of(definition.name)) for definition in snapshot.tools),
            observers=_observer_entries(runtime),
            hooks=_hook_entries(runtime),
        )

    def sessions(self, *, limit: int = 100, include_archived: bool = False) -> tuple[SessionRecord, ...]:
        """Fetch sessions for this workspace, ordered by updated_at descending, up to limit."""
        self._host.ensure_open()
        return self._host.store.sessions(workspace=str(self._host.workspace), limit=limit, include_archived=include_archived)

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        """Inspect a committed branch without pausing the live Core."""
        self._host.ensure_open()
        return inspect_prune_plan(self._host.store.path, workspace=str(self._host.workspace), session_id=validated_session_id(session_id))

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        """Preview reclaimable state files without taking the directory offline."""
        self._host.ensure_open()
        return collect_state_garbage(self._host.state_dir, spool_age_days=spool_age_days)

    def plugin_query(self, session_id: str, name: str, arguments: Mapping[str, object]) -> Mapping[str, object] | None:
        """Answer one named read-only plugin query in this workspace's runtime.

        The session lookup verifies the caller's session belongs to this core;
        the answering plugin is selected by the current capability generation,
        so disabling it makes the query unavailable instead of falling back to
        a core-owned file listing.
        """
        self._host.ensure_open()
        self._host.session(session_id)
        return self._host.plugin_runtime.execute_query(name, arguments, session_id=session_id, workspace=self._host.workspace)

    def show(self, session_id: str, *, events: bool = False) -> dict[str, object]:
        """Return session metadata, active checkpoint, and optional events as JSON-serializable dict."""
        self._host.ensure_open()
        s = self._host.session(session_id)
        checkpoint = self._host.store.checkpoint(session_id)
        payload: dict[str, object] = {
            "session_id": s.session_id,
            "status": s.status.value,
            "run_id": s.run_id,
            "revision_id": s.active_revision_id,
            "turn": s.turn,
            "last_event_sequence": s.last_event_sequence,
            "checkpoint": None if checkpoint is None else {"kind": checkpoint.kind.value, "payload": json_wire_object(checkpoint.payload)},
        }
        if s.archived_at is not None:
            payload["archived_at"] = s.archived_at
        if events:
            payload["events"] = [
                {
                    "sequence": event.sequence,
                    "type": event.event_type,
                    "run_id": event.run_id,
                    "revision_id": event.revision_id,
                    "source": event.source,
                    "actor": event.actor,
                    "payload": json_wire_object(event.payload),
                }
                for event in self._host.store.events(session_id)
            ]
        return payload

    def events_after(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> tuple[StoredEvent, ...]:
        """Bounded tail read of stored events for continuous SSE streaming."""
        self._host.ensure_open()
        self._host.session(session_id)
        return self._host.store.events_after(session_id, after_sequence=after_sequence, limit=limit)

    def tail_window(self, session_id: str, *, after_sequence: int = 0, tail_limit: int) -> tuple[int, int]:
        """Return ``(start_after_sequence, skipped_events)`` covering at most ``tail_limit`` newest events."""
        self._host.ensure_open()
        self._host.session(session_id)
        return self._host.store.tail_window(session_id, after_sequence=after_sequence, tail_limit=tail_limit)

    def recent_user_prompts(self, session_id: str, *, until_sequence: int, limit: int = 100) -> tuple[str, ...]:
        """Return recent non-empty user prompts at or before ``until_sequence``."""
        self._host.ensure_open()
        self._host.session(session_id)
        return self._host.store.recent_user_prompts(session_id, until_sequence=until_sequence, limit=limit)

    def latest_model_turn_metrics(self, session_id: str, *, until_sequence: int) -> tuple[int | None, float | None]:
        """Return ``(input_tokens, output_tps)`` for the newest ``MODEL_TURN`` at or before ``until_sequence``."""
        self._host.ensure_open()
        self._host.session(session_id)
        row = self._host.store.latest_model_turn_before(session_id, until_sequence=until_sequence)
        if row is None:
            return None, None
        raw_result = row.payload.get("result")
        usage = raw_result.get("usage") if isinstance(raw_result, Mapping) else None
        raw_in = usage.get("input_tokens") if isinstance(usage, Mapping) else None
        raw_out = usage.get("output_tokens") if isinstance(usage, Mapping) else None
        input_tokens = raw_in if type(raw_in) is int and raw_in >= 0 else None
        output_tokens = raw_out if type(raw_out) is int and raw_out >= 0 else None
        raw_elapsed = row.payload.get("elapsed_ms")
        raw_ttft = row.payload.get("ttft_ms")
        elapsed_ms = raw_elapsed if type(raw_elapsed) is int and raw_elapsed >= 0 else None
        ttft_ms = raw_ttft if type(raw_ttft) is int and raw_ttft >= 0 else None
        return input_tokens, compute_output_tps(output_tokens, elapsed_ms=elapsed_ms, ttft_ms=ttft_ms)

    def transcript_page(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        """One bounded transcript page; advance to next_sequence while has_more, even when empty."""
        self._host.ensure_open()
        self._host.session(session_id)
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self._host.plugin_runtime.transcript_page(session_id, after_sequence, limit)

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        """One bounded context prefix from the session's first record."""
        self._host.ensure_open()
        self._host.session(session_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self._host.plugin_runtime.context_history(session_id, limit)

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        """Calculate truthful token usage metrics strictly from immutable core facts."""
        self._host.ensure_open()
        s = self._host.session(session_id)
        return self.get_session_usage(session_id, since_sequence, until_sequence, session=s)

    def get_session_usage(
        self,
        session_id: str,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        *,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        resolved = self._host.session(session_id) if session is None else session
        return self._require_usage().report(resolved, since_sequence=since_sequence, until_sequence=until_sequence)

    def prefix_usage(self, session_id: str, *, through_sequence: int) -> SessionUsageReport:
        """Compute cumulative usage for completion/query events at or before ``through_sequence``."""
        self._host.ensure_open()
        session = self._host.session(session_id)
        return self._require_usage().committed_prefix_report(session, through_sequence=through_sequence)

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        """Project immutable session events into a hierarchical Span tree and truncation metrics."""
        self._host.ensure_open()
        session = self._host.session(session_id)
        return self._require_trace().report(
            session,
            since_sequence=since_sequence,
            until_sequence=until_sequence,
            include_children=include_children,
        )
