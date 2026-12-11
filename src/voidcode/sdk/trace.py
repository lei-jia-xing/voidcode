"""Typed session trace spans and truncation/re-read metrics computed from event history."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import TypeAdapter

from .codec import decode_payload

TraceSpanKind = Literal["run", "provider_turn", "tool", "model_query", "child_session"]
TraceSpanStatus = Literal["running", "completed", "failed", "interrupted", "waiting"]


@dataclass(frozen=True, slots=True)
class TraceSpan:
    """One hierarchical span projected purely from append-only session events."""

    span_id: str
    parent_span_id: str | None
    kind: TraceSpanKind
    name: str
    session_id: str
    run_id: str | None = None
    start_sequence: int = 0
    end_sequence: int | None = None
    status: TraceSpanStatus = "completed"
    elapsed_ms: int | None = None
    ttft_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None
    owner: str | None = None
    truncated: bool = False
    reread: bool = False
    error_kind: str | None = None
    child_session_id: str | None = None
    #: One of this span's source payloads failed strict decoding and a field was
    #: projected without it (usage/bounds/name), so the span is visibly incomplete
    #: rather than confidently wrong. Never set for a merely absent optional field.
    degraded: bool = False
    children: tuple[TraceSpan, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "kind": self.kind,
            "name": self.name,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "start_sequence": self.start_sequence,
            "end_sequence": self.end_sequence,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "ttft_ms": self.ttft_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cost_usd": self.cost_usd,
            "owner": self.owner,
            "truncated": self.truncated,
            "reread": self.reread,
            "error_kind": self.error_kind,
            "child_session_id": self.child_session_id,
            "degraded": self.degraded,
            "children": [child.as_payload() for child in self.children],
        }


@dataclass(frozen=True, slots=True)
class TruncationMetrics:
    """Measured tool-result truncation and follow-up re-read recovery metrics."""

    total_tool_calls: int = 0
    truncated_results: int = 0
    recovered_truncated_results: int = 0
    reread_tool_calls: int = 0
    truncation_rate: float | None = None
    reread_rate: float | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "total_tool_calls": self.total_tool_calls,
            "truncated_results": self.truncated_results,
            "recovered_truncated_results": self.recovered_truncated_results,
            "reread_tool_calls": self.reread_tool_calls,
            "truncation_rate": self.truncation_rate,
            "reread_rate": self.reread_rate,
        }


@dataclass(frozen=True, slots=True)
class SessionTraceReport:
    """Read-only trace tree and truncation-recovery projection for one session."""

    session_id: str
    since_sequence: int = 0
    until_sequence: int | None = None
    through_sequence: int = 0
    include_children: bool = True
    spans: tuple[TraceSpan, ...] = ()
    span_count: int = 0
    truncation: TruncationMetrics = field(default_factory=TruncationMetrics)

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "since_sequence": self.since_sequence,
            "until_sequence": self.until_sequence,
            "through_sequence": self.through_sequence,
            "include_children": self.include_children,
            "spans": [span.as_payload() for span in self.spans],
            "span_count": self.span_count,
            "truncation": self.truncation.as_payload(),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> SessionTraceReport:
        return decode_payload(_TRACE_ADAPTER, payload, "trace report")


_TRACE_ADAPTER: TypeAdapter[SessionTraceReport] = TypeAdapter(SessionTraceReport)


def compute_output_tps(
    output_tokens: int | None,
    *,
    elapsed_ms: int | None,
    ttft_ms: int | None = None,
) -> float | None:
    """Compute decode (or E2E when TTFT is absent/invalid) output tokens/second.

    Returns ``None`` when tokens or duration cannot sustain a real measurement.
    """
    if type(output_tokens) is not int or output_tokens <= 0:
        return None
    if type(elapsed_ms) is not int or elapsed_ms <= 0:
        return None
    if type(ttft_ms) is int and 0 < ttft_ms < elapsed_ms:
        duration_ms = elapsed_ms - ttft_ms
    else:
        duration_ms = elapsed_ms
    return output_tokens / (duration_ms / 1000.0)
