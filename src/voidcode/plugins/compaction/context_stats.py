"""Read-only context window telemetry, segment breakdown, and compaction savings views."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from voidcode.capabilities.context_queries import (
    CompactionGateStats,
    CompactionReasonLiteral,
    CompactionSnapshotStats,
    ContextSegmentBreakdown,
    ContextSegmentCategory,
    ContextStatsReport,
    ContextWindowTelemetry,
    PrePruneStats,
    ToolContextSlice,
)
from voidcode.sdk.hooks import UsageFact, WindowSegment
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.services import HistoryServices, PluginServices
from voidcode.sdk.transcript import ContextRecord, TranscriptDispatch, TranscriptInterrupted, TranscriptTool

from .compaction_plugin import (
    CompactionConfig,
    _read_window,
    _store,
)
from .projection import (
    effective_trigger_input_tokens,
    estimate_stored_context_tokens,
    measured_tokens_per_character,
    resolve_compaction_budget,
)
from .pruning import (
    DEFAULT_CACHE_WARM_SUFFIX_TOKENS,
    DEFAULT_SHAKE_PROTECT_TOKENS,
    estimate_record_tokens,
    prune_superseded_reads,
    shake_records,
)

_FACT_PAGE_SIZE = 200
_MAX_TOP_TOOLS = 7


class ContextStatsCache:
    """In-runtime session snapshot cache used by read-only ``context.stats`` queries."""

    def __init__(self) -> None:
        self._by_session: dict[str, ContextStatsReport] = {}

    def get(self, session_id: str) -> ContextStatsReport | None:
        return self._by_session.get(session_id)

    def put(self, session_id: str, report: ContextStatsReport) -> None:
        self._by_session[session_id] = report

    def invalidate(self, session_id: str) -> None:
        self._by_session.pop(session_id, None)

    def clear(self) -> None:
        self._by_session.clear()


def _read_turn_usage_facts(services: HistoryServices) -> tuple[UsageFact, ...]:
    facts: list[UsageFact] = []
    after_sequence = 0
    while True:
        page = services.read_facts(after_sequence=after_sequence, limit=_FACT_PAGE_SIZE)
        for item in page.facts:
            if isinstance(item, UsageFact) and item.source == "turn":
                facts.append(item)
        if not page.has_more:
            return tuple(facts)
        if page.next_sequence <= after_sequence:
            raise ValueError("context stats fact paging did not advance")
        after_sequence = page.next_sequence


def _nonneg_int_or_none(row: Mapping[str, object] | None, key: str) -> int | None:
    if row is None:
        return None
    val = row.get(key)
    return val if type(val) is int and val >= 0 else None


@dataclass(slots=True)
class _SegmentAcc:
    category: ContextSegmentCategory
    label: str
    count: int = 0
    characters: int = 0
    reasoning_characters: int = 0
    image_bytes: int = 0


@dataclass(slots=True)
class _ToolAcc:
    tool_name: str
    calls: int = 0
    characters: int = 0
    image_count: int = 0
    image_bytes: int = 0
    unknown_images: bool = False


def _share_percent(part: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round((part / total) * 100.0, 1)


def _est_tokens(chars: int, rate: float | None, *, include_estimate: bool) -> int | None:
    if not include_estimate or rate is None or rate <= 0.0:
        return None
    if chars <= 0:
        return 0
    return max(1, round(chars * rate))


def _segment_breakdown(
    segments: Sequence[WindowSegment],
    *,
    tool_schema_characters: int,
    tool_count: int,
    total_characters: int,
    rate: float | None,
    unknown_images: bool,
    total_images: int | None,
) -> tuple[tuple[ContextSegmentBreakdown, ...], tuple[ToolContextSlice, ...], int]:
    include_estimate = rate is not None and rate > 0.0 and not unknown_images and total_images == 0

    buckets: dict[ContextSegmentCategory, _SegmentAcc] = {
        "tools_schema": _SegmentAcc("tools_schema", "Tools Schema", count=tool_count, characters=tool_schema_characters),
        "system_static": _SegmentAcc("system_static", "System (Static & Summary)"),
        "system_dynamic": _SegmentAcc("system_dynamic", "System (Dynamic Tail)"),
        "user": _SegmentAcc("user", "User Messages"),
        "assistant": _SegmentAcc("assistant", "Assistant Turns"),
        "tool_results": _SegmentAcc("tool_results", "Tool Results"),
        "images": _SegmentAcc("images", "Images"),
    }
    tools_by_name: dict[str, _ToolAcc] = {}
    total_image_bytes = 0

    for seg in segments:
        if seg.role == "system":
            key: ContextSegmentCategory = "system_dynamic" if seg.cache_scope == "dynamic" else "system_static"
            acc = buckets[key]
            acc.count += 1
            acc.characters += seg.characters
        elif seg.role == "user":
            acc = buckets["user"]
            acc.count += 1
            acc.characters += seg.characters
        elif seg.role == "assistant":
            acc = buckets["assistant"]
            acc.count += 1
            acc.characters += seg.characters
            acc.reasoning_characters += seg.reasoning_characters
        elif seg.role == "tool":
            acc = buckets["tool_results"]
            acc.count += 1
            acc.characters += seg.characters
            tname = seg.tool_name or "unknown"
            tacc = tools_by_name.get(tname)
            if tacc is None:
                tacc = _ToolAcc(tname)
                tools_by_name[tname] = tacc
            tacc.calls += 1
            tacc.characters += seg.characters
            if seg.image_count is None or seg.image_bytes is None:
                tacc.unknown_images = True
            else:
                tacc.image_count += seg.image_count
                tacc.image_bytes += seg.image_bytes
        if seg.image_count is not None and seg.image_count > 0:
            img_acc = buckets["images"]
            img_acc.count += seg.image_count
            seg_bytes = seg.image_bytes or 0
            img_acc.image_bytes += seg_bytes
            total_image_bytes += seg_bytes

    ordered_keys: list[ContextSegmentCategory] = [
        "tools_schema",
        "system_static",
        "system_dynamic",
        "user",
        "assistant",
        "tool_results",
    ]
    if buckets["images"].count > 0 or unknown_images:
        ordered_keys.append("images")

    breakdown: list[ContextSegmentBreakdown] = []
    for key in ordered_keys:
        acc = buckets[key]
        if key == "images":
            breakdown.append(
                ContextSegmentBreakdown(
                    category="images",
                    label=acc.label,
                    count=acc.count,
                    characters=0,
                    image_bytes=acc.image_bytes,
                    share_percent=None,
                    estimated_tokens=None,
                )
            )
            continue
        tok_chars = acc.characters + acc.reasoning_characters if key == "assistant" else acc.characters
        breakdown.append(
            ContextSegmentBreakdown(
                category=key,
                label=acc.label,
                count=acc.count,
                characters=acc.characters,
                reasoning_characters=acc.reasoning_characters,
                image_bytes=0,
                share_percent=_share_percent(acc.characters, total_characters),
                estimated_tokens=_est_tokens(tok_chars, rate, include_estimate=include_estimate),
            )
        )

    sorted_tools = sorted(tools_by_name.values(), key=lambda item: (-item.characters, -item.calls, item.tool_name))
    top_tools: list[ToolContextSlice] = []
    for item in sorted_tools[:_MAX_TOP_TOOLS]:
        top_tools.append(
            ToolContextSlice(
                tool_name=item.tool_name,
                calls=item.calls,
                characters=item.characters,
                image_count=None if item.unknown_images else item.image_count,
                image_bytes=None if item.unknown_images else item.image_bytes,
                share_percent=_share_percent(item.characters, total_characters),
            )
        )
    if len(sorted_tools) > _MAX_TOP_TOOLS:
        rem = sorted_tools[_MAX_TOP_TOOLS:]
        rem_calls = sum(item.calls for item in rem)
        rem_chars = sum(item.characters for item in rem)
        rem_unknown = any(item.unknown_images for item in rem)
        top_tools.append(
            ToolContextSlice(
                tool_name="other tools",
                calls=rem_calls,
                characters=rem_chars,
                image_count=None if rem_unknown else sum(item.image_count for item in rem),
                image_bytes=None if rem_unknown else sum(item.image_bytes for item in rem),
                share_percent=_share_percent(rem_chars, total_characters),
            )
        )
    return tuple(breakdown), tuple(top_tools), total_image_bytes


def collect_context_stats(services: PluginServices, config: CompactionConfig) -> ContextStatsReport:
    """Assemble current context window breakdown, cache metrics, and compaction savings."""
    state, _version = _store(services).load()
    active_row = services.window_projection()
    active_from = _nonneg_int_or_none(active_row, "covered_from_sequence")
    active_to = _nonneg_int_or_none(active_row, "covered_to_sequence")
    active_covered_bytes = _nonneg_int_or_none(active_row, "covered_bytes")
    active_dropped_bytes = _nonneg_int_or_none(active_row, "dropped_bytes")

    events, _ = _read_window(services)
    turn_facts = _read_turn_usage_facts(services)

    dispatch_record: ContextRecord | None = None
    for record in reversed(events):
        if isinstance(record.content, TranscriptDispatch):
            dispatch_record = record
            break

    provider_name: str | None = None
    model_name: str | None = None
    dispatch_sequence: int | None = None
    dispatch_interrupted = False
    context_window: int | None = None
    input_limit_tokens: int | None = None
    measured_input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_hit_percent: float | None = None
    fact_stored_estimate: int | None = None
    tokens_per_character: float | None = measured_tokens_per_character(events)
    window_message_characters: int | None = None
    tool_schema_characters: int | None = None
    tool_count: int | None = None
    unknown_image_inventory = False
    segments: tuple[ContextSegmentBreakdown, ...] = ()
    top_tools: tuple[ToolContextSlice, ...] = ()

    if dispatch_record is not None and isinstance(dispatch_record.content, TranscriptDispatch):
        dispatch = dispatch_record.content
        dispatch_sequence = dispatch_record.sequence
        provider_name = dispatch.provider_name
        model_name = dispatch.model_name
        window = dispatch.window
        window_message_characters = window.message_characters
        tool_schema_characters = window.tool_schema_characters
        tool_count = window.tool_count
        total_images = window.total_image_count
        unknown_image_inventory = total_images is None

        paired_turn: ProviderTurnResult | None = None
        for rec in events:
            if rec.sequence <= dispatch_sequence:
                continue
            if isinstance(rec.content, TranscriptInterrupted):
                dispatch_interrupted = True
                break
            if isinstance(rec.content, ProviderTurnResult):
                turn_disp = None if rec.entry is None else rec.entry.dispatch_sequence
                if turn_disp is None or turn_disp == dispatch_sequence:
                    paired_turn = rec.content
                    break

        paired_fact = next((fact for fact in reversed(turn_facts) if fact.dispatch_sequence == dispatch_sequence), None)
        if paired_fact is not None:
            context_window = paired_fact.context_window
            input_limit_tokens = paired_fact.input_limit_tokens
            fact_stored_estimate = paired_fact.stored_estimate_tokens
        else:
            matching = next(
                (
                    fact
                    for fact in reversed(turn_facts)
                    if fact.provider_name == provider_name and fact.model_name == model_name and (fact.context_window or fact.input_limit_tokens)
                ),
                None,
            )
            if matching is not None:
                context_window = matching.context_window
                input_limit_tokens = matching.input_limit_tokens

        usage = None
        if not dispatch_interrupted:
            if paired_turn is not None and paired_turn.usage is not None:
                usage = paired_turn.usage
            elif paired_fact is not None:
                usage = paired_fact.usage

        if usage is not None:
            measured_input_tokens = usage.input_tokens
            cache_read_tokens = usage.cache_read_tokens
            cache_write_tokens = usage.cache_write_tokens
            uncached_input_tokens = usage.uncached_input_tokens
            if cache_read_tokens is not None and measured_input_tokens is not None and measured_input_tokens > 0:
                cache_hit_percent = round(min(100.0, (cache_read_tokens / measured_input_tokens) * 100.0), 1)

        segments, top_tools, _ = _segment_breakdown(
            window.segments,
            tool_schema_characters=window.tool_schema_characters,
            tool_count=window.tool_count,
            total_characters=window.total_characters,
            rate=tokens_per_character,
            unknown_images=unknown_image_inventory,
            total_images=total_images,
        )

    history_stored = estimate_stored_context_tokens(events, previous_covered_to_sequence=active_to)
    stored_estimate_tokens = history_stored if fact_stored_estimate is None else max(fact_stored_estimate, history_stored)
    effective_input_tokens = effective_trigger_input_tokens(wire_tokens=measured_input_tokens, stored_estimate=stored_estimate_tokens)

    after_seq = max(dispatch_sequence or 0, active_to or 0)
    trailing_records = tuple(
        rec
        for rec in events
        if rec.sequence > after_seq
        and isinstance(rec.content, (ProviderMessage, ProviderTurnResult, TranscriptTool))
        and estimate_record_tokens(rec) > 0
    )
    trailing_events = len(trailing_records)
    trailing_stored_estimate_tokens = estimate_stored_context_tokens(trailing_records)

    budget_basis = context_window or input_limit_tokens
    budget = resolve_compaction_budget(
        budget_basis,
        threshold_tokens=config.threshold_tokens,
        reserve_tokens=config.reserve_tokens,
    )
    headroom = budget.trigger_tokens - effective_input_tokens if budget.trigger_tokens > 0 and effective_input_tokens is not None else None

    visible_records = tuple(rec for rec in events if active_to is None or rec.sequence > active_to)
    prune_report = prune_superseded_reads(
        visible_records,
        all_records=events,
        cache_warm_suffix_tokens=DEFAULT_CACHE_WARM_SUFFIX_TOKENS,
    )
    shake_report = shake_records(
        visible_records,
        skip_sequences=frozenset(prune_report.replacements),
        protect_tokens=DEFAULT_SHAKE_PROTECT_TOKENS,
    )
    live_reclaimable = PrePruneStats(
        superseded_reads_pruned=prune_report.superseded_count,
        cache_protected_skips=prune_report.cache_protected_count,
        shaken_results=shake_report.shaken_results,
        shaken_blocks=shake_report.shaken_blocks,
        pruned_tokens_saved=prune_report.tokens_saved,
        shaken_tokens_saved=shake_report.tokens_saved,
        estimated_tokens_saved=prune_report.tokens_saved + shake_report.tokens_saved,
    )

    last_proj = state.last_projection
    last_reason: CompactionReasonLiteral | None = None if last_proj is None else last_proj.reason

    telemetry = ContextWindowTelemetry(
        provider_name=provider_name,
        model_name=model_name,
        dispatch_sequence=dispatch_sequence,
        dispatch_interrupted=dispatch_interrupted,
        context_window=context_window,
        input_limit_tokens=input_limit_tokens,
        measured_input_tokens=measured_input_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        uncached_input_tokens=uncached_input_tokens,
        cache_hit_percent=cache_hit_percent,
        stored_estimate_tokens=stored_estimate_tokens,
        effective_input_tokens=effective_input_tokens,
        tokens_per_character=tokens_per_character,
        window_message_characters=window_message_characters,
        tool_schema_characters=tool_schema_characters,
        tool_count=tool_count,
        unknown_image_inventory=unknown_image_inventory,
        trailing_events=trailing_events,
        trailing_stored_estimate_tokens=trailing_stored_estimate_tokens,
    )
    gate = CompactionGateStats(
        enabled=config.enabled,
        threshold_tokens=budget.threshold_tokens,
        reserve_tokens=budget.reserve_tokens,
        trigger_tokens=budget.trigger_tokens,
        keep_recent_tokens=config.keep_recent_tokens,
        explicit_threshold=budget.explicit_threshold,
        headroom_to_trigger_tokens=headroom,
    )
    compaction_stats = CompactionSnapshotStats(
        active_covered_from_sequence=active_from,
        active_covered_to_sequence=active_to,
        active_covered_bytes=active_covered_bytes,
        active_dropped_bytes=active_dropped_bytes,
        last_reason=last_reason,
        last_covered_events=None if last_proj is None else last_proj.covered_events,
        last_replacement_bytes=None if last_proj is None else last_proj.replacement_bytes,
        last_pre_prune=None if last_proj is None else last_proj.pre_prune,
        cumulative=state.cumulative,
        live_reclaimable=live_reclaimable,
    )
    return ContextStatsReport(
        telemetry=telemetry,
        gate=gate,
        segments=segments,
        top_tools=top_tools,
        compaction=compaction_stats,
    )


__all__ = ["ContextStatsCache", "collect_context_stats"]
