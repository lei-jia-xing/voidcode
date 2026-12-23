"""Compaction plugin: manages session context window projection and token compaction."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import ClassVar, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from voidcode.capabilities.context_queries import CompactionTotals, PrePruneStats
from voidcode.capabilities.model_roles import resolve_role_model
from voidcode.capabilities.plugin_state import PluginStateStore, require_keys
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandPresentation, CommandResult, PydanticCommand, SlashEntry
from voidcode.sdk.hooks import ContextOverflowContext, PluginFact, RunFinishedFact, UsageFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import SessionForkContext, parse_plugin_config
from voidcode.sdk.services import HistoryServices, PluginServices, StateServices, ToolServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.transcript import ContextRecord

from .projection import (
    DEFAULT_KEEP_RECENT_TOKENS,
    PrePruneSummary,
    ProjectionPlan,
    SummaryKind,
    clip_summary_text,
    effective_trigger_input_tokens,
    estimate_stored_context_tokens,
    measured_dispatch_input_tokens,
    plan_projection,
    render_model_replacement,
    resolve_compaction_budget,
    should_compact,
    summary_prompt,
)

SCHEMA_VERSION = 3
#: STABLE cumulative fact: staged via ``services.stage_event`` as
#: ``plugin.compaction.context_compacted``, one event per applied projection (threshold or
#: manual) carrying core-measured accounting. Consumers count these events for the cumulative
#: total; ``window_projection()`` is latest-only and never a substitute.
CONTEXT_COMPACTED_EVENT = "context_compacted"
#: Source records per prefix page; the reader pages until the session end, with no fixed cap.
_EVENT_PAGE_SIZE = 600

_STATE_KEYS: frozenset[str] = frozenset({"schema_version", "cursor_sequence", "last_projection", "cumulative"})
_PROJECTION_KEYS: frozenset[str] = frozenset(
    {
        "covered_from_sequence",
        "covered_to_sequence",
        "covered_bytes",
        "dropped_bytes",
        "summary_kind",
        "covered_events",
        "replacement_bytes",
        "reason",
        "pre_prune",
    }
)

ProjectionReason = Literal["threshold", "manual", "overflow"]
ProjectionOutcomeReason = ProjectionReason | Literal["nothing_new_to_cover"]
CompactReceiptReason = ProjectionOutcomeReason | Literal["no_events"]


def pre_prune_stats(summary: PrePruneSummary) -> PrePruneStats:
    """Convert internal pruning summary dataclass into durable public stats."""
    return PrePruneStats(
        superseded_reads_pruned=summary.superseded_reads_pruned,
        cache_protected_skips=summary.cache_protected_skips,
        shaken_results=summary.shaken_results,
        shaken_blocks=summary.shaken_blocks,
        pruned_tokens_saved=summary.pruned_tokens_saved,
        shaken_tokens_saved=summary.shaken_tokens_saved,
        estimated_tokens_saved=summary.estimated_tokens_saved,
    )


# --- Durable session state ---


@dataclass(frozen=True, slots=True)
class LastProjection:
    """The core-measured accounting of the projection this plugin most recently declared."""

    covered_from_sequence: int
    covered_to_sequence: int
    covered_bytes: int
    dropped_bytes: int
    summary_kind: SummaryKind
    covered_events: int = 0
    replacement_bytes: int = 0
    reason: ProjectionReason = "threshold"
    pre_prune: PrePruneStats = PrePruneStats()

    def to_payload(self) -> dict[str, object]:
        return {
            "covered_from_sequence": self.covered_from_sequence,
            "covered_to_sequence": self.covered_to_sequence,
            "covered_bytes": self.covered_bytes,
            "dropped_bytes": self.dropped_bytes,
            "summary_kind": self.summary_kind,
            "covered_events": self.covered_events,
            "replacement_bytes": self.replacement_bytes,
            "reason": self.reason,
            "pre_prune": self.pre_prune.as_payload(),
        }


@dataclass(frozen=True, slots=True)
class CompactionState:
    """This plugin's session-scope state: cursor, latest projection, and cumulative savings."""

    cursor_sequence: int = 0
    last_projection: LastProjection | None = None
    cumulative: CompactionTotals = CompactionTotals()

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "cursor_sequence": self.cursor_sequence,
            "last_projection": None if self.last_projection is None else self.last_projection.to_payload(),
            "cumulative": self.cumulative.as_payload(),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CompactionState:
        require_keys(
            payload,
            _STATE_KEYS,
            unknown=lambda extra: f"compaction state has unsupported field: {extra[0]}",
            missing=lambda absent: f"compaction state is missing field: {absent[0]}",
        )
        if type(payload["schema_version"]) is not int or payload["schema_version"] != SCHEMA_VERSION:
            raise ValueError(f"compaction state schema_version must be {SCHEMA_VERSION}")
        return CompactionState(
            cursor_sequence=_non_negative_int(payload["cursor_sequence"], field="cursor_sequence"),
            last_projection=_projection_from_payload(payload["last_projection"]),
            cumulative=CompactionTotals.from_payload(payload["cumulative"], label="compaction state cumulative"),
        )


def _non_negative_int(value: object, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"compaction state field '{field}' must be a non-negative integer")
    return value


def _projection_reason(value: object) -> ProjectionReason:
    if value == "threshold":
        return "threshold"
    if value == "manual":
        return "manual"
    if value == "overflow":
        return "overflow"
    raise ValueError("compaction last_projection reason must be 'threshold', 'manual', or 'overflow'")


def _projection_from_payload(raw: object) -> LastProjection | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("compaction state last_projection must be an object or null")
    unknown = sorted(set(raw) - _PROJECTION_KEYS)
    if unknown:
        raise ValueError(f"compaction last_projection has unsupported field: {unknown[0]}")
    missing = sorted(_PROJECTION_KEYS - set(raw))
    if missing:
        raise ValueError(f"compaction last_projection is missing field: {missing[0]}")
    if raw["summary_kind"] != "model":
        raise ValueError("compaction last_projection summary_kind must be 'model'")
    return LastProjection(
        covered_from_sequence=_non_negative_int(raw["covered_from_sequence"], field="covered_from_sequence"),
        covered_to_sequence=_non_negative_int(raw["covered_to_sequence"], field="covered_to_sequence"),
        covered_bytes=_non_negative_int(raw["covered_bytes"], field="covered_bytes"),
        dropped_bytes=_non_negative_int(raw["dropped_bytes"], field="dropped_bytes"),
        summary_kind="model",
        covered_events=_non_negative_int(raw["covered_events"], field="covered_events"),
        replacement_bytes=_non_negative_int(raw["replacement_bytes"], field="replacement_bytes"),
        reason=_projection_reason(raw["reason"]),
        pre_prune=PrePruneStats.from_payload(raw["pre_prune"], label="compaction last_projection pre_prune"),
    )


def _store(services: StateServices) -> PluginStateStore[CompactionState]:
    return PluginStateStore(services, parse=CompactionState.from_payload, serialize=CompactionState.to_payload, empty=CompactionState)


# --- Configuration (strict) ---


class CompactionConfig(BaseModel):
    """The compaction knobs, resolved from the plugin's configuration block.

    ``threshold_tokens=0`` is the explicit "off" spelling (it never becomes a one-token
    gate). An explicit reserve must fit below an explicit threshold; the resolver refuses
    the contradiction instead of silently collapsing the trigger to ``1``.
    """

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    enabled: bool = True
    threshold_tokens: int | None = Field(default=None, ge=0)
    reserve_tokens: int | None = Field(default=None, ge=0)
    keep_recent_tokens: int = Field(default=DEFAULT_KEEP_RECENT_TOKENS, ge=0)

    @model_validator(mode="after")
    def _reserve_fits_below_an_explicit_threshold(self) -> CompactionConfig:
        if self.threshold_tokens and self.reserve_tokens is not None and self.reserve_tokens >= self.threshold_tokens:
            raise ValueError("reserve_tokens must be smaller than threshold_tokens")
        return self


def parse_compaction_config(config: Mapping[str, object] | None) -> CompactionConfig:
    """Validate one plugin configuration block; an unknown key is an error, never ignored."""
    return parse_plugin_config(config, "compaction", CompactionConfig)


@dataclass(frozen=True, slots=True)
class ProjectionOutcome:
    """Result of one projection attempt, reported in the core's own terms."""

    status: Literal["projected", "noop"]
    reason: ProjectionOutcomeReason
    covered_from_sequence: int | None = None
    covered_to_sequence: int | None = None
    covered_bytes: int | None = None
    dropped_bytes: int | None = None
    covered_events: int | None = None
    summary_kind: SummaryKind | None = None
    measured_input_tokens: int | None = None
    pre_prune: PrePruneSummary | None = None

    @property
    def accounting(self) -> _ProjectionAccounting:
        return {
            "covered_from_sequence": self.covered_from_sequence,
            "covered_to_sequence": self.covered_to_sequence,
            "covered_bytes": self.covered_bytes,
            "dropped_bytes": self.dropped_bytes,
            "covered_events": self.covered_events,
            "summary_kind": self.summary_kind,
        }


def _read_window(services: HistoryServices) -> tuple[tuple[ContextRecord, ...], bool]:
    """Read the complete committed prefix in prefix-certified pages, in order.

    Every page's records start after the previous page's last sequence. A page that does
    not reach the session end must contain records and advance the cursor; otherwise this
    raises rather than silently truncating the prefix. The returned flag is the last
    page's ``reached_end`` (true for every completed read).
    """
    records: list[ContextRecord] = []
    after_sequence = 0
    while True:
        page = services.read_context_history(after_sequence=after_sequence, limit=_EVENT_PAGE_SIZE)
        records.extend(page.records)
        if page.reached_end:
            return tuple(records), True
        if not page.records:
            raise ValueError("context history paging reached no records before the session end")
        next_after = page.records[-1].sequence
        if next_after <= after_sequence:
            raise ValueError("context history paging did not advance")
        after_sequence = next_after


def _replacement_text(services: ToolServices, plan: ProjectionPlan, *, focus: str | None = None) -> str:
    """The replacement: the model's summary, or a loud failure when it cannot be produced.

    A failed, blank, or unshrinkable answer raises ``ValueError``: there is no second lane to
    fall back to. (The legacy 60s bound is the seam's own here: ``services.model_query``
    carries no timeout argument, so the core's RPC timeout is the only bound available.)
    """
    role_model = resolve_role_model(services, "compaction", "smol")
    answer = clip_summary_text(services.model_query(summary_prompt(plan, focus=focus), model=role_model))
    if answer is None:
        raise ValueError("the model summary was blank")
    replacement = render_model_replacement(answer)
    if len(replacement.encode("utf-8")) >= plan.covered_bytes:
        raise ValueError(
            f"the model replacement ({len(replacement.encode('utf-8'))} bytes) would not shrink the covered prefix ({plan.covered_bytes} bytes)"
        )
    return replacement


def _measured_projection(services: StateServices) -> tuple[int, int]:
    """Read back the projection the core just verified and take its measured accounting."""
    row = services.window_projection()
    if not isinstance(row, Mapping):
        raise ValueError("the core recorded no window projection for this session")
    covered_bytes = row.get("covered_bytes")
    dropped_bytes = row.get("dropped_bytes")
    if not isinstance(covered_bytes, int) or not isinstance(dropped_bytes, int):
        raise ValueError("the recorded window projection carries no measured accounting")
    return covered_bytes, dropped_bytes


def apply_projection(
    services: PluginServices,
    *,
    state: CompactionState,
    version: int,
    config: CompactionConfig,
    reason: ProjectionReason,
    events: Sequence[ContextRecord],
    reached_end: bool,
    measured_input_tokens: int | None,
    keep_recent_tokens_override: int | None = None,
    focus: str | None = None,
) -> ProjectionOutcome:
    """Plan, guard, summarize, declare and record one projection.

    The summary is the replacement: when it cannot shrink the prefix the projection raises
    instead of being sent for the core to reject, and the core's measured numbers -- not
    this plugin's plan -- are what the staged event and the state record.
    """
    keep_recent = config.keep_recent_tokens if keep_recent_tokens_override is None else keep_recent_tokens_override
    plan = plan_projection(
        events,
        previous_covered_to_sequence=None if state.last_projection is None else state.last_projection.covered_to_sequence,
        keep_recent_tokens=keep_recent,
        reached_end=reached_end,
    )
    if plan is None:
        return ProjectionOutcome(status="noop", reason="nothing_new_to_cover", measured_input_tokens=measured_input_tokens)
    replacement = _replacement_text(services, plan, focus=focus)
    replacement_bytes = len(replacement.encode("utf-8"))
    services.project_window(
        covered_from_sequence=plan.covered_from_sequence,
        covered_to_sequence=plan.covered_to_sequence,
        replacement=replacement,
    )
    covered_bytes, dropped_bytes = _measured_projection(services)
    outcome = ProjectionOutcome(
        status="projected",
        reason=reason,
        covered_from_sequence=plan.covered_from_sequence,
        covered_to_sequence=plan.covered_to_sequence,
        covered_bytes=covered_bytes,
        dropped_bytes=dropped_bytes,
        covered_events=plan.covered_event_count,
        summary_kind="model",
        measured_input_tokens=measured_input_tokens,
        pre_prune=plan.pre_prune,
    )
    pre_prune = pre_prune_stats(plan.pre_prune)
    prev_total = state.cumulative
    prev_pre = prev_total.pre_prune
    next_cumulative = CompactionTotals(
        compaction_count=prev_total.compaction_count + 1,
        manual_count=prev_total.manual_count + (1 if reason == "manual" else 0),
        threshold_count=prev_total.threshold_count + (1 if reason in ("threshold", "overflow") else 0),
        covered_bytes=prev_total.covered_bytes + covered_bytes,
        dropped_bytes=prev_total.dropped_bytes + dropped_bytes,
        replacement_bytes=prev_total.replacement_bytes + replacement_bytes,
        pre_prune=PrePruneStats(
            superseded_reads_pruned=prev_pre.superseded_reads_pruned + pre_prune.superseded_reads_pruned,
            cache_protected_skips=prev_pre.cache_protected_skips + pre_prune.cache_protected_skips,
            shaken_results=prev_pre.shaken_results + pre_prune.shaken_results,
            shaken_blocks=prev_pre.shaken_blocks + pre_prune.shaken_blocks,
            pruned_tokens_saved=prev_pre.pruned_tokens_saved + pre_prune.pruned_tokens_saved,
            shaken_tokens_saved=prev_pre.shaken_tokens_saved + pre_prune.shaken_tokens_saved,
            estimated_tokens_saved=prev_pre.estimated_tokens_saved + pre_prune.estimated_tokens_saved,
        ),
    )
    tip = max(state.cursor_sequence, events[-1].sequence)
    projected = CompactionState(
        cursor_sequence=tip,
        last_projection=LastProjection(
            covered_from_sequence=plan.covered_from_sequence,
            covered_to_sequence=plan.covered_to_sequence,
            covered_bytes=covered_bytes,
            dropped_bytes=dropped_bytes,
            summary_kind="model",
            covered_events=plan.covered_event_count,
            replacement_bytes=replacement_bytes,
            reason=reason,
            pre_prune=pre_prune,
        ),
        cumulative=next_cumulative,
    )
    _store(services).save(projected, version)
    services.stage_event(
        CONTEXT_COMPACTED_EVENT,
        {
            **outcome.accounting,
            "reason": reason,
            "measured_input_tokens": measured_input_tokens,
            "replacement_bytes": replacement_bytes,
            "pre_prune": pre_prune.as_payload(),
        },
    )
    saved_kib = dropped_bytes / 1024.0
    services.emit_notice(
        f"Compacted {plan.covered_event_count} events ({reason}; -{saved_kib:.1f} KiB).",
        level="info",
        ephemeral=False,
    )
    return outcome


def compaction_overflow_handler(
    overflow: ContextOverflowContext,
    context: ToolContext,
    services: PluginServices,
    *,
    config: CompactionConfig,
    on_update: Callable[[str], None] | None = None,
) -> bool:
    """Emergency context-overflow recovery: shrink the covered prefix so Core can retry once."""
    _ = (overflow, context)
    if not config.enabled:
        return False
    state, version = _store(services).load()
    events, reached_end = _read_window(services)
    if not events:
        return False
    previous_covered = None if state.last_projection is None else state.last_projection.covered_to_sequence
    measured_input = effective_trigger_input_tokens(
        wire_tokens=measured_dispatch_input_tokens(events),
        stored_estimate=estimate_stored_context_tokens(events, previous_covered_to_sequence=previous_covered),
    )
    emergency_tail = min(config.keep_recent_tokens, max(2_000, config.keep_recent_tokens // 4))
    candidates = (emergency_tail, 0) if emergency_tail > 0 else (0,)
    last_error: ValueError | None = None
    for keep_recent in candidates:
        try:
            outcome = apply_projection(
                services,
                state=state,
                version=version,
                config=config,
                reason="overflow",
                events=events,
                reached_end=reached_end,
                measured_input_tokens=measured_input,
                keep_recent_tokens_override=keep_recent,
            )
        except ValueError as exc:
            last_error = exc
            continue
        if outcome.status == "projected":
            if on_update is not None:
                on_update(services.session_info().session_id)
            return True
    if last_error is not None:
        raise last_error
    return False


# --- Observation ---


def compaction_observer(
    fact: PluginFact,
    context: ToolContext,
    services: PluginServices,
    *,
    config: CompactionConfig,
    on_update: Callable[[str], None] | None = None,
) -> None:
    """Project the covered prefix once the newest dispatch's measured prompt crossed the gate.

    ``usage`` is the per-dispatch measurement and the timely trigger; its budget basis is the
    dispatch's persisted effective input limit (``UsageFact.input_limit_tokens``), so no live
    catalog probe or guessed window is involved. ``run_finished`` catches the end of a run,
    where the newest dispatch in the window supplies the measurement, but it has no allocation
    of its own and therefore stays unsized unless an explicit ``threshold_tokens`` is set.
    A model summary that fails, comes back blank, or would not shrink the prefix raises, so
    the core records an owned ``core.observer_error`` instead of the observation silently
    doing nothing.
    """
    _ = context
    if not isinstance(fact, (UsageFact, RunFinishedFact)):
        return
    if on_update is not None:
        on_update(fact.session_id)
    if not config.enabled:
        return
    context_window = (fact.context_window or fact.input_limit_tokens) if isinstance(fact, UsageFact) else None
    budget = resolve_compaction_budget(
        context_window,
        threshold_tokens=config.threshold_tokens,
        reserve_tokens=config.reserve_tokens,
    )
    if budget.trigger_tokens <= 0:
        # An unsized gate can never fire. Do not read the session prefix just to measure a
        # value that cannot justify a projection (run_finished has no report of its own).
        return
    wire_tokens: int | None = None
    core_stored_estimate: int | None = None
    if isinstance(fact, UsageFact):
        wire_tokens = None if fact.usage is None else fact.usage.input_tokens
        if wire_tokens is None:
            # Unknown wire usage never compacts.
            return
        core_stored_estimate = fact.stored_estimate_tokens
        if core_stored_estimate is not None:
            quick_measured = effective_trigger_input_tokens(wire_tokens=wire_tokens, stored_estimate=core_stored_estimate)
            if not should_compact(quick_measured, budget):
                return
    state, version = _store(services).load()
    if state.last_projection is not None and fact.event_sequence <= state.cursor_sequence:
        return
    events, reached_end = _read_window(services)
    if not events:
        return
    tip = events[-1].sequence
    if state.last_projection is not None and tip <= state.cursor_sequence:
        # This plugin already acted on this tip: re-reading it can only repeat that decision.
        return
    previous_covered = None if state.last_projection is None else state.last_projection.covered_to_sequence
    history_stored = estimate_stored_context_tokens(events, previous_covered_to_sequence=previous_covered)
    if not isinstance(fact, UsageFact):
        # The end of a run has no report of its own: the newest dispatch in the window supplies
        # wire tokens, guarded by the unshrunk stored estimate.
        wire_tokens = measured_dispatch_input_tokens(events)
    stored_estimate = history_stored if core_stored_estimate is None else max(core_stored_estimate, history_stored)
    measured = effective_trigger_input_tokens(wire_tokens=wire_tokens, stored_estimate=stored_estimate)
    if not should_compact(measured, budget):
        return
    apply_projection(
        services,
        state=state,
        version=version,
        config=config,
        reason="threshold",
        events=events,
        reached_end=reached_end,
        measured_input_tokens=measured,
    )


# --- Command: the manual compaction ---


class _ProjectionAccounting(TypedDict):
    # The four window-projection fields are read back from core-owned JSON and echoed.
    covered_from_sequence: object
    covered_to_sequence: object
    covered_bytes: object
    dropped_bytes: object
    covered_events: int | None
    summary_kind: SummaryKind | None


class CompactReceipt(TypedDict):
    noop: bool
    reason: CompactReceiptReason
    covered_from_sequence: NotRequired[object]
    covered_to_sequence: NotRequired[object]
    covered_bytes: NotRequired[object]
    dropped_bytes: NotRequired[object]
    covered_events: NotRequired[int | None]
    summary_kind: NotRequired[SummaryKind | None]
    measured_input_tokens: NotRequired[int | None]


def _row_accounting(row: Mapping[str, object] | None) -> _ProjectionAccounting:
    """The accounting of the projection in force, or empty fields when there is none."""
    if not isinstance(row, Mapping):
        return {
            "covered_from_sequence": None,
            "covered_to_sequence": None,
            "covered_bytes": None,
            "dropped_bytes": None,
            "covered_events": None,
            "summary_kind": None,
        }
    return {
        "covered_from_sequence": row.get("covered_from_sequence"),
        "covered_to_sequence": row.get("covered_to_sequence"),
        "covered_bytes": row.get("covered_bytes"),
        "dropped_bytes": row.get("dropped_bytes"),
        "covered_events": None,
        "summary_kind": None,
    }


def _compact_receipt(*, output: str, data: CompactReceipt) -> CommandResult:
    rows = [{"label": "Result", "value": "Nothing new to compact" if data["noop"] else "Compacted"}]
    labels = (
        ("reason", "Reason"),
        ("covered_from_sequence", "First covered event"),
        ("covered_to_sequence", "Last covered event"),
        ("covered_bytes", "Covered bytes"),
        ("dropped_bytes", "Dropped bytes"),
        ("summary_kind", "Summary source"),
        ("measured_input_tokens", "Measured input tokens"),
    )
    rows.extend({"label": label, "value": "Unknown" if data.get(key) is None else str(data[key])} for key, label in labels)
    return CommandResult(
        status="ok",
        output=output,
        data=data,
        presentation=CommandPresentation(title="Conversation compaction", view_type="fields", data={"rows": rows}),
    )


class _CompactArguments(Arguments):
    focus: str | None = Field(default=None, max_length=2000, description="Optional details or constraints to preserve in the summary.")


class CompactCommand(PydanticCommand[_CompactArguments]):
    """``/compact``: project the covered prefix on demand and report the core's accounting."""

    args_model = _CompactArguments

    def __init__(self, config: CompactionConfig, *, on_update: Callable[[str], None] | None = None) -> None:
        self._config = config
        self._on_update = on_update

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="compact",
        description="Summarize the covered conversation prefix into one system message.",
        # The projection is session state the core owns; the command declares it as such.
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=True,
        entry=SlashEntry(path=("compact",), argument="focus"),
    )

    def invoke_args(self, args: _CompactArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        state, version = _store(services).load()
        events, reached_end = _read_window(services)
        if not events:
            return _compact_receipt(
                output="Nothing to compact: this session has no committed events.",
                data={"noop": True, "reason": "no_events"},
            )
        previous_covered = None if state.last_projection is None else state.last_projection.covered_to_sequence
        measured_input = effective_trigger_input_tokens(
            wire_tokens=measured_dispatch_input_tokens(events),
            stored_estimate=estimate_stored_context_tokens(events, previous_covered_to_sequence=previous_covered),
        )
        outcome = apply_projection(
            services,
            state=state,
            version=version,
            config=self._config,
            reason="manual",
            events=events,
            reached_end=reached_end,
            measured_input_tokens=measured_input,
            focus=args.focus,
        )
        if outcome.status == "projected":
            if self._on_update is not None:
                self._on_update(services.session_info().session_id)
            return _compact_receipt(
                output=(
                    f"Compacted events {outcome.covered_from_sequence}-{outcome.covered_to_sequence}: "
                    f"{outcome.covered_bytes} bytes covered -> {outcome.dropped_bytes} dropped ({outcome.summary_kind} summary)."
                ),
                data={"noop": False, "reason": outcome.reason, **outcome.accounting, "measured_input_tokens": outcome.measured_input_tokens},
            )
        current = _row_accounting(services.window_projection())
        if current["covered_bytes"] is None:
            return _compact_receipt(
                output="Nothing new to compact: the visible prefix has no newly coverable batch boundary.",
                data={"noop": True, "reason": outcome.reason, **current, "summary_kind": None, "covered_events": None},
            )
        return _compact_receipt(
            output=(
                f"Nothing new to compact: the projection in force covers events {current['covered_from_sequence']}-"
                f"{current['covered_to_sequence']} ({current['covered_bytes']} bytes -> {current['dropped_bytes']} dropped)."
            ),
            data={
                "noop": True,
                "reason": outcome.reason,
                **current,
                "summary_kind": None if state.last_projection is None else state.last_projection.summary_kind,
                "covered_events": None,
            },
        )


def prepare_compaction_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Pure deactivation transform: clear the coverage that no longer exists.

    The live projection row is core-owned and the activation transaction deletes it (the raw
    window becomes visible again). Keeping ``last_projection`` would leave the parked state
    describing a row that no longer exists: on re-enable, plan_projection would demand a new
    provider-visible event beyond that stale coverage and manual compaction could no-op with
    nothing to cover. The cursor is harmless bookkeeping and survives; the projection
    accounting does not.
    """
    _ = (scope, scope_key, tip_sequence)
    return {**state, "last_projection": None}


def prepare_compaction_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Keep projection state when its covered range ends at or before ``through_sequence``."""
    if not state:
        return state
    last = state.get("last_projection")
    if isinstance(last, Mapping):
        covered_to = last.get("covered_to_sequence")
        if isinstance(covered_to, int) and not isinstance(covered_to, bool) and covered_to > fork_context.through_sequence:
            return {**state, "last_projection": None}
    return state


__all__ = [
    "CONTEXT_COMPACTED_EVENT",
    "DEFAULT_KEEP_RECENT_TOKENS",
    "SCHEMA_VERSION",
    "CompactCommand",
    "CompactionConfig",
    "CompactionState",
    "LastProjection",
    "ProjectionOutcome",
    "apply_projection",
    "compaction_observer",
    "compaction_overflow_handler",
    "parse_compaction_config",
    "pre_prune_stats",
    "prepare_compaction_deactivation",
    "prepare_compaction_fork",
]
