"""Optional context window and compaction telemetry query contract."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal, TypeGuard

from pydantic import BaseModel, ConfigDict

from voidcode.sdk.plugin import PluginQuery, PluginQueryCaller
from voidcode.sdk.services import QueryContractError, ToolServices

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
type CompactionReasonLiteral = Literal["threshold", "manual"]

_SEGMENT_CATEGORY_MAP: Final[dict[str, ContextSegmentCategory]] = {
    "tools_schema": "tools_schema",
    "system_static": "system_static",
    "system_dynamic": "system_dynamic",
    "user": "user",
    "assistant": "assistant",
    "tool_results": "tool_results",
    "images": "images",
}


def is_segment_category(value: object) -> TypeGuard[ContextSegmentCategory]:
    """Check whether a decoded wire token names one context segment category."""
    return isinstance(value, str) and value in _SEGMENT_CATEGORY_MAP


def _strict_mapping(raw: object, *, keys: frozenset[str], label: str) -> Mapping[str, object]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    unknown = sorted(str(k) for k in raw if k not in keys)
    if unknown:
        raise ValueError(f"{label} has unsupported field: {unknown[0]}")
    missing = sorted(k for k in keys if k not in raw)
    if missing:
        raise ValueError(f"{label} is missing field: {missing[0]}")
    return raw


def _req_nonneg_int(raw: object, *, label: str) -> int:
    if type(raw) is not int or raw < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return raw


def _opt_nonneg_int(raw: object, *, label: str) -> int | None:
    if raw is None:
        return None
    return _req_nonneg_int(raw, label=label)


def _opt_int(raw: object, *, label: str) -> int | None:
    if raw is None:
        return None
    if type(raw) is not int:
        raise ValueError(f"{label} must be an integer or null")
    return raw


def _opt_nonneg_float(raw: object, *, label: str) -> float | None:
    if raw is None:
        return None
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raise ValueError(f"{label} must be a number or null")
    value = float(raw)
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{label} must be finite and non-negative")
    return value


def _req_bool(raw: object, *, label: str) -> bool:
    if type(raw) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return raw


def _req_str(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{label} must be a non-empty string")
    return raw


def _opt_str(raw: object, *, label: str) -> str | None:
    if raw is None:
        return None
    return _req_str(raw, label=label)


def _opt_reason(raw: object, *, label: str) -> CompactionReasonLiteral | None:
    if raw is None:
        return None
    if raw == "threshold":
        return "threshold"
    if raw == "manual":
        return "manual"
    raise ValueError(f"{label} must be 'threshold', 'manual', or null")


def _sequence(raw: object, *, label: str) -> Sequence[object]:
    if isinstance(raw, (list, tuple)):
        return raw
    raise ValueError(f"{label} must be a list")


_PRE_PRUNE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "superseded_reads_pruned",
        "cache_protected_skips",
        "shaken_results",
        "shaken_blocks",
        "pruned_tokens_saved",
        "shaken_tokens_saved",
        "estimated_tokens_saved",
    }
)


@dataclass(frozen=True, slots=True)
class PrePruneStats:
    """Durable zero-LLM superseded-read pruning and mechanical shaking statistics."""

    superseded_reads_pruned: int = 0
    cache_protected_skips: int = 0
    shaken_results: int = 0
    shaken_blocks: int = 0
    pruned_tokens_saved: int = 0
    shaken_tokens_saved: int = 0
    estimated_tokens_saved: int = 0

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
        data = _strict_mapping(raw, keys=_PRE_PRUNE_KEYS, label=label)
        return cls(
            superseded_reads_pruned=_req_nonneg_int(data["superseded_reads_pruned"], label=f"{label}.superseded_reads_pruned"),
            cache_protected_skips=_req_nonneg_int(data["cache_protected_skips"], label=f"{label}.cache_protected_skips"),
            shaken_results=_req_nonneg_int(data["shaken_results"], label=f"{label}.shaken_results"),
            shaken_blocks=_req_nonneg_int(data["shaken_blocks"], label=f"{label}.shaken_blocks"),
            pruned_tokens_saved=_req_nonneg_int(data["pruned_tokens_saved"], label=f"{label}.pruned_tokens_saved"),
            shaken_tokens_saved=_req_nonneg_int(data["shaken_tokens_saved"], label=f"{label}.shaken_tokens_saved"),
            estimated_tokens_saved=_req_nonneg_int(data["estimated_tokens_saved"], label=f"{label}.estimated_tokens_saved"),
        )


_CUMULATIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "compaction_count",
        "manual_count",
        "threshold_count",
        "covered_bytes",
        "dropped_bytes",
        "replacement_bytes",
        "pre_prune",
    }
)


@dataclass(frozen=True, slots=True)
class CompactionTotals:
    """Session-lifetime compaction and zero-LLM pre-pruning totals."""

    compaction_count: int = 0
    manual_count: int = 0
    threshold_count: int = 0
    covered_bytes: int = 0
    dropped_bytes: int = 0
    replacement_bytes: int = 0
    pre_prune: PrePruneStats = PrePruneStats()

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
        data = _strict_mapping(raw, keys=_CUMULATIVE_KEYS, label=label)
        return cls(
            compaction_count=_req_nonneg_int(data["compaction_count"], label=f"{label}.compaction_count"),
            manual_count=_req_nonneg_int(data["manual_count"], label=f"{label}.manual_count"),
            threshold_count=_req_nonneg_int(data["threshold_count"], label=f"{label}.threshold_count"),
            covered_bytes=_req_nonneg_int(data["covered_bytes"], label=f"{label}.covered_bytes"),
            dropped_bytes=_req_nonneg_int(data["dropped_bytes"], label=f"{label}.dropped_bytes"),
            replacement_bytes=_req_nonneg_int(data["replacement_bytes"], label=f"{label}.replacement_bytes"),
            pre_prune=PrePruneStats.from_payload(data["pre_prune"], label=f"{label}.pre_prune"),
        )


_SEGMENT_KEYS: Final[frozenset[str]] = frozenset(
    {"category", "label", "count", "characters", "reasoning_characters", "image_bytes", "share_percent", "estimated_tokens"}
)


@dataclass(frozen=True, slots=True)
class ContextSegmentBreakdown:
    """Measured size and share of one context category in the newest dispatched window."""

    category: ContextSegmentCategory
    label: str
    count: int
    characters: int
    reasoning_characters: int = 0
    image_bytes: int = 0
    share_percent: float | None = None
    estimated_tokens: int | None = None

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
        data = _strict_mapping(raw, keys=_SEGMENT_KEYS, label=label)
        raw_cat = data["category"]
        if not is_segment_category(raw_cat):
            raise ValueError(f"{label}.category has unsupported category: {raw_cat!r}")
        category = _SEGMENT_CATEGORY_MAP[raw_cat]
        return cls(
            category=category,
            label=_req_str(data["label"], label=f"{label}.label"),
            count=_req_nonneg_int(data["count"], label=f"{label}.count"),
            characters=_req_nonneg_int(data["characters"], label=f"{label}.characters"),
            reasoning_characters=_req_nonneg_int(data["reasoning_characters"], label=f"{label}.reasoning_characters"),
            image_bytes=_req_nonneg_int(data["image_bytes"], label=f"{label}.image_bytes"),
            share_percent=_opt_nonneg_float(data["share_percent"], label=f"{label}.share_percent"),
            estimated_tokens=_opt_nonneg_int(data["estimated_tokens"], label=f"{label}.estimated_tokens"),
        )


_TOOL_SLICE_KEYS: Final[frozenset[str]] = frozenset({"tool_name", "calls", "characters", "image_count", "image_bytes", "share_percent"})


@dataclass(frozen=True, slots=True)
class ToolContextSlice:
    """Aggregated context footprint for one tool (or remainder rollup) in the active window."""

    tool_name: str
    calls: int
    characters: int
    image_count: int | None = None
    image_bytes: int | None = None
    share_percent: float | None = None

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
        data = _strict_mapping(raw, keys=_TOOL_SLICE_KEYS, label=label)
        return cls(
            tool_name=_req_str(data["tool_name"], label=f"{label}.tool_name"),
            calls=_req_nonneg_int(data["calls"], label=f"{label}.calls"),
            characters=_req_nonneg_int(data["characters"], label=f"{label}.characters"),
            image_count=_opt_nonneg_int(data["image_count"], label=f"{label}.image_count"),
            image_bytes=_opt_nonneg_int(data["image_bytes"], label=f"{label}.image_bytes"),
            share_percent=_opt_nonneg_float(data["share_percent"], label=f"{label}.share_percent"),
        )


_GATE_KEYS: Final[frozenset[str]] = frozenset(
    {"enabled", "threshold_tokens", "reserve_tokens", "trigger_tokens", "keep_recent_tokens", "explicit_threshold", "headroom_to_trigger_tokens"}
)


@dataclass(frozen=True, slots=True)
class CompactionGateStats:
    """Resolved auto-compaction trigger configuration and remaining headroom."""

    enabled: bool
    threshold_tokens: int
    reserve_tokens: int
    trigger_tokens: int
    keep_recent_tokens: int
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
        data = _strict_mapping(raw, keys=_GATE_KEYS, label=label)
        return cls(
            enabled=_req_bool(data["enabled"], label=f"{label}.enabled"),
            threshold_tokens=_req_nonneg_int(data["threshold_tokens"], label=f"{label}.threshold_tokens"),
            reserve_tokens=_req_nonneg_int(data["reserve_tokens"], label=f"{label}.reserve_tokens"),
            trigger_tokens=_req_nonneg_int(data["trigger_tokens"], label=f"{label}.trigger_tokens"),
            keep_recent_tokens=_req_nonneg_int(data["keep_recent_tokens"], label=f"{label}.keep_recent_tokens"),
            explicit_threshold=_req_bool(data["explicit_threshold"], label=f"{label}.explicit_threshold"),
            headroom_to_trigger_tokens=_opt_int(data["headroom_to_trigger_tokens"], label=f"{label}.headroom_to_trigger_tokens"),
        )


_TELEMETRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "provider_name",
        "model_name",
        "dispatch_sequence",
        "dispatch_interrupted",
        "context_window",
        "input_limit_tokens",
        "measured_input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "uncached_input_tokens",
        "cache_hit_percent",
        "stored_estimate_tokens",
        "effective_input_tokens",
        "tokens_per_character",
        "window_message_characters",
        "tool_schema_characters",
        "tool_count",
        "unknown_image_inventory",
        "trailing_events",
        "trailing_stored_estimate_tokens",
    }
)


@dataclass(frozen=True, slots=True)
class ContextWindowTelemetry:
    """Truthful model-window, cache, and dispatch measurements plus trailing un-dispatched delta."""

    provider_name: str | None = None
    model_name: str | None = None
    dispatch_sequence: int | None = None
    dispatch_interrupted: bool = False
    context_window: int | None = None
    input_limit_tokens: int | None = None
    measured_input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_hit_percent: float | None = None
    stored_estimate_tokens: int | None = None
    effective_input_tokens: int | None = None
    tokens_per_character: float | None = None
    window_message_characters: int | None = None
    tool_schema_characters: int | None = None
    tool_count: int | None = None
    unknown_image_inventory: bool = False
    trailing_events: int = 0
    trailing_stored_estimate_tokens: int = 0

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
        data = _strict_mapping(raw, keys=_TELEMETRY_KEYS, label=label)
        return cls(
            provider_name=_opt_str(data["provider_name"], label=f"{label}.provider_name"),
            model_name=_opt_str(data["model_name"], label=f"{label}.model_name"),
            dispatch_sequence=_opt_nonneg_int(data["dispatch_sequence"], label=f"{label}.dispatch_sequence"),
            dispatch_interrupted=_req_bool(data["dispatch_interrupted"], label=f"{label}.dispatch_interrupted"),
            context_window=_opt_nonneg_int(data["context_window"], label=f"{label}.context_window"),
            input_limit_tokens=_opt_nonneg_int(data["input_limit_tokens"], label=f"{label}.input_limit_tokens"),
            measured_input_tokens=_opt_nonneg_int(data["measured_input_tokens"], label=f"{label}.measured_input_tokens"),
            cache_read_tokens=_opt_nonneg_int(data["cache_read_tokens"], label=f"{label}.cache_read_tokens"),
            cache_write_tokens=_opt_nonneg_int(data["cache_write_tokens"], label=f"{label}.cache_write_tokens"),
            uncached_input_tokens=_opt_nonneg_int(data["uncached_input_tokens"], label=f"{label}.uncached_input_tokens"),
            cache_hit_percent=_opt_nonneg_float(data["cache_hit_percent"], label=f"{label}.cache_hit_percent"),
            stored_estimate_tokens=_opt_nonneg_int(data["stored_estimate_tokens"], label=f"{label}.stored_estimate_tokens"),
            effective_input_tokens=_opt_nonneg_int(data["effective_input_tokens"], label=f"{label}.effective_input_tokens"),
            tokens_per_character=_opt_nonneg_float(data["tokens_per_character"], label=f"{label}.tokens_per_character"),
            window_message_characters=_opt_nonneg_int(data["window_message_characters"], label=f"{label}.window_message_characters"),
            tool_schema_characters=_opt_nonneg_int(data["tool_schema_characters"], label=f"{label}.tool_schema_characters"),
            tool_count=_opt_nonneg_int(data["tool_count"], label=f"{label}.tool_count"),
            unknown_image_inventory=_req_bool(data["unknown_image_inventory"], label=f"{label}.unknown_image_inventory"),
            trailing_events=_req_nonneg_int(data["trailing_events"], label=f"{label}.trailing_events"),
            trailing_stored_estimate_tokens=_req_nonneg_int(
                data["trailing_stored_estimate_tokens"], label=f"{label}.trailing_stored_estimate_tokens"
            ),
        )


_COMPACTION_SNAPSHOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "active_covered_from_sequence",
        "active_covered_to_sequence",
        "active_covered_bytes",
        "active_dropped_bytes",
        "last_reason",
        "last_covered_events",
        "last_replacement_bytes",
        "last_pre_prune",
        "cumulative",
        "live_reclaimable",
    }
)


@dataclass(frozen=True, slots=True)
class CompactionSnapshotStats:
    """Active window projection, latest pre-prune breakdown, lifetime totals, and live reclaimable."""

    active_covered_from_sequence: int | None = None
    active_covered_to_sequence: int | None = None
    active_covered_bytes: int | None = None
    active_dropped_bytes: int | None = None
    last_reason: CompactionReasonLiteral | None = None
    last_covered_events: int | None = None
    last_replacement_bytes: int | None = None
    last_pre_prune: PrePruneStats | None = None
    cumulative: CompactionTotals = CompactionTotals()
    live_reclaimable: PrePruneStats = PrePruneStats()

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
        data = _strict_mapping(raw, keys=_COMPACTION_SNAPSHOT_KEYS, label=label)
        raw_pre = data["last_pre_prune"]
        return cls(
            active_covered_from_sequence=_opt_nonneg_int(data["active_covered_from_sequence"], label=f"{label}.active_covered_from_sequence"),
            active_covered_to_sequence=_opt_nonneg_int(data["active_covered_to_sequence"], label=f"{label}.active_covered_to_sequence"),
            active_covered_bytes=_opt_nonneg_int(data["active_covered_bytes"], label=f"{label}.active_covered_bytes"),
            active_dropped_bytes=_opt_nonneg_int(data["active_dropped_bytes"], label=f"{label}.active_dropped_bytes"),
            last_reason=_opt_reason(data["last_reason"], label=f"{label}.last_reason"),
            last_covered_events=_opt_nonneg_int(data["last_covered_events"], label=f"{label}.last_covered_events"),
            last_replacement_bytes=_opt_nonneg_int(data["last_replacement_bytes"], label=f"{label}.last_replacement_bytes"),
            last_pre_prune=None if raw_pre is None else PrePruneStats.from_payload(raw_pre, label=f"{label}.last_pre_prune"),
            cumulative=CompactionTotals.from_payload(data["cumulative"], label=f"{label}.cumulative"),
            live_reclaimable=PrePruneStats.from_payload(data["live_reclaimable"], label=f"{label}.live_reclaimable"),
        )


_REPORT_KEYS: Final[frozenset[str]] = frozenset({"telemetry", "gate", "segments", "top_tools", "compaction"})


@dataclass(frozen=True, slots=True)
class ContextStatsReport:
    """Complete typed snapshot of one session's context window, cache, segments, and compaction savings."""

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
            data = _strict_mapping(raw, keys=_REPORT_KEYS, label="context_stats")
            return cls(
                telemetry=ContextWindowTelemetry.from_payload(data["telemetry"]),
                gate=CompactionGateStats.from_payload(data["gate"]),
                segments=tuple(
                    ContextSegmentBreakdown.from_payload(item, label=f"segments[{idx}]")
                    for idx, item in enumerate(_sequence(data["segments"], label="segments"))
                ),
                top_tools=tuple(
                    ToolContextSlice.from_payload(item, label=f"top_tools[{idx}]")
                    for idx, item in enumerate(_sequence(data["top_tools"], label="top_tools"))
                ),
                compaction=CompactionSnapshotStats.from_payload(data["compaction"]),
            )
        except ValueError:
            return None


class ContextStatsRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _ContextStatsQuery:
    name: str = CONTEXT_STATS_QUERY

    def ask(self, services: ToolServices, request: ContextStatsRequest | None = None) -> ContextStatsReport | None:
        req = ContextStatsRequest() if request is None else request
        value = services.query(self.name, req.model_dump())
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise QueryContractError(f"query {self.name!r} must answer with a JSON object")
        report = ContextStatsReport.from_query(value)
        if report is None:
            raise QueryContractError(f"query {self.name!r} answered outside its request/answer contract")
        return report

    def bind(self, handler: Callable[[ContextStatsRequest, PluginQueryCaller], ContextStatsReport | None]) -> PluginQuery:
        def invoke(arguments: Mapping[str, object], caller: PluginQueryCaller) -> Mapping[str, object] | None:
            req = ContextStatsRequest.model_validate(arguments)
            ans = handler(req, caller)
            return None if ans is None else ans.as_payload()

        return PluginQuery(name=self.name, handler=invoke)


CONTEXT_STATS = _ContextStatsQuery()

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
