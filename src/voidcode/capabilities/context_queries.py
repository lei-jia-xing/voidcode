"""Optional context window and compaction telemetry query contract.

Every stats type is a strict pydantic model decoded through the SDK's one
``decode_payload`` funnel, so validation semantics (object shape, strict
types, no extras, bounds) live in exactly one place. Fields with domain
defaults are optional on the wire and take those defaults when omitted;
fields without defaults are required — a payload missing one is malformed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal, TypeGuard, get_args

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from voidcode.capabilities._query import TypedQuery
from voidcode.sdk.json_values import decode_payload

CONTEXT_STATS_QUERY = "context.stats"

type ContextSegmentCategory = Literal[
    "tools_schema",
    "system_static",
    "system_dynamic",
    "user",
    "assistant",
    "tool_results",
    "images",
]
type CompactionReasonLiteral = Literal["threshold", "manual", "overflow"]

_SEGMENT_CATEGORIES: Final[frozenset[str]] = frozenset(value for value in get_args(ContextSegmentCategory.__value__) if isinstance(value, str))


def is_segment_category(value: object) -> TypeGuard[ContextSegmentCategory]:
    """Check whether a decoded wire token names one context segment category."""
    return isinstance(value, str) and value in _SEGMENT_CATEGORIES


def _from_payload[T: BaseModel](adapter: TypeAdapter[T], raw: object, *, label: str) -> T:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return decode_payload(adapter, raw, label)


class PrePruneStats(BaseModel):
    """Durable zero-LLM superseded-read pruning and mechanical shaking statistics."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    superseded_reads_pruned: int = Field(default=0, ge=0)
    cache_protected_skips: int = Field(default=0, ge=0)
    shaken_results: int = Field(default=0, ge=0)
    shaken_blocks: int = Field(default=0, ge=0)
    pruned_tokens_saved: int = Field(default=0, ge=0)
    shaken_tokens_saved: int = Field(default=0, ge=0)
    estimated_tokens_saved: int = Field(default=0, ge=0)

    def as_payload(self) -> dict[str, object]:
        return {
            "superseded_reads_pruned": self.superseded_reads_pruned,
            "cache_protected_skips": self.cache_protected_skips,
            "shaken_results": self.shaken_results,
            "shaken_blocks": self.shaken_blocks,
            "pruned_tokens_saved": self.pruned_tokens_saved,
            "shaken_tokens_saved": self.shaken_tokens_saved,
            "estimated_tokens_saved": self.estimated_tokens_saved,
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "pre_prune") -> PrePruneStats:
        return _from_payload(_PRE_PRUNE_ADAPTER, raw, label=label)


_PRE_PRUNE_ADAPTER: TypeAdapter[PrePruneStats] = TypeAdapter(PrePruneStats)


class CompactionTotals(BaseModel):
    """Session-lifetime compaction and zero-LLM pre-pruning totals."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    compaction_count: int = Field(default=0, ge=0)
    manual_count: int = Field(default=0, ge=0)
    threshold_count: int = Field(default=0, ge=0)
    covered_bytes: int = Field(default=0, ge=0)
    dropped_bytes: int = Field(default=0, ge=0)
    replacement_bytes: int = Field(default=0, ge=0)
    pre_prune: PrePruneStats = Field(default_factory=PrePruneStats)

    def as_payload(self) -> dict[str, object]:
        return {
            "compaction_count": self.compaction_count,
            "manual_count": self.manual_count,
            "threshold_count": self.threshold_count,
            "covered_bytes": self.covered_bytes,
            "dropped_bytes": self.dropped_bytes,
            "replacement_bytes": self.replacement_bytes,
            "pre_prune": self.pre_prune.as_payload(),
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "cumulative") -> CompactionTotals:
        return _from_payload(_COMPACTION_TOTALS_ADAPTER, raw, label=label)


_COMPACTION_TOTALS_ADAPTER: TypeAdapter[CompactionTotals] = TypeAdapter(CompactionTotals)


class ContextSegmentBreakdown(BaseModel):
    """Measured size and share of one context category in the newest dispatched window."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    category: ContextSegmentCategory
    label: str = Field(min_length=1)
    count: int = Field(ge=0)
    characters: int = Field(ge=0)
    reasoning_characters: int = Field(default=0, ge=0)
    image_bytes: int = Field(default=0, ge=0)
    share_percent: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    estimated_tokens: int | None = Field(default=None, ge=0)

    def as_payload(self) -> dict[str, object]:
        return {
            "category": self.category,
            "label": self.label,
            "count": self.count,
            "characters": self.characters,
            "reasoning_characters": self.reasoning_characters,
            "image_bytes": self.image_bytes,
            "share_percent": self.share_percent,
            "estimated_tokens": self.estimated_tokens,
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "segment") -> ContextSegmentBreakdown:
        return _from_payload(_SEGMENT_ADAPTER, raw, label=label)


_SEGMENT_ADAPTER: TypeAdapter[ContextSegmentBreakdown] = TypeAdapter(ContextSegmentBreakdown)


class ToolContextSlice(BaseModel):
    """Aggregated context footprint for one tool (or remainder rollup) in the active window."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    tool_name: str = Field(min_length=1)
    calls: int = Field(ge=0)
    characters: int = Field(ge=0)
    image_count: int | None = Field(default=None, ge=0)
    image_bytes: int | None = Field(default=None, ge=0)
    share_percent: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    def as_payload(self) -> dict[str, object]:
        return {
            "tool_name": self.tool_name,
            "calls": self.calls,
            "characters": self.characters,
            "image_count": self.image_count,
            "image_bytes": self.image_bytes,
            "share_percent": self.share_percent,
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "tool_slice") -> ToolContextSlice:
        return _from_payload(_TOOL_SLICE_ADAPTER, raw, label=label)


_TOOL_SLICE_ADAPTER: TypeAdapter[ToolContextSlice] = TypeAdapter(ToolContextSlice)


class CompactionGateStats(BaseModel):
    """Resolved auto-compaction trigger configuration and remaining headroom."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    enabled: bool
    threshold_tokens: int = Field(ge=0)
    reserve_tokens: int = Field(ge=0)
    trigger_tokens: int = Field(ge=0)
    keep_recent_tokens: int = Field(ge=0)
    explicit_threshold: bool
    headroom_to_trigger_tokens: int | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "threshold_tokens": self.threshold_tokens,
            "reserve_tokens": self.reserve_tokens,
            "trigger_tokens": self.trigger_tokens,
            "keep_recent_tokens": self.keep_recent_tokens,
            "explicit_threshold": self.explicit_threshold,
            "headroom_to_trigger_tokens": self.headroom_to_trigger_tokens,
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "gate") -> CompactionGateStats:
        return _from_payload(_GATE_ADAPTER, raw, label=label)


_GATE_ADAPTER: TypeAdapter[CompactionGateStats] = TypeAdapter(CompactionGateStats)


class ContextWindowTelemetry(BaseModel):
    """Truthful model-window, cache, and dispatch measurements plus trailing un-dispatched delta."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    provider_name: str | None = Field(default=None, min_length=1)
    model_name: str | None = Field(default=None, min_length=1)
    dispatch_sequence: int | None = Field(default=None, ge=0)
    dispatch_interrupted: bool = False
    context_window: int | None = Field(default=None, ge=0)
    input_limit_tokens: int | None = Field(default=None, ge=0)
    measured_input_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)
    uncached_input_tokens: int | None = Field(default=None, ge=0)
    cache_hit_percent: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    stored_estimate_tokens: int | None = Field(default=None, ge=0)
    effective_input_tokens: int | None = Field(default=None, ge=0)
    tokens_per_character: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    window_message_characters: int | None = Field(default=None, ge=0)
    tool_schema_characters: int | None = Field(default=None, ge=0)
    tool_count: int | None = Field(default=None, ge=0)
    unknown_image_inventory: bool = False
    trailing_events: int = Field(default=0, ge=0)
    trailing_stored_estimate_tokens: int = Field(default=0, ge=0)

    def as_payload(self) -> dict[str, object]:
        return {
            "provider_name": self.provider_name,
            "model_name": self.model_name,
            "dispatch_sequence": self.dispatch_sequence,
            "dispatch_interrupted": self.dispatch_interrupted,
            "context_window": self.context_window,
            "input_limit_tokens": self.input_limit_tokens,
            "measured_input_tokens": self.measured_input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cache_hit_percent": self.cache_hit_percent,
            "stored_estimate_tokens": self.stored_estimate_tokens,
            "effective_input_tokens": self.effective_input_tokens,
            "tokens_per_character": self.tokens_per_character,
            "window_message_characters": self.window_message_characters,
            "tool_schema_characters": self.tool_schema_characters,
            "tool_count": self.tool_count,
            "unknown_image_inventory": self.unknown_image_inventory,
            "trailing_events": self.trailing_events,
            "trailing_stored_estimate_tokens": self.trailing_stored_estimate_tokens,
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "telemetry") -> ContextWindowTelemetry:
        return _from_payload(_TELEMETRY_ADAPTER, raw, label=label)


_TELEMETRY_ADAPTER: TypeAdapter[ContextWindowTelemetry] = TypeAdapter(ContextWindowTelemetry)


class CompactionSnapshotStats(BaseModel):
    """Active window projection, latest pre-prune breakdown, lifetime totals, and live reclaimable."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    active_covered_from_sequence: int | None = Field(default=None, ge=0)
    active_covered_to_sequence: int | None = Field(default=None, ge=0)
    active_covered_bytes: int | None = Field(default=None, ge=0)
    active_dropped_bytes: int | None = Field(default=None, ge=0)
    last_reason: CompactionReasonLiteral | None = None
    last_covered_events: int | None = Field(default=None, ge=0)
    last_replacement_bytes: int | None = Field(default=None, ge=0)
    last_pre_prune: PrePruneStats | None = None
    cumulative: CompactionTotals = Field(default_factory=CompactionTotals)
    live_reclaimable: PrePruneStats = Field(default_factory=PrePruneStats)

    def as_payload(self) -> dict[str, object]:
        return {
            "active_covered_from_sequence": self.active_covered_from_sequence,
            "active_covered_to_sequence": self.active_covered_to_sequence,
            "active_covered_bytes": self.active_covered_bytes,
            "active_dropped_bytes": self.active_dropped_bytes,
            "last_reason": self.last_reason,
            "last_covered_events": self.last_covered_events,
            "last_replacement_bytes": self.last_replacement_bytes,
            "last_pre_prune": None if self.last_pre_prune is None else self.last_pre_prune.as_payload(),
            "cumulative": self.cumulative.as_payload(),
            "live_reclaimable": self.live_reclaimable.as_payload(),
        }

    @classmethod
    def from_payload(cls, raw: object, *, label: str = "compaction") -> CompactionSnapshotStats:
        return _from_payload(_COMPACTION_SNAPSHOT_ADAPTER, raw, label=label)


_COMPACTION_SNAPSHOT_ADAPTER: TypeAdapter[CompactionSnapshotStats] = TypeAdapter(CompactionSnapshotStats)


class ContextStatsReport(BaseModel):
    """Complete typed snapshot of one session's context window, cache, segments, and compaction savings."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    telemetry: ContextWindowTelemetry
    gate: CompactionGateStats
    segments: tuple[ContextSegmentBreakdown, ...]
    top_tools: tuple[ToolContextSlice, ...]
    compaction: CompactionSnapshotStats

    def as_payload(self) -> dict[str, object]:
        return {
            "telemetry": self.telemetry.as_payload(),
            "gate": self.gate.as_payload(),
            "segments": [item.as_payload() for item in self.segments],
            "top_tools": [item.as_payload() for item in self.top_tools],
            "compaction": self.compaction.as_payload(),
        }

    @classmethod
    def from_query(cls, raw: Mapping[str, object]) -> ContextStatsReport | None:
        try:
            return decode_payload(_REPORT_ADAPTER, raw, "context_stats")
        except TypeError, ValueError:
            return None


_REPORT_ADAPTER: TypeAdapter[ContextStatsReport] = TypeAdapter(ContextStatsReport)


class ContextStatsRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


CONTEXT_STATS = TypedQuery(
    name=CONTEXT_STATS_QUERY,
    request_model=ContextStatsRequest,
    answer_from=lambda value, _req: ContextStatsReport.from_query(value),
)

__all__ = [
    "CONTEXT_STATS",
    "CONTEXT_STATS_QUERY",
    "CompactionGateStats",
    "CompactionReasonLiteral",
    "CompactionSnapshotStats",
    "CompactionTotals",
    "ContextSegmentBreakdown",
    "ContextSegmentCategory",
    "ContextStatsReport",
    "ContextStatsRequest",
    "ContextWindowTelemetry",
    "PrePruneStats",
    "ToolContextSlice",
    "is_segment_category",
]
