"""Read-only declarative ``UiViewData`` builder for ``/trace`` session telemetry."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from voidcode.projections.model_usage import compute_output_tps
from voidcode.sdk import ui
from voidcode.sdk.trace import SessionTraceReport, TraceSpan, TraceSpanStatus

from .formatting import format_cost_usd, format_tokens_per_second
from .term import escape_terminal_controls

__all__ = ["build_trace_view"]

_MAX_TRACE_ROWS = 120

_STATUS_SHORT: dict[TraceSpanStatus, str] = {
    "completed": "ok",
    "running": "run",
    "waiting": "wait",
    "failed": "fail",
    "interrupted": "intr",
}


def _format_duration_ms(ms: int | None) -> str:
    if ms is None or ms < 0:
        return "-"
    if ms < 1000:
        return f"{ms}ms"
    seconds = ms / 1000.0
    if seconds < 60.0:
        return f"{seconds:.2f}s"
    minutes = ms // 60_000
    rem_sec = (ms % 60_000) / 1000.0
    return f"{minutes}m{rem_sec:.0f}s"


def _format_count(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000.0:.2f}M"
    if value >= 1000:
        return f"{value / 1000.0:.1f}k"
    return str(value)


def _format_rate(rate: float | None) -> str:
    if rate is None:
        return "-"
    return f"{rate * 100.0:.0f}%"


def _safe_text(value: str) -> str:
    return escape_terminal_controls(value)


@dataclass(slots=True)
class _TraceTotals:
    provider_turns: int = 0
    model_queries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    has_cache_read: bool = False
    known_cost_usd: float | None = None
    unknown_cost: bool = False
    latest_ttft_ms: int | None = None
    latest_tps: float | None = None
    speed_output_tokens: int = 0
    speed_decode_ms: int = 0
    speed_turn_count: int = 0
    issue_spans: int = 0

    def collect(self, spans: Sequence[TraceSpan]) -> None:
        for span in spans:
            if span.status in ("failed", "interrupted") or span.error_kind is not None:
                self.issue_spans += 1
            if span.kind in ("provider_turn", "model_query"):
                if span.kind == "provider_turn":
                    self.provider_turns += 1
                else:
                    self.model_queries += 1
                if span.input_tokens is not None:
                    self.input_tokens += span.input_tokens
                if span.output_tokens is not None:
                    self.output_tokens += span.output_tokens
                if span.cache_read_tokens is not None:
                    self.cache_read_tokens += span.cache_read_tokens
                    self.has_cache_read = True
                if span.cost_usd is not None:
                    prev = self.known_cost_usd
                    self.known_cost_usd = span.cost_usd if prev is None else (prev + span.cost_usd)
                elif span.status == "completed":
                    self.unknown_cost = True
                if span.ttft_ms is not None:
                    self.latest_ttft_ms = span.ttft_ms
                tps = compute_output_tps(span.output_tokens, elapsed_ms=span.elapsed_ms, ttft_ms=span.ttft_ms)
                if tps is not None and span.output_tokens is not None and span.elapsed_ms is not None:
                    self.latest_tps = tps
                    decode_ms = span.elapsed_ms - span.ttft_ms if span.ttft_ms is not None and 0 < span.ttft_ms < span.elapsed_ms else span.elapsed_ms
                    self.speed_output_tokens += span.output_tokens
                    self.speed_decode_ms += decode_ms
                    self.speed_turn_count += 1
            if span.children:
                self.collect(span.children)

    def turns_summary(self) -> str:
        parts: list[str] = []
        if self.provider_turns:
            parts.append(f"{self.provider_turns} turn" + ("s" if self.provider_turns != 1 else ""))
        if self.model_queries:
            parts.append(f"{self.model_queries} quer" + ("ies" if self.model_queries != 1 else "y"))
        return " · ".join(parts) if parts else "0 turns"

    def latency_summary(self) -> str:
        parts: list[str] = []
        if self.latest_ttft_ms is not None:
            parts.append(f"latest TTFT {_format_duration_ms(self.latest_ttft_ms)}")
        if self.latest_tps is not None:
            parts.append(f"latest {format_tokens_per_second(self.latest_tps)}")
        if self.speed_turn_count >= 2 and self.speed_decode_ms > 0:
            avg_tps = self.speed_output_tokens / (self.speed_decode_ms / 1000.0)
            parts.append(f"avg {format_tokens_per_second(avg_tps)}")
        return " · ".join(parts) if parts else "—"

    def tokens_summary(self) -> str:
        if self.input_tokens == 0 and self.output_tokens == 0 and not self.has_cache_read:
            return "—"
        parts = [f"in {_format_count(self.input_tokens)}", f"out {_format_count(self.output_tokens)}"]
        if self.has_cache_read:
            parts.append(f"cached {_format_count(self.cache_read_tokens)}")
        return " · ".join(parts)

    def cost_summary(self) -> str:
        if self.known_cost_usd is None:
            return "—"
        return format_cost_usd(self.known_cost_usd, approx=self.unknown_cost)


def _truncation_summary(report: SessionTraceReport) -> str:
    metrics = report.truncation
    if metrics.total_tool_calls == 0:
        return "0 tool calls"
    parts = [f"{metrics.total_tool_calls} tool call" + ("s" if metrics.total_tool_calls != 1 else "")]
    if metrics.truncated_results:
        parts.append(f"{metrics.truncated_results} truncated ({_format_rate(metrics.truncation_rate)})")
        parts.append(f"{metrics.recovered_truncated_results} recovered")
    else:
        parts.append("0 truncated")
    if metrics.reread_tool_calls:
        parts.append(f"{metrics.reread_tool_calls} reread ({_format_rate(metrics.reread_rate)})")
    return " · ".join(parts)


def _span_detail(span: TraceSpan) -> str:
    parts: list[str] = []
    if span.kind in ("provider_turn", "model_query"):
        if span.input_tokens is not None or span.output_tokens is not None:
            in_str = _format_count(span.input_tokens) if span.input_tokens is not None else "?"
            out_str = _format_count(span.output_tokens) if span.output_tokens is not None else "?"
            parts.append(f"{in_str}→{out_str}")
        if span.cache_read_tokens:
            parts.append(f"cache {_format_count(span.cache_read_tokens)}")
        if span.cost_usd is not None:
            parts.append(format_cost_usd(span.cost_usd))
        if span.retry_count > 0:
            retry_word = "retry" if span.retry_count == 1 else "retries"
            if span.retry_backoff_ms > 0:
                parts.append(f"{span.retry_count} {retry_word} ({_format_duration_ms(span.retry_backoff_ms)})")
            else:
                parts.append(f"{span.retry_count} {retry_word}")
    elif span.kind == "tool":
        flags: list[str] = []
        if span.truncated and span.reread:
            flags.append("trunc+reread")
        elif span.truncated:
            flags.append("truncated")
        elif span.reread:
            flags.append("reread")
        if span.owner:
            flags.append(_safe_text(span.owner))
        parts.extend(flags)
    else:
        seq = f"#{span.start_sequence}" if span.end_sequence is None else f"#{span.start_sequence}–#{span.end_sequence}"
        parts.append(seq)
        if span.child_session_id:
            parts.append(f"child:{_safe_text(span.child_session_id[:8])}")
    if span.error_kind:
        parts.append(f"err:{_safe_text(span.error_kind)}")
    return " · ".join(parts) if parts else "-"


@dataclass(frozen=True, slots=True)
class _TraceRow:
    span: str
    state: str
    elapsed: str
    ttft: str
    speed: str
    detail: str


def _flatten_spans(
    spans: Sequence[TraceSpan],
    *,
    prefix: str = "",
    root_level: bool = True,
    out: list[_TraceRow],
) -> None:
    count = len(spans)
    for idx, span in enumerate(spans):
        is_last = idx == count - 1
        if root_level:
            label = _safe_text(span.name)
            child_prefix = "  "
        else:
            branch = "└─ " if is_last else "├─ "
            label = f"{prefix}{branch}{_safe_text(span.name)}"
            child_prefix = prefix + ("   " if is_last else "│  ")
        state = _STATUS_SHORT.get(span.status, span.status)
        tps = compute_output_tps(span.output_tokens, elapsed_ms=span.elapsed_ms, ttft_ms=span.ttft_ms)
        speed = format_tokens_per_second(tps, compact=True) if tps is not None else "-"
        out.append(
            _TraceRow(
                span=label,
                state=state,
                elapsed=_format_duration_ms(span.elapsed_ms),
                ttft=_format_duration_ms(span.ttft_ms),
                speed=speed,
                detail=_span_detail(span),
            )
        )
        if span.children:
            _flatten_spans(span.children, prefix=child_prefix, root_level=False, out=out)


def build_trace_view(report: SessionTraceReport) -> ui.UiViewData:
    """Build a read-only borderless declarative trace overlay from ``SessionTraceReport``."""
    totals = _TraceTotals()
    totals.collect(report.spans)

    seq_range = f"events #{report.since_sequence}..#{report.through_sequence}"
    badges: list[ui.UiNode] = [
        ui.badge(f"{report.span_count} span" + ("s" if report.span_count != 1 else ""), highlight="accent"),
        ui.badge(seq_range, highlight="dim"),
    ]
    if report.include_children:
        badges.append(ui.badge("subagents included", highlight="dim"))
    if totals.issue_spans > 0:
        badges.append(ui.badge(f"{totals.issue_spans} issue" + ("s" if totals.issue_spans != 1 else ""), highlight="warning"))
    if report.truncation.truncated_results > 0:
        badges.append(
            ui.badge(
                f"trunc {report.truncation.truncated_results} · recovered {report.truncation.recovered_truncated_results}",
                highlight="info",
            )
        )

    overview = ui.panel(
        ui.kv(
            ("Session", _safe_text(report.session_id)),
            ("Turns", totals.turns_summary()),
            ("Latency & Speed", totals.latency_summary()),
            ("Tokens", totals.tokens_summary()),
            ("Cost", totals.cost_summary()),
            ("Truncation", _truncation_summary(report)),
        ),
        title="Overview",
        padding=0,
    )

    rows: list[_TraceRow] = []
    _flatten_spans(report.spans, out=rows)
    if not rows:
        span_section: ui.UiNode = ui.panel(
            ui.text("No trace spans recorded in this session window yet.", highlight="dim"),
            title="Span Tree",
            padding=0,
        )
    else:
        subtitle: str | None = None
        if len(rows) > _MAX_TRACE_ROWS:
            subtitle = f"latest {_MAX_TRACE_ROWS} of {len(rows)} spans"
            rows = rows[-_MAX_TRACE_ROWS:]
        wide_table = ui.table(
            columns=("Span", "State", "Time", "TTFT", "Speed", "Detail"),
            rows=[(row.span, row.state, row.elapsed, row.ttft, row.speed, row.detail) for row in rows],
        )
        compact_table = ui.table(
            columns=("Span", "Time", "Speed", "Detail"),
            rows=[
                (
                    row.span,
                    row.elapsed,
                    row.speed,
                    row.detail if row.state == "ok" else f"[{row.state}] {row.detail}".rstrip(),
                )
                for row in rows
            ],
        )
        span_section = ui.panel(
            ui.when(84, wide_table, otherwise=compact_table),
            title="Span Tree",
            subtitle=subtitle,
            padding=0,
        )

    return ui.UiViewData(root=ui.col(ui.row(*badges, gap=1), overview, span_section, gap=1))
