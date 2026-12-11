"""Pure causal rewind planner and session-tree fork preparation helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ...sdk._client_rewind_models import (
    ForkedChildReceipt,
    IrreversibleEffectSummary,
    RewindEffectSummary,
    RewindPlanReceipt,
    RewindStateAction,
)
from ...sdk.codec import decode_provider_result, encode_tool_call
from ...sdk.json_values import json_wire_object
from ...sdk.plugin import ForkChildContext, ForkPrunedChildContext, SessionForkContext
from ...sdk.provider import ImageAttachment
from ...sdk.tools import classify_external_tool_effects
from ..events import EventType
from ..execution import bound_session_events, wire_object
from ..plugins import PluginRuntime
from ..storage.store import (
    ForkChildSpec,
    ForkPreparedStateSpec,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StoredEvent,
)
from ._rewind import resolve_rewind_target, rewind_turn_count, validate_prefix_batch_boundary


@dataclass(frozen=True, slots=True)
class PlannedForkChild:
    """Resolved causal fork descriptor for one surviving delegated child session."""

    logical_child_id: str
    physical_child_id: str
    source_child_id: str
    parent_session_id: str
    root_session_id: str
    depth: int
    through_sequence: int
    turn_count: int
    status: SessionStatus
    expected_last_event_sequence: int
    last_run_id: str | None


@dataclass(frozen=True, slots=True)
class CausalRewindPlan:
    """Complete read-only rewind plan over session tree, processes, plugin states, and external effects."""

    source_session_id: str
    fork_root_id: str
    through_sequence: int
    rewound_user_sequence: int | None
    restored_prompt: str | None
    restored_images: tuple[ImageAttachment, ...]
    turn_count: int
    expected_last_event_sequence: int
    surviving_children: tuple[PlannedForkChild, ...]
    pruned_logical_children: tuple[str, ...]
    pruned_physical_children: tuple[str, ...]
    pruned_children_map: Mapping[str, ForkPrunedChildContext]
    active_descendants: tuple[str, ...]
    active_processes: tuple[str, ...]
    root_prepared_states: tuple[ForkPreparedStateSpec, ...]
    child_prepared_states: Mapping[str, tuple[ForkPreparedStateSpec, ...]]
    state_actions: tuple[RewindStateAction, ...]
    irreversible_effects: tuple[IrreversibleEffectSummary, ...]
    external_reads: tuple[IrreversibleEffectSummary, ...] = ()

    def to_root_fork_context(
        self,
        *,
        workspace: Path | None,
        cancelled_children: Sequence[str] | None = None,
    ) -> SessionForkContext:
        """Build the root ``SessionForkContext`` shared by fork effect inspection and settlement."""
        return _build_root_fork_context(
            source_session_id=self.source_session_id,
            target_session_id=self.fork_root_id,
            through_sequence=self.through_sequence,
            surviving_children=self.surviving_children,
            pruned_children_map=self.pruned_children_map,
            cancelled_children=self.active_descendants if cancelled_children is None else cancelled_children,
            workspace=workspace,
        )

    def to_effect_summary(
        self,
        *,
        cancelled_children: tuple[str, ...] | None = None,
        cancelled_processes: tuple[str, ...] | None = None,
        extra_irreversible_effects: tuple[IrreversibleEffectSummary, ...] = (),
    ) -> RewindEffectSummary:
        forked = tuple(
            ForkedChildReceipt(
                logical_child_id=child.logical_child_id,
                physical_child_id=child.physical_child_id,
                source_child_id=child.source_child_id,
                parent_session_id=child.parent_session_id,
                through_sequence=child.through_sequence,
                status=child.status.value,
            )
            for child in self.surviving_children
        )
        irreversible = _merge_effect_summaries(self.irreversible_effects, extra_irreversible_effects)
        return RewindEffectSummary(
            forked_children=forked,
            pruned_children=self.pruned_logical_children,
            cancelled_children=self.active_descendants if cancelled_children is None else cancelled_children,
            cancelled_processes=self.active_processes if cancelled_processes is None else cancelled_processes,
            state_actions=self.state_actions,
            irreversible_effects=irreversible,
            external_reads=self.external_reads,
        )

    def to_plan_receipt(self) -> RewindPlanReceipt:
        return RewindPlanReceipt(
            session_id=self.source_session_id,
            through_sequence=self.through_sequence,
            rewound_user_sequence=self.rewound_user_sequence,
            restored_prompt=self.restored_prompt,
            restored_images=self.restored_images,
            effects=self.to_effect_summary(),
        )


def safe_prefix_cut(events: Sequence[StoredEvent], target_through: int, *, minimum: int = 0) -> int:
    """Return the largest ``seq <= target_through`` (clamped >= minimum) leaving no unfinished native tool batch."""
    capped = min(max(target_through, minimum), len(events))
    if capped <= minimum:
        return min(minimum, len(events))
    # Scan once and retain every index >= minimum where no native provider tool batch is open.
    safe_points: list[int] = [0] if minimum == 0 else []
    pending_calls = ()
    pending_index = 0
    batch_sequence: int | None = None
    for idx, event in enumerate(events[:capped], start=1):
        if event.event_type == EventType.MODEL_TURN:
            if pending_calls:
                break
            turn = decode_provider_result(wire_object(event.payload["result"], "model turn"))
            if turn.tool_calls:
                pending_calls = turn.tool_calls
                pending_index = 0
                batch_sequence = event.sequence
            else:
                batch_sequence = None
        elif event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}:
            if event.payload.get("deferred") is not True:
                if not pending_calls or event.payload.get("batch_sequence") != batch_sequence:
                    break
                expected = pending_calls[pending_index]
                if wire_object(event.payload["call"], "tool call") != json_wire_object(encode_tool_call(expected)):
                    break
                pending_index += 1
                if pending_index == len(pending_calls):
                    pending_calls = ()
        if not pending_calls and idx >= minimum:
            safe_points.append(idx)
        elif pending_calls and idx == 1 and minimum == 1 and event.event_type == EventType.CHILD_RESERVED:
            safe_points.append(1)
    for point in reversed(safe_points):
        try:
            validate_prefix_batch_boundary(events[:point])
            return point
        except ValueError:
            continue
    return min(minimum, len(events))


def _child_causal_cut(child_events: Sequence[StoredEvent], parent_cut_sequence: int) -> int:
    """Compute the earliest child event sequence NOT caused by parent work after ``parent_cut_sequence``."""
    raw_cut = len(child_events)
    for event in child_events:
        if event.event_type != EventType.CONTINUATION_STARTED:
            continue
        inner = event.payload.get("payload")
        if not isinstance(inner, Mapping) or inner.get("kind") != "child_followup":
            continue
        origin_seq = inner.get("origin_parent_sequence")
        if type(origin_seq) is int and origin_seq > parent_cut_sequence:
            raw_cut = event.sequence - 1
            break
    minimum = 1 if child_events and child_events[0].event_type == EventType.CHILD_RESERVED else 0
    return safe_prefix_cut(child_events, raw_cut, minimum=minimum)


def _child_prefix_status(events: Sequence[StoredEvent], through_sequence: int) -> tuple[SessionStatus, str | None]:
    """Derive clean resumable status and latest run_id for a kept child event prefix."""
    last_run_id: str | None = None
    for event in reversed(events[:through_sequence]):
        if last_run_id is None and event.run_id:
            last_run_id = event.run_id
        if event.event_type == EventType.RUN_COMPLETED:
            return SessionStatus.COMPLETED, event.run_id or last_run_id
        if event.event_type == EventType.RUN_FAILED:
            return SessionStatus.FAILED, event.run_id or last_run_id
        if event.event_type == EventType.RUN_INTERRUPTED:
            return SessionStatus.INTERRUPTED, event.run_id or last_run_id
    # A prefix cut before any terminal run event (or after reservation) settles cleanly as interrupted
    # with its run id pinned on a terminal checkpoint so follow-up sends stay admit-safe.
    return SessionStatus.INTERRUPTED, last_run_id


def _summarize_effect_entries(
    raw_entries: Sequence[tuple[str, str, tuple[str, ...]]],
    extra_summaries: Sequence[IrreversibleEffectSummary] = (),
) -> tuple[IrreversibleEffectSummary, ...]:
    counts: dict[tuple[str, str, tuple[str, ...]], int] = {}
    for key in raw_entries:
        counts[key] = counts.get(key, 0) + 1
    for summary in extra_summaries:
        key = (summary.session_id, summary.tool_name, summary.effects)
        counts[key] = counts.get(key, 0) + summary.count
    return tuple(
        IrreversibleEffectSummary(session_id=sid, tool_name=tool_name, effects=effects, count=cnt)
        for (sid, tool_name, effects), cnt in sorted(counts.items())
    )


def _merge_effect_summaries(
    base: Sequence[IrreversibleEffectSummary],
    extra: Sequence[IrreversibleEffectSummary],
) -> tuple[IrreversibleEffectSummary, ...]:
    if not extra:
        return tuple(base)
    merged: dict[tuple[str, str, tuple[str, ...]], int] = {}
    for item in base:
        merged[(item.session_id, item.tool_name, item.effects)] = item.count
    for item in extra:
        key = (item.session_id, item.tool_name, item.effects)
        prior = merged.get(key)
        merged[key] = item.count if prior is None else max(prior, item.count)
    return tuple(
        IrreversibleEffectSummary(session_id=sid, tool_name=tool_name, effects=effects, count=cnt)
        for (sid, tool_name, effects), cnt in sorted(merged.items())
    )


def _external_effects_in_events(
    session_id: str,
    events: Sequence[StoredEvent],
) -> tuple[list[tuple[str, str, tuple[str, ...]]], list[tuple[str, str, tuple[str, ...]]]]:
    irreversible: list[tuple[str, str, tuple[str, ...]]] = []
    reads: list[tuple[str, str, tuple[str, ...]]] = []
    for event in events:
        if event.event_type not in (EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED):
            continue
        call = event.payload.get("call")
        meta = event.payload.get("fact_metadata")
        if not isinstance(call, Mapping) or not isinstance(meta, Mapping):
            continue
        tool_name = call.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name:
            continue
        raw_effects = meta.get("effects")
        effect_names = frozenset(str(eff) for eff in raw_effects) if isinstance(raw_effects, (list, tuple)) else frozenset()
        raw_changes = meta.get("changes")
        has_non_write_changes = isinstance(raw_changes, (list, tuple)) and len(raw_changes) > 0
        ext, read_ext = classify_external_tool_effects(effect_names, has_non_write_changes=has_non_write_changes)
        if ext:
            irreversible.append((session_id, tool_name, ext))
        if read_ext:
            reads.append((session_id, tool_name, read_ext))
    return irreversible, reads


def _build_root_fork_context(
    *,
    source_session_id: str,
    target_session_id: str,
    through_sequence: int,
    surviving_children: Sequence[PlannedForkChild],
    pruned_children_map: Mapping[str, ForkPrunedChildContext],
    cancelled_children: Sequence[str],
    workspace: Path | None,
) -> SessionForkContext:
    root_forked = {
        child.logical_child_id: ForkChildContext(
            logical_child_id=child.logical_child_id,
            physical_child_id=child.physical_child_id,
            source_child_id=child.source_child_id,
            through_sequence=child.through_sequence,
        )
        for child in surviving_children
        if child.parent_session_id == target_session_id
    }
    return SessionForkContext(
        source_session_id=source_session_id,
        target_session_id=target_session_id,
        through_sequence=through_sequence,
        forked_children=root_forked,
        pruned_children=dict(pruned_children_map),
        cancelled_children=tuple(dict.fromkeys(cancelled_children)),
        is_child=False,
        workspace=workspace,
    )


def build_causal_rewind_plan(
    store: SqliteStore,
    runtime: PluginRuntime,
    source: SessionRecord,
    *,
    before_sequence: int | None,
    through_sequence: int | None,
    fork_id: str | None = None,
    workspace: Path | None = None,
    max_child_cuts: Mapping[str, int] | None = None,
) -> CausalRewindPlan:
    """Inspect causal parent/child histories, active work, plugin states, and irreversible effects."""
    target_fork_root = fork_id or uuid4().hex
    root_events = bound_session_events(store, source)
    target_through, rewound_user_seq, restored_prompt, restored_images = resolve_rewind_target(
        root_events,
        last_event_sequence=source.last_event_sequence,
        before_sequence=before_sequence,
        through_sequence=through_sequence,
    )
    kept_root_events = root_events[:target_through]
    validate_prefix_batch_boundary(kept_root_events)
    turn_count = rewind_turn_count(kept_root_events)

    surviving: list[PlannedForkChild] = []
    pruned_logical: list[str] = []
    pruned_physical: list[str] = []
    pruned_children_map: dict[str, ForkPrunedChildContext] = {}
    seen_pruned_physical: set[str] = set()
    active_descendants: list[str] = []
    seen_active: set[str] = set()
    raw_ext_effects, raw_ext_reads = _external_effects_in_events(
        source.session_id,
        store.events(source.session_id, after_sequence=target_through),
    )

    queue: list[tuple[str, int, str, int]] = [(source.session_id, target_through, target_fork_root, 0)]
    while queue:
        src_sid, cut_seq, fork_parent_sid, depth = queue.pop(0)
        spawned_events = store.events_by_types(src_sid, (EventType.CHILD_SPAWNED,))
        seen_logical: set[str] = set()
        for spawn_ev in spawned_events:
            if spawn_ev.event_type != EventType.CHILD_SPAWNED:
                continue
            logical_id = spawn_ev.payload.get("child_session_id")
            if not isinstance(logical_id, str) or not logical_id or logical_id in seen_logical:
                continue
            seen_logical.add(logical_id)
            physical_id = store.resolve_child_binding(src_sid, logical_id)
            try:
                child_row = store.session(physical_id)
            except KeyError:
                continue

            if spawn_ev.sequence <= cut_seq:
                child_events = store.events(physical_id)
                child_cut = _child_causal_cut(child_events, cut_seq)
                if max_child_cuts is not None and physical_id in max_child_cuts:
                    capped_cut = min(child_cut, max_child_cuts[physical_id])
                    if capped_cut != child_cut:
                        minimum = 1 if child_events and child_events[0].event_type == EventType.CHILD_RESERVED else 0
                        child_cut = safe_prefix_cut(child_events, capped_cut, minimum=minimum)
                child_fork_id = uuid4().hex
                child_status, last_run_id = _child_prefix_status(child_events, child_cut)
                surviving.append(
                    PlannedForkChild(
                        logical_child_id=logical_id,
                        physical_child_id=child_fork_id,
                        source_child_id=physical_id,
                        parent_session_id=fork_parent_sid,
                        root_session_id=target_fork_root,
                        depth=depth + 1,
                        through_sequence=child_cut,
                        turn_count=rewind_turn_count(child_events[:child_cut]),
                        status=child_status,
                        expected_last_event_sequence=child_row.last_event_sequence,
                        last_run_id=last_run_id,
                    )
                )
                if child_row.status in (SessionStatus.RUNNING, SessionStatus.WAITING) and physical_id not in seen_active:
                    seen_active.add(physical_id)
                    active_descendants.append(physical_id)
                child_ext, child_reads = _external_effects_in_events(logical_id, store.events(physical_id, after_sequence=child_cut))
                raw_ext_effects.extend(child_ext)
                raw_ext_reads.extend(child_reads)
                queue.append((physical_id, child_cut, child_fork_id, depth + 1))
            else:
                pruned_logical.append(logical_id)
                subtree_nodes = [*reversed(store.descendant_sessions(physical_id)), child_row]
                for node in subtree_nodes:
                    if node.session_id in seen_pruned_physical:
                        continue
                    seen_pruned_physical.add(node.session_id)
                    pruned_physical.append(node.session_id)
                    node_logical = logical_id if node.session_id == physical_id else node.session_id
                    pruned_children_map[node.session_id] = ForkPrunedChildContext(
                        logical_child_id=node_logical,
                        source_child_id=node.session_id,
                    )
                    pruned_ext, pruned_reads = _external_effects_in_events(node.session_id, store.events(node.session_id))
                    raw_ext_effects.extend(pruned_ext)
                    raw_ext_reads.extend(pruned_reads)
                    if (
                        node.status in (SessionStatus.RUNNING, SessionStatus.WAITING) or (node.status is SessionStatus.IDLE and node.run_id is None)
                    ) and node.session_id not in seen_active:
                        seen_active.add(node.session_id)
                        active_descendants.append(node.session_id)

    # Identify active non-query processes launched in discarded turns or pruned descendants.
    active_procs: list[str] = list(runtime.processes.running_session_processes(source.session_id, after_sequence=target_through))
    for child in surviving:
        active_procs.extend(runtime.processes.running_session_processes(child.source_child_id, after_sequence=child.through_sequence))
    for pruned_sid in pruned_physical:
        active_procs.extend(runtime.processes.running_session_processes(pruned_sid, after_sequence=None))

    # Build pure child-context index per parent fork id so plugin prepare_fork hooks see full lineage.
    forked_children_by_parent: dict[str, dict[str, ForkChildContext]] = {}
    for child in surviving:
        forked_children_by_parent.setdefault(child.parent_session_id, {})[child.logical_child_id] = ForkChildContext(
            logical_child_id=child.logical_child_id,
            physical_child_id=child.physical_child_id,
            source_child_id=child.source_child_id,
            through_sequence=child.through_sequence,
        )

    state_actions: list[RewindStateAction] = []

    def _prepare_node_states(src_sid: str, tgt_sid: str, cut_seq: int, *, is_child: bool) -> tuple[ForkPreparedStateSpec, ...]:
        specs: list[ForkPreparedStateSpec] = []
        for snap in store.session_states_at(src_sid, cut_seq):
            expected_schema = runtime.state_schema_version(snap.owner)
            if snap.schema_version != expected_schema:
                raise ValueError(
                    f"plugin {snap.owner} historical state schema mismatch at {src_sid}@{cut_seq}: "
                    f"stored v{snap.schema_version}, current v{expected_schema}"
                )
            fork_ctx = SessionForkContext(
                source_session_id=src_sid,
                target_session_id=tgt_sid,
                through_sequence=cut_seq,
                forked_children=forked_children_by_parent.get(tgt_sid, {}),
                pruned_children=dict(pruned_children_map) if not is_child else {},
                cancelled_children=tuple(active_descendants) if not is_child else (),
                is_child=is_child,
                workspace=workspace,
            )
            prepared = runtime.prepare_fork_owner_state(snap.owner, snap.payload, fork_ctx)
            if prepared is None:
                state_actions.append(RewindStateAction(owner=snap.owner, action="omitted", session_id=src_sid, version=snap.version))
                continue
            action = "transformed" if prepared != snap.payload else "restored"
            state_actions.append(RewindStateAction(owner=snap.owner, action=action, session_id=src_sid, version=snap.version))
            specs.append(
                ForkPreparedStateSpec(
                    owner=snap.owner,
                    schema_version=snap.schema_version,
                    revision_id=snap.revision_id,
                    payload=prepared,
                )
            )
        return tuple(specs)

    root_prepared = _prepare_node_states(source.session_id, target_fork_root, target_through, is_child=False)
    child_prepared: dict[str, tuple[ForkPreparedStateSpec, ...]] = {}
    for child in surviving:
        child_prepared[child.physical_child_id] = _prepare_node_states(
            child.source_child_id,
            child.physical_child_id,
            child.through_sequence,
            is_child=True,
        )

    root_fork_ctx = _build_root_fork_context(
        source_session_id=source.session_id,
        target_session_id=target_fork_root,
        through_sequence=target_through,
        surviving_children=surviving,
        pruned_children_map=pruned_children_map,
        cancelled_children=active_descendants,
        workspace=workspace,
    )
    inspected_ext = runtime.inspect_fork_effects(root_fork_ctx)
    irreversible = _summarize_effect_entries(raw_ext_effects, inspected_ext)
    external_reads = _summarize_effect_entries(raw_ext_reads)

    return CausalRewindPlan(
        source_session_id=source.session_id,
        fork_root_id=target_fork_root,
        through_sequence=target_through,
        rewound_user_sequence=rewound_user_seq,
        restored_prompt=restored_prompt,
        restored_images=restored_images,
        turn_count=turn_count,
        expected_last_event_sequence=source.last_event_sequence,
        surviving_children=tuple(surviving),
        pruned_logical_children=tuple(pruned_logical),
        pruned_physical_children=tuple(pruned_physical),
        pruned_children_map=pruned_children_map,
        active_descendants=tuple(active_descendants),
        active_processes=tuple(dict.fromkeys(active_procs)),
        root_prepared_states=root_prepared,
        child_prepared_states=child_prepared,
        state_actions=tuple(state_actions),
        irreversible_effects=irreversible,
        external_reads=external_reads,
    )


def build_fork_child_specs(plan: CausalRewindPlan) -> tuple[ForkChildSpec, ...]:
    """Convert a ``CausalRewindPlan``'s surviving children into storage-level ``ForkChildSpec`` rows."""
    return tuple(
        ForkChildSpec(
            logical_child_id=child.logical_child_id,
            physical_child_id=child.physical_child_id,
            source_child_id=child.source_child_id,
            parent_session_id=child.parent_session_id,
            root_session_id=child.root_session_id,
            depth=child.depth,
            through_sequence=child.through_sequence,
            turn_count=child.turn_count,
            status=child.status,
            expected_last_event_sequence=child.expected_last_event_sequence,
            last_run_id=child.last_run_id,
            prepared_states=plan.child_prepared_states.get(child.physical_child_id, ()),
        )
        for child in plan.surviving_children
    )
