"""Presentation of compaction context statistics."""

from __future__ import annotations

from voidcode.capabilities.context_queries import ContextStatsReport, PrePruneStats
from voidcode.sdk import ui
from voidcode.sdk.ui import UiViewData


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


__all__ = ["render_context_markdown", "render_context_ui"]
