"""Pure root-session rewind planner and plugin-state fork preparation helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ...sdk._client_rewind_models import (
    IrreversibleEffectSummary,
    RewindEffectSummary,
    RewindPlanReceipt,
    RewindStateAction,
)
from ...sdk.plugin import SessionForkContext
from ...sdk.provider import ImageAttachment
from ...sdk.tools import classify_external_tool_effects
from ..events import EventType
from ..execution import bound_session_events
from ..plugins import PluginRuntime
from ..storage.store import (
    ForkPreparedStateSpec,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StoredEvent,
)
from ._rewind import resolve_rewind_target, rewind_turn_count, validate_prefix_batch_boundary


@dataclass(frozen=True, slots=True)
class RewindPlan:
    """Read-only rewind plan for one root session prefix, plugin states, and source-branch reminders."""

    source_session_id: str
    fork_root_id: str
    through_sequence: int
    rewound_user_sequence: int | None
    restored_prompt: str | None
    restored_images: tuple[ImageAttachment, ...]
    turn_count: int
    expected_last_event_sequence: int
    root_prepared_states: tuple[ForkPreparedStateSpec, ...]
    state_actions: tuple[RewindStateAction, ...]
    irreversible_effects: tuple[IrreversibleEffectSummary, ...]
    external_reads: tuple[IrreversibleEffectSummary, ...] = ()
    source_active_children: tuple[str, ...] = ()
    source_active_processes: tuple[str, ...] = ()

    def to_effect_summary(self) -> RewindEffectSummary:
        return RewindEffectSummary(
            state_actions=self.state_actions,
            irreversible_effects=self.irreversible_effects,
            external_reads=self.external_reads,
            source_active_children=self.source_active_children,
            source_active_processes=self.source_active_processes,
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


def _summarize_effect_entries(
    raw_entries: Sequence[tuple[str, str, tuple[str, ...]]],
) -> tuple[IrreversibleEffectSummary, ...]:
    counts: dict[tuple[str, str, tuple[str, ...]], int] = {}
    for key in raw_entries:
        counts[key] = counts.get(key, 0) + 1
    return tuple(
        IrreversibleEffectSummary(session_id=sid, tool_name=tool_name, effects=effects, count=cnt)
        for (sid, tool_name, effects), cnt in sorted(counts.items())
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


def build_rewind_plan(
    store: SqliteStore,
    runtime: PluginRuntime,
    source: SessionRecord,
    *,
    before_sequence: int | None,
    through_sequence: int | None,
    fork_id: str | None = None,
    workspace: Path | None = None,
) -> RewindPlan:
    """Build a read-only root-session rewind plan with prepared states and source active-work reminders."""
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

    raw_ext_effects, raw_ext_reads = _external_effects_in_events(
        source.session_id,
        store.events(source.session_id, after_sequence=target_through),
    )

    descendants = store.descendant_sessions(source.session_id)
    source_active_children = tuple(node.session_id for node in descendants if node.status in (SessionStatus.RUNNING, SessionStatus.WAITING))
    active_procs: list[str] = list(runtime.processes.running_session_processes(source.session_id, after_sequence=None, include_services=False))
    for node in descendants:
        active_procs.extend(runtime.processes.running_session_processes(node.session_id, after_sequence=None, include_services=False))

    fork_ctx = SessionForkContext(
        source_session_id=source.session_id,
        target_session_id=target_fork_root,
        through_sequence=target_through,
        workspace=workspace,
    )
    state_actions: list[RewindStateAction] = []
    root_prepared: list[ForkPreparedStateSpec] = []
    for snap in store.session_states_at(source.session_id, target_through):
        runtime.validate_stored_state(snap)
        prepared = runtime.prepare_fork_owner_state(snap.owner, snap.payload, fork_ctx)
        if prepared is None:
            state_actions.append(RewindStateAction(owner=snap.owner, action="omitted", session_id=source.session_id, version=snap.version))
            continue
        action = "transformed" if prepared != snap.payload else "restored"
        state_actions.append(RewindStateAction(owner=snap.owner, action=action, session_id=source.session_id, version=snap.version))
        root_prepared.append(
            ForkPreparedStateSpec(
                owner=snap.owner,
                schema_version=snap.schema_version,
                revision_id=snap.revision_id,
                payload=prepared,
            )
        )

    return RewindPlan(
        source_session_id=source.session_id,
        fork_root_id=target_fork_root,
        through_sequence=target_through,
        rewound_user_sequence=rewound_user_seq,
        restored_prompt=restored_prompt,
        restored_images=restored_images,
        turn_count=turn_count,
        expected_last_event_sequence=source.last_event_sequence,
        root_prepared_states=tuple(root_prepared),
        state_actions=tuple(state_actions),
        irreversible_effects=_summarize_effect_entries(raw_ext_effects),
        external_reads=_summarize_effect_entries(raw_ext_reads),
        source_active_children=source_active_children,
        source_active_processes=tuple(dict.fromkeys(active_procs)),
    )
