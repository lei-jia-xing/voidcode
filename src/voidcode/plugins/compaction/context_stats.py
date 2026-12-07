"""Read-only context window telemetry, segment breakdown, and compaction savings views."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import ClassVar

from voidcode.capabilities.context_queries import (
    CONTEXT_STATS,
    CompactionGateStats,
    CompactionReasonLiteral,
    CompactionSnapshotStats,
    ContextSegmentBreakdown,
    ContextSegmentCategory,
    ContextStatsReport,
    ContextStatsRequest,
    ContextWindowTelemetry,
    PrePruneStats,
    ToolContextSlice,
)
from voidcode.sdk import ui
from voidcode.sdk.arguments import NoArguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandPresentation, CommandResult, PydanticCommand, SlashEntry
from voidcode.sdk.hooks import UsageFact, WindowSegment
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.services import HistoryServices, PluginServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.transcript import ContextRecord, TranscriptDispatch, TranscriptInterrupted, TranscriptTool
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import PluginViewDescriptor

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


def _fmt_k(value: int) -> str:
    return f"{value / 1000.0:.1f}k" if value >= 1000 else f"{value:,}"


def _fmt_bytes(value: int) -> str:
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MiB"
    if value >= 1024:
        return f"{value / 1024.0:.1f} KiB"
    return f"{value} B"


def _fmt_pre_prune(stats: PrePruneStats) -> str:
    parts = [
        f"{stats.superseded_reads_pruned} stale read(s)",
        f"{stats.shaken_results} shaken output(s)",
        f"{stats.shaken_blocks} shaken block(s)",
    ]
    if stats.cache_protected_skips > 0:
        parts.append(f"{stats.cache_protected_skips} cache-warm skip(s)")
    if stats.pruned_tokens_saved or stats.shaken_tokens_saved:
        parts.append(f"~{stats.estimated_tokens_saved:,} tok saved (prune {stats.pruned_tokens_saved:,} + shake {stats.shaken_tokens_saved:,})")
    else:
        parts.append(f"~{stats.estimated_tokens_saved:,} tok saved")
    return " · ".join(parts)


def render_context_ui(report: ContextStatsReport) -> UiViewData:
    """Build declarative UI node tree presenting context usage, breakdown, cache, and savings."""
    tel = report.telemetry
    gate = report.gate
    comp = report.compaction

    model_label = f"{tel.provider_name}/{tel.model_name}" if tel.provider_name and tel.model_name else "No provider dispatch yet"
    if not gate.enabled:
        gate_badge = "Auto off"
        badge_hl: ui.HighlightGroup = "muted"
    elif gate.trigger_tokens <= 0:
        gate_badge = "Auto unsized"
        badge_hl = "muted"
    elif gate.explicit_threshold:
        gate_badge = f"Threshold {_fmt_k(gate.trigger_tokens)}"
        badge_hl = "accent"
    else:
        gate_badge = f"Auto gate {_fmt_k(gate.trigger_tokens)}"
        badge_hl = "accent"

    children: list[ui.UiNode] = [
        ui.row(
            ui.text(ui.span(model_label, bold=True, highlight="title")),
            ui.badge(gate_badge, highlight=badge_hl),
            justify="between",
        )
    ]

    gauge_cap = tel.context_window or tel.input_limit_tokens or (gate.trigger_tokens if gate.trigger_tokens > 0 else None)
    gauge_val = (
        tel.measured_input_tokens
        if tel.measured_input_tokens is not None
        else tel.effective_input_tokens
        if tel.effective_input_tokens is not None
        else (tel.trailing_stored_estimate_tokens if tel.dispatch_sequence is None and tel.trailing_stored_estimate_tokens > 0 else None)
    )
    if gauge_cap is not None and gauge_cap > 0 and gauge_val is not None:
        ratio = gauge_val / gauge_cap
        gauge_hl: ui.HighlightGroup = "error" if ratio >= 0.90 else "warning" if ratio >= 0.75 else "progress_fill"
        children.append(
            ui.progress(
                min(gauge_val, gauge_cap),
                gauge_cap,
                label=f"{_fmt_k(gauge_val)} / {_fmt_k(gauge_cap)} tok",
                bar_width=28,
                highlight=gauge_hl,
            )
        )
    elif tel.dispatch_interrupted:
        children.append(ui.text("Newest dispatch was interrupted before usage was reported.", highlight="warning"))
    elif gauge_val is not None:
        children.append(ui.text(f"Measured input: {gauge_val:,} tok (context window unadvertised)", highlight="muted"))

    window_parts: list[str] = []
    if tel.context_window is not None:
        window_parts.append(f"{tel.context_window:,} window")
    if tel.input_limit_tokens is not None:
        window_parts.append(f"{tel.input_limit_tokens:,} effective input limit")
    window_text = " · ".join(window_parts) if window_parts else "unknown"

    if tel.dispatch_sequence is None:
        dispatch_text = "none yet"
    elif tel.dispatch_interrupted:
        dispatch_text = f"event #{tel.dispatch_sequence} (interrupted; usage unknown)"
    else:
        dispatch_parts: list[str] = [f"event #{tel.dispatch_sequence}"]
        if tel.measured_input_tokens is not None:
            dispatch_parts.append(f"{tel.measured_input_tokens:,} input tok")
        else:
            dispatch_parts.append("usage unknown")
        if tel.stored_estimate_tokens is not None:
            dispatch_parts.append(f"stored est. ~{tel.stored_estimate_tokens:,}")
        if tel.tokens_per_character is not None and tel.tokens_per_character > 0:
            chars_per_tok = 1.0 / tel.tokens_per_character
            dispatch_parts.append(f"{chars_per_tok:.2f} chars/tok")
        dispatch_text = " · ".join(dispatch_parts)

    if tel.cache_read_tokens is None and tel.cache_write_tokens is None and tel.uncached_input_tokens is None:
        cache_text = "unreported"
    else:
        cache_parts: list[str] = []
        if tel.cache_read_tokens is not None:
            hit = f" ({tel.cache_hit_percent:.1f}%)" if tel.cache_hit_percent is not None else ""
            cache_parts.append(f"{tel.cache_read_tokens:,} read{hit}")
        if tel.cache_write_tokens is not None:
            cache_parts.append(f"{tel.cache_write_tokens:,} write")
        if tel.uncached_input_tokens is not None:
            cache_parts.append(f"{tel.uncached_input_tokens:,} uncached")
        cache_text = " · ".join(cache_parts)

    gate_parts = [f"trigger {gate.trigger_tokens:,}" if gate.trigger_tokens > 0 else "trigger unsized"]
    gate_parts.append(f"reserve {gate.reserve_tokens:,}")
    gate_parts.append(f"keep tail {gate.keep_recent_tokens:,}")
    if gate.headroom_to_trigger_tokens is not None:
        if gate.headroom_to_trigger_tokens >= 0:
            gate_parts.append(f"{gate.headroom_to_trigger_tokens:,} headroom")
        else:
            gate_parts.append(f"overdue by {-gate.headroom_to_trigger_tokens:,}")

    overview_rows: list[tuple[str, str]] = [
        ("Window / Limit", window_text),
        ("Last Dispatch", dispatch_text),
        ("Prompt Cache", cache_text),
        ("Compaction Gate", " · ".join(gate_parts)),
    ]
    if tel.trailing_events > 0:
        overview_rows.append(("Trailing Delta", f"{tel.trailing_events} event(s) since dispatch (~{tel.trailing_stored_estimate_tokens:,} tok est.)"))
    children.append(ui.kv(*overview_rows))

    if report.segments:
        children.append(ui.divider("Active Window Breakdown"))
        seg_rows: list[tuple[str, str, str, str, str]] = []
        for seg in report.segments:
            if seg.category == "images":
                count_col = "unknown" if tel.unknown_image_inventory and seg.count == 0 else f"{seg.count} img(s)"
                size_col = "unknown" if tel.unknown_image_inventory and seg.image_bytes == 0 else _fmt_bytes(seg.image_bytes)
                seg_rows.append((seg.label, count_col, size_col, "-", "-"))
                continue
            count_col = f"{seg.count} tool(s)" if seg.category == "tools_schema" else f"{seg.count}"
            if seg.reasoning_characters > 0:
                count_col = f"{seg.count} (+{_fmt_k(seg.reasoning_characters)} reason)"
            size_col = f"{_fmt_k(seg.characters)} ch"
            share_col = f"{seg.share_percent:.1f}%" if seg.share_percent is not None else "-"
            tok_col = f"~{_fmt_k(seg.estimated_tokens)}" if seg.estimated_tokens is not None else "-"
            seg_rows.append((seg.label, count_col, size_col, share_col, tok_col))
        children.append(ui.table(("Segment", "Count", "Size", "Share", "Est. Tok"), tuple(seg_rows)))

    if report.top_tools:
        children.append(ui.divider("Top Tool Outputs"))
        tool_rows = [
            (
                item.tool_name,
                str(item.calls),
                f"{_fmt_k(item.characters)} ch" + (f" + {item.image_count} img" if item.image_count else ""),
                f"{item.share_percent:.1f}%" if item.share_percent is not None else "-",
            )
            for item in report.top_tools
        ]
        children.append(ui.table(("Tool", "Calls", "Size", "Window %"), tuple(tool_rows)))

    children.append(ui.divider("Compaction & Pre-Pruning"))
    if comp.active_covered_to_sequence is not None and comp.active_covered_bytes is not None and comp.active_dropped_bytes is not None:
        pct = (comp.active_dropped_bytes / comp.active_covered_bytes * 100.0) if comp.active_covered_bytes > 0 else 0.0
        active_proj_text = (
            f"seq {comp.active_covered_from_sequence}-{comp.active_covered_to_sequence} · "
            f"{_fmt_bytes(comp.active_covered_bytes)} -> {_fmt_bytes(comp.active_dropped_bytes)} dropped ({pct:.1f}%)"
        )
    else:
        active_proj_text = "none active"

    cum = comp.cumulative
    if cum.compaction_count > 0:
        cum_text = (
            f"{cum.compaction_count} run(s) ({cum.threshold_count} auto, {cum.manual_count} manual) · "
            f"{_fmt_bytes(cum.dropped_bytes)} dropped · {_fmt_pre_prune(cum.pre_prune)}"
        )
    else:
        cum_text = "0 compactions in session"

    comp_rows: list[tuple[str, str]] = [
        ("Active Projection", active_proj_text),
        ("Cumulative", cum_text),
    ]
    if comp.last_pre_prune is not None:
        comp_rows.insert(1, ("Last Pre-Prune", _fmt_pre_prune(comp.last_pre_prune)))
    comp_rows.append(("Live Reclaimable", _fmt_pre_prune(comp.live_reclaimable)))
    children.append(ui.kv(*comp_rows))

    return UiViewData(root=ui.col(*children, gap=1))


def render_context_markdown(report: ContextStatsReport) -> str:
    """Render concise Markdown summary for CLI / text callers."""
    tel = report.telemetry
    gate = report.gate
    comp = report.compaction
    model_label = f"{tel.provider_name}/{tel.model_name}" if tel.provider_name and tel.model_name else "No provider dispatch yet"
    lines = [f"## Context Usage ({model_label})", ""]
    if tel.dispatch_sequence is not None:
        lines.append(
            f"- **Last dispatch**: event #{tel.dispatch_sequence}"
            + (" (interrupted)" if tel.dispatch_interrupted else f" · input tokens: {tel.measured_input_tokens}")
        )
    if tel.cache_read_tokens is not None or tel.cache_write_tokens is not None:
        lines.append(
            f"- **Prompt cache**: read {tel.cache_read_tokens} ({tel.cache_hit_percent}%), "
            f"write {tel.cache_write_tokens}, uncached {tel.uncached_input_tokens}"
        )
    lines.append(
        f"- **Compaction gate**: enabled={gate.enabled}, trigger={gate.trigger_tokens}, "
        f"reserve={gate.reserve_tokens}, keep_recent={gate.keep_recent_tokens}, headroom={gate.headroom_to_trigger_tokens}"
    )
    if report.segments:
        lines.extend(["", "### Window Segments", ""])
        for seg in report.segments:
            lines.append(f"- {seg.label}: count={seg.count}, chars={seg.characters}, share={seg.share_percent}%, est_tokens={seg.estimated_tokens}")
    lines.extend(["", "### Compaction & Pre-Pruning", ""])
    lines.append(
        f"- Cumulative: {comp.cumulative.compaction_count} compaction(s), "
        f"{comp.cumulative.dropped_bytes} dropped bytes, {_fmt_pre_prune(comp.cumulative.pre_prune)}"
    )
    lines.append(f"- Live reclaimable: {_fmt_pre_prune(comp.live_reclaimable)}")
    return "\n".join(lines)


class ContextCommand(PydanticCommand[NoArguments]):
    """``/context``: inspect context window breakdown, prompt cache, and compaction savings."""

    args_model = NoArguments

    def __init__(self, config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> None:
        self._config = config
        self._cache = cache

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="context",
        description="Inspect current context window breakdown, prompt cache, and compaction savings.",
        effects=frozenset({ToolEffect.READ}),
        entry=SlashEntry(path=("context",)),
        busy_gate=False,
    )

    def _capture(self, services: PluginServices) -> tuple[ContextStatsReport, UiViewData]:
        report = collect_context_stats(services, self._config)
        if self._cache is not None:
            self._cache.put(services.session_info().session_id, report)
        return report, render_context_ui(report)

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = invocation
        _report, view_data = self._capture(services)
        return ui.ui_presentation(title="Context Usage & Compaction", root=view_data.root)

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = (args, invocation)
        report, view_data = self._capture(services)
        return CommandResult(
            status="ok",
            output=render_context_markdown(report),
            data=report.as_payload(),
            presentation=ui.ui_presentation(title="Context Usage & Compaction", root=view_data.root),
        )


class ContextStatsView:
    """Declarative plugin view exposing context breakdown and compaction savings."""

    name: str = "context"

    def __init__(self, config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> None:
        self._config = config
        self._cache = cache

    def render(self, session_id: str, services: PluginServices) -> PluginViewDescriptor:
        report = collect_context_stats(services, self._config)
        if self._cache is not None:
            self._cache.put(session_id, report)
        view_data = render_context_ui(report)
        return ui.ui_view(
            owner="compaction",
            name=self.name,
            title="Context Usage & Compaction",
            root=view_data.root,
            live=False,
            placement="overlay",
        )


def query_context_stats(cache: ContextStatsCache, _request: ContextStatsRequest, caller: PluginQueryCaller) -> ContextStatsReport | None:
    """Return cached telemetry for ``caller.session_id`` when available."""
    return cache.get(caller.session_id)


def create_context_query(cache: ContextStatsCache):
    """Bind the optional ``context.stats`` capability query to ``cache``."""
    return CONTEXT_STATS.bind(lambda request, caller: query_context_stats(cache, request, caller))


__all__ = [
    "ContextCommand",
    "ContextStatsCache",
    "ContextStatsView",
    "collect_context_stats",
    "create_context_query",
    "render_context_markdown",
    "render_context_ui",
]
