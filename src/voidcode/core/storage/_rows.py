"""Typed SQLite row shapes and their decoders.

One `NamedTuple` per SELECT shape plus one decoder that turns it into the domain record.
Column order is the SQL contract: it is written positionally exactly once, where the row
crosses the SQLite boundary, and every later access is a field read. Fields the schema
constrains (STRICT tables, NOT NULL, CHECK) are trusted as stored; no per-field
`isinstance` fallback re-checks what the database already enforced.

Normalize payloads through `own_json_object` so stored arrays and objects have the
same immutable shape as live facts. Provider intents retain their JSON until first
use. `SessionInfo.__post_init__` owns the pending approval snapshot.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from ...sdk.json_values import own_json_object
from ..events import EventType
from ._values import (
    ActionConfirmationRecord,
    BackgroundActionRecord,
    Checkpoint,
    CheckpointKind,
    ConfirmationStatus,
    ContinuationRecord,
    ContinuationStatus,
    PluginStateRow,
    ProviderUsageEventRow,
    ScheduledMessageRole,
    SessionChildBinding,
    SessionOverlayRecord,
    SessionRecord,
    SessionStateSnapshotRow,
    SessionStatus,
    StorageError,
    StoreConflict,
    StoredEvent,
    StoredValueError,
    WaitingAskPark,
    WindowProjectionRecord,
)

if TYPE_CHECKING:
    from ...sdk.plugin import StateScope
    from ...sdk.provider import ProviderReasoningEffort
    from ...sdk.services import EventView, PluginBudget, SessionForkOrigin, SessionInfo


class _SessionColumns(NamedTuple):
    """The `sessions` columns every session read selects."""

    session_id: str
    workspace: str
    status: str
    active_revision_id: str
    run_id: str | None
    turn: int
    last_event_sequence: int
    parent_session_id: str | None
    root_session_id: str
    depth: int
    tool_allowlist_json: str | None
    archived_at: int | None


class _SessionInfoTailColumns(NamedTuple):
    """The checkpoint/root-budget/owner-budget joins appended by `session_info`."""

    approval_json: str | None
    root_budget: int | None
    root_reserved: int | None
    budget_owner: str | None
    budget_since_sequence: int | None
    budget_max_input_tokens: int | None
    budget_max_output_tokens: int | None
    budget_max_total_tokens: int | None
    budget_max_cost_usd: float | None
    budget_max_elapsed_seconds: float | None
    rewind_json: str | None


class _EventColumns(NamedTuple):
    """One `session_events` row."""

    session_id: str
    sequence: int
    run_id: str
    event_type: str
    source: str
    actor: str
    revision_id: str
    payload_json: str


class _EventViewColumns(NamedTuple):
    sequence: int
    event_type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload_bytes: int
    payload_json: str | None


class _ProjectionColumns(NamedTuple):
    """One `window_projections` row."""

    session_id: str
    owner: str
    covered_from_sequence: int
    covered_to_sequence: int
    replacement: str
    covered_bytes: int
    dropped_bytes: int
    created_at: int


class _CheckpointColumns(NamedTuple):
    """One `checkpoints` row."""

    kind: str
    revision_id: str
    run_id: str
    last_event_sequence: int
    payload_json: str


class _CheckpointGuardColumns(NamedTuple):
    """The claim guard columns `claim_and_start_continuation` reads for a checkpoint."""

    kind: str
    run_id: str
    payload_json: str


class _ContinuationColumns(NamedTuple):
    """One `continuations` row."""

    continuation_id: str
    owner: str
    session_id: str
    source: str
    run_id: str
    revision_id: str
    idempotency_key: str | None
    root_id: str | None
    status: str
    payload_json: str
    created_at: int
    updated_at: int
    role: str


class _BackgroundActionColumns(NamedTuple):
    """One `background_actions` row, including the claim/settle columns drivers read."""

    action_id: str
    owner: str
    session_id: str
    revision_id: str
    idempotency_key: str | None
    root_id: str
    root_action_budget: int | None
    status: str
    payload_json: str
    authority_json: str | None
    claim_json: str | None
    error: str | None
    created_at: int
    updated_at: int


class _PluginStateColumns(NamedTuple):
    """One `plugin_state` row."""

    owner: str
    scope: str
    scope_key: str
    payload_json: str
    version: int
    schema_version: int
    revision_id: str


class _SessionStateSnapshotColumns(NamedTuple):
    """One `session_state_history` row."""

    session_id: str
    owner: str
    at_sequence: int
    version: int
    schema_version: int
    revision_id: str
    payload_json: str


class _SessionChildBindingColumns(NamedTuple):
    """One `session_child_bindings` row."""

    parent_session_id: str
    logical_child_id: str
    physical_child_id: str
    source_child_id: str
    through_sequence: int


class _ConfirmationColumns(NamedTuple):
    """One `action_confirmations` row."""

    request_id: str
    session_id: str
    owner: str
    command_name: str
    arguments_json: str
    revision_id: str
    expected_state_version: int | None
    ui_type: str
    ui_data_json: str
    status: str
    created_at: int
    decided_at: int | None


class _BudgetColumns(NamedTuple):
    """One `session_budgets` row."""

    owner: str
    since_sequence: int
    max_input_tokens: int | None
    max_output_tokens: int | None
    max_total_tokens: int | None
    max_cost_usd: float | None
    max_elapsed_seconds: float | None


class _WaitingAskColumns(NamedTuple):
    """One waiting session's checkpoint ask binding."""

    session_id: str
    run_id: str
    revision_id: str
    ask_sequence: int
    ask_request_id: str
    checkpoint_sequence: int


class _ChildClaimGuardColumns(NamedTuple):
    """The eligibility columns `claim_child_messages` reads for its running session."""

    status: str
    active_revision_id: str
    run_id: str | None
    last_event_sequence: int


class _RootBudgetColumns(NamedTuple):
    """One `root_budgets` row's counters."""

    budget: int
    reserved: int


class _OverlayColumns(NamedTuple):
    """One `session_overlays` row."""

    owner: str
    tier: str
    model_override: str | None
    reasoning_effort_override: str | None
    updated_at: int


class _UsageEventColumns(NamedTuple):
    """Minimal `session_events` projection for `UsageProjector`."""

    sequence: int
    event_type: str
    dispatch_sequence: int | float | None
    elapsed_ms: int | float | None
    cost_usd: int | float | None
    usage_type: str | None
    usage_json: object
    result_type: str | None


def _decode_tool_allowlist(raw: str | None) -> tuple[str, ...] | None:
    """Decode a session tool scope, refusing anything that is not a list of names."""
    if raw is None:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise StorageError("session tool scope is malformed")
    return tuple(parsed)


def _decode_closed_enum[E: StrEnum](enum_type: type[E], value: object, *, field: str, record: str) -> E:
    """Decode one persisted closed-set value, or fail with the typed storage error."""
    try:
        return enum_type(value)
    except ValueError as exc:
        raise StoredValueError(f"{record} has unknown {field} {value!r}", field=field, value=value) from exc


def _decode_session(row: Sequence[Any]) -> SessionRecord:
    cols = _SessionColumns(*row)
    return SessionRecord(
        session_id=cols.session_id,
        workspace=cols.workspace,
        status=_decode_closed_enum(SessionStatus, cols.status, field="status", record=f"session {cols.session_id!r}"),
        active_revision_id=cols.active_revision_id,
        run_id=cols.run_id,
        turn=cols.turn,
        last_event_sequence=cols.last_event_sequence,
        root_session_id=cols.root_session_id,
        parent_session_id=cols.parent_session_id,
        depth=cols.depth,
        tool_allowlist=_decode_tool_allowlist(cols.tool_allowlist_json),
        archived_at=cols.archived_at,
    )


def _decode_fork_origin(raw: str | None) -> SessionForkOrigin | None:
    from ...sdk.services import SessionForkOrigin

    if raw is None:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, Mapping):
        raise ValueError("invalid session rewind origin")
    return SessionForkOrigin.from_payload(payload)


def _decode_session_info(row: Sequence[Any]) -> SessionInfo:
    """Map the session/checkpoint/budget join row onto the SDK's neutral facts."""
    from ...sdk.services import PluginBudget, SessionInfo

    session = _decode_session(row[:12])
    tail = _SessionInfoTailColumns(*row[12:])
    budget = (
        None
        if tail.budget_owner is None
        else PluginBudget(
            owner=tail.budget_owner,
            since_sequence=0 if tail.budget_since_sequence is None else tail.budget_since_sequence,
            max_input_tokens=tail.budget_max_input_tokens,
            max_output_tokens=tail.budget_max_output_tokens,
            max_total_tokens=tail.budget_max_total_tokens,
            max_cost_usd=tail.budget_max_cost_usd,
            max_elapsed_seconds=tail.budget_max_elapsed_seconds,
        )
    )
    return SessionInfo(
        session_id=session.session_id,
        status=session.status.value,
        run_id=session.run_id,
        revision_id=session.active_revision_id,
        parent_session_id=session.parent_session_id,
        root_session_id=session.root_session_id,
        depth=session.depth,
        turn=session.turn,
        last_event_sequence=session.last_event_sequence,
        tool_allowlist=session.tool_allowlist,
        pending_approval=None if tail.approval_json is None else json.loads(tail.approval_json),
        chain_budget=tail.root_budget,
        chain_reserved=tail.root_reserved,
        budget=budget,
        fork_origin=_decode_fork_origin(tail.rewind_json),
    )


def _check_event_type(event_type: str, sequence: int) -> None:
    if event_type.startswith("core."):
        _decode_closed_enum(EventType, event_type, field="event_type", record=f"event {sequence}")


def _event_object_json(raw: str | None, sequence: int) -> str:
    # SQLite enforces json_valid, so the first token determines the root type.
    if raw is None:
        raise StorageError(f"event {sequence} is missing its payload")
    if not raw.lstrip().startswith("{"):
        raise StorageError(f"event {sequence} payload must be an object")
    return raw


class _IntentPayload(Mapping[str, object]):
    """Keep a detached request window encoded until a reader needs its fields."""

    __slots__ = ("_value",)

    def __init__(self, raw: str) -> None:
        self._value: str | Mapping[str, object] = raw

    def _load(self) -> Mapping[str, object]:
        value = self._value
        if isinstance(value, str):
            value = own_json_object(json.loads(value))
            self._value = value
        return value

    def __getitem__(self, key: str) -> object:
        return self._load()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._load())

    def __len__(self) -> int:
        return len(self._load())

    def copy(self) -> dict[str, object]:
        return dict(self._load())


def _decode_event(row: Sequence[Any]) -> StoredEvent:
    cols = _EventColumns(*row)
    _check_event_type(cols.event_type, cols.sequence)
    raw = _event_object_json(cols.payload_json, cols.sequence)
    payload = MappingProxyType(_IntentPayload(raw)) if cols.event_type == EventType.PROVIDER_INTENT else own_json_object(json.loads(raw))
    return StoredEvent(
        session_id=cols.session_id,
        sequence=cols.sequence,
        run_id=cols.run_id,
        event_type=cols.event_type,
        source=cols.source,
        actor=cols.actor,
        revision_id=cols.revision_id,
        payload=payload,
    )


def _decode_event_views(rows: Iterable[Sequence[Any]], *, payload_budget: int | None) -> tuple[EventView, ...]:
    from ...sdk.services import EventView

    views: list[EventView] = []
    for row in rows:
        cols = _EventViewColumns(*row)
        _check_event_type(cols.event_type, cols.sequence)
        payload = None
        truncated = False
        if payload_budget is not None:
            if cols.payload_bytes > payload_budget:
                payload = {"truncated": True, "original_bytes": cols.payload_bytes}
                truncated = True
            else:
                payload = json.loads(_event_object_json(cols.payload_json, cols.sequence))
                payload_budget -= cols.payload_bytes
        views.append(
            EventView(
                sequence=cols.sequence,
                event_type=cols.event_type,
                run_id=cols.run_id,
                revision_id=cols.revision_id,
                source=cols.source,
                actor=cols.actor,
                payload=payload,
                payload_truncated=truncated,
            )
        )
    return tuple(views)


def _decode_role(value: str, *, record: str) -> ScheduledMessageRole:
    if value in ("system", "user"):
        return value
    raise StoredValueError(f"{record} has unknown role {value!r}", field="role", value=value)


def _decode_projection(row: Sequence[Any]) -> WindowProjectionRecord:
    cols = _ProjectionColumns(*row)
    return WindowProjectionRecord(
        session_id=cols.session_id,
        owner=cols.owner,
        covered_from_sequence=cols.covered_from_sequence,
        covered_to_sequence=cols.covered_to_sequence,
        replacement=cols.replacement,
        covered_bytes=cols.covered_bytes,
        dropped_bytes=cols.dropped_bytes,
        created_at=cols.created_at,
    )


def _decode_checkpoint(row: Sequence[Any]) -> Checkpoint:
    cols = _CheckpointColumns(*row)
    return Checkpoint(
        kind=_decode_closed_enum(CheckpointKind, cols.kind, field="kind", record="checkpoint"),
        revision_id=cols.revision_id,
        run_id=cols.run_id,
        last_event_sequence=cols.last_event_sequence,
        payload=own_json_object(json.loads(cols.payload_json)),
    )


def _decode_continuation(row: Sequence[Any]) -> ContinuationRecord:
    cols = _ContinuationColumns(*row)
    return ContinuationRecord(
        continuation_id=cols.continuation_id,
        owner=cols.owner,
        session_id=cols.session_id,
        source=cols.source,
        run_id=cols.run_id,
        revision_id=cols.revision_id,
        idempotency_key=cols.idempotency_key,
        status=_decode_closed_enum(ContinuationStatus, cols.status, field="status", record=f"continuation {cols.continuation_id!r}"),
        payload=own_json_object(json.loads(cols.payload_json)),
        created_at=cols.created_at,
        updated_at=cols.updated_at,
        root_id=cols.root_id,
        role=_decode_role(cols.role, record=f"continuation {cols.continuation_id!r}"),
    )


def _decode_background_action(row: Sequence[Any], *, status: ContinuationStatus | None = None) -> BackgroundActionRecord:
    cols = _BackgroundActionColumns(*row)
    authority = None if cols.authority_json is None else json.loads(cols.authority_json)
    if (
        not isinstance(authority, dict)
        or authority.keys() != {"visible_tools", "readonly", "revision_id"}
        or authority["revision_id"] != cols.revision_id
        or not isinstance(authority["visible_tools"], list)
    ):
        raise StoreConflict(f"background action {cols.action_id!r} has malformed captured tool-wait authority")
    return BackgroundActionRecord(
        action_id=cols.action_id,
        owner=cols.owner,
        session_id=cols.session_id,
        revision_id=cols.revision_id,
        idempotency_key=cols.idempotency_key,
        status=status or _decode_closed_enum(ContinuationStatus, cols.status, field="status", record=f"background action {cols.action_id!r}"),
        payload=json.loads(cols.payload_json),
        root_id=cols.root_id,
        root_action_budget=cols.root_action_budget,
        visible_tools=tuple(authority["visible_tools"]),
        readonly=authority["readonly"],
        error=cols.error,
    )


def _decode_plugin_state(row: Sequence[Any]) -> PluginStateRow:
    """Map one plugin_state row (payload already validated by the write that stored it)."""
    cols = _PluginStateColumns(*row)
    if cols.scope == "session":
        scope: StateScope = "session"
    elif cols.scope == "workspace":
        scope = "workspace"
    else:
        raise StoredValueError(f"plugin state for {cols.owner!r} has unknown scope {cols.scope!r}", field="scope", value=cols.scope)
    return PluginStateRow(
        owner=cols.owner,
        scope=scope,
        scope_key=cols.scope_key,
        payload=own_json_object(json.loads(cols.payload_json)),
        version=cols.version,
        schema_version=cols.schema_version,
        revision_id=cols.revision_id,
    )


def _decode_session_state_snapshot(row: Sequence[Any]) -> SessionStateSnapshotRow:
    cols = _SessionStateSnapshotColumns(*row)
    return SessionStateSnapshotRow(
        session_id=cols.session_id,
        owner=cols.owner,
        at_sequence=cols.at_sequence,
        version=cols.version,
        schema_version=cols.schema_version,
        revision_id=cols.revision_id,
        payload=own_json_object(json.loads(cols.payload_json)),
    )


def _decode_child_binding(row: Sequence[Any]) -> SessionChildBinding:
    cols = _SessionChildBindingColumns(*row)
    return SessionChildBinding(
        parent_session_id=cols.parent_session_id,
        logical_child_id=cols.logical_child_id,
        physical_child_id=cols.physical_child_id,
        source_child_id=cols.source_child_id,
        through_sequence=cols.through_sequence,
    )


def _decode_confirmation(row: Sequence[Any]) -> ActionConfirmationRecord:
    cols = _ConfirmationColumns(*row)
    return ActionConfirmationRecord(
        request_id=cols.request_id,
        session_id=cols.session_id,
        owner=cols.owner,
        command_name=cols.command_name,
        arguments=own_json_object(json.loads(cols.arguments_json)),
        revision_id=cols.revision_id,
        expected_state_version=cols.expected_state_version,
        ui_type=cols.ui_type,
        ui_data=own_json_object(json.loads(cols.ui_data_json)),
        status=_decode_closed_enum(ConfirmationStatus, cols.status, field="status", record=f"confirmation {cols.request_id!r}"),
        created_at=cols.created_at,
        decided_at=cols.decided_at,
    )


def _decode_budget(row: Sequence[Any]) -> PluginBudget:
    from ...sdk.services import PluginBudget

    cols = _BudgetColumns(*row)
    return PluginBudget(
        owner=cols.owner,
        since_sequence=cols.since_sequence,
        max_input_tokens=cols.max_input_tokens,
        max_output_tokens=cols.max_output_tokens,
        max_total_tokens=cols.max_total_tokens,
        max_cost_usd=cols.max_cost_usd,
        max_elapsed_seconds=cols.max_elapsed_seconds,
    )


def _decode_overlay(row: Sequence[Any]) -> SessionOverlayRecord:
    from ...sdk.services import OverlayState
    from ...sdk.services.common import validate_reasoning_effort

    cols = _OverlayColumns(*row)
    if cols.tier != "read-only":
        raise StoredValueError(f"unsupported overlay tier {cols.tier!r}", field="tier", value=cols.tier)
    effort: ProviderReasoningEffort | None = None
    if cols.reasoning_effort_override is not None:
        effort = validate_reasoning_effort(json.loads(cols.reasoning_effort_override), field_name="reasoning_effort_override")
    validated = OverlayState(tier="read-only", model=cols.model_override, reasoning_effort=effort)
    return SessionOverlayRecord(
        owner=cols.owner,
        tier=validated.tier,
        model_override=validated.model,
        reasoning_effort_override=validated.reasoning_effort,
        updated_at=cols.updated_at,
    )


def _decode_usage_event(row: Sequence[Any]) -> ProviderUsageEventRow:
    """Map one projected provider usage event row without full payload decoding."""
    cols = _UsageEventColumns(*row)
    usage_json = cols.usage_json if isinstance(cols.usage_json, str) else None
    return ProviderUsageEventRow(
        sequence=cols.sequence,
        event_type=cols.event_type,
        dispatch_sequence=cols.dispatch_sequence,
        elapsed_ms=cols.elapsed_ms,
        cost_usd=cols.cost_usd,
        usage_type=cols.usage_type,
        usage_json=usage_json,
        result_type=cols.result_type,
    )


def _decode_waiting_ask(row: Sequence[Any]) -> WaitingAskPark:
    """Map one live ask binding, refusing a checkpoint whose binding columns are malformed."""
    cols = _WaitingAskColumns(*row)
    if type(cols.ask_sequence) is not int or cols.ask_sequence < 1 or not cols.ask_request_id:
        raise StoreConflict(f"session {cols.session_id!r} holds a malformed live ask binding")
    return WaitingAskPark(
        session_id=cols.session_id,
        run_id=cols.run_id,
        revision_id=cols.revision_id,
        ask_sequence=cols.ask_sequence,
        ask_request_id=cols.ask_request_id,
        checkpoint_sequence=cols.checkpoint_sequence,
    )


def _continuation_kind(payload: Mapping[str, object]) -> str | None:
    """Derive the indexable child-message kind; non-text kinds stay invisible, never loud.

    Model payloads are arbitrary JSON: only a text kind can ever match the child
    filters, so anything else maps to NULL exactly like a missing key.
    """
    kind = payload.get("kind")
    return kind if isinstance(kind, str) else None


def _checkpoint_index_values(payload: Mapping[str, object]) -> tuple[str | None, int | None, int | None, str | None]:
    """Derive the indexed checkpoint columns from the payload dict; wrong types fail loudly."""
    root_value = payload.get("root_id")
    if root_value is None:
        root_id: str | None = None
    elif isinstance(root_value, str):
        root_id = root_value
    else:
        raise ValueError("checkpoint root_id must be text or null")
    approval_value = payload.get("approval_sequence")
    if approval_value is None:
        approval: int | None = None
    elif type(approval_value) is int:
        approval = approval_value
    else:
        raise ValueError("checkpoint approval_sequence must be an integer or null")
    ask_sequence_value = payload.get("ask_sequence")
    if ask_sequence_value is None:
        ask_sequence: int | None = None
    elif type(ask_sequence_value) is int:
        ask_sequence = ask_sequence_value
    else:
        raise ValueError("checkpoint ask_sequence must be an integer or null")
    ask_request_value = payload.get("ask_request_id")
    if ask_request_value is None:
        ask_request_id: str | None = None
    elif isinstance(ask_request_value, str):
        ask_request_id = ask_request_value
    else:
        raise ValueError("checkpoint ask_request_id must be text or null")
    return (root_id, approval, ask_sequence, ask_request_id)
