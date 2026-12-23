"""Model metrics shared by live events and replayed session history."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult


def _nonnegative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _cost(value: object) -> float | None:
    if (type(value) is int or type(value) is float) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None
    elapsed_ms: int | None = None
    ttft_ms: int | None = None

    @property
    def output_tps(self) -> float | None:
        return compute_output_tps(self.output_tokens, elapsed_ms=self.elapsed_ms, ttft_ms=self.ttft_ms)

    @staticmethod
    def from_event(payload: Mapping[str, object], entry_content: object = None) -> ModelUsage:
        usage: object = entry_content.usage if isinstance(entry_content, ProviderTurnResult) else None
        if usage is None:
            result = payload.get("result")
            if isinstance(result, ProviderTurnResult):
                usage = result.usage
            elif isinstance(result, Mapping):
                usage = result.get("usage")
        if usage is None:
            usage = payload.get("usage")
        if isinstance(usage, ProviderTokenUsage):
            input_tokens, output_tokens, cache_read, cache_write, cost = (
                usage.input_tokens,
                usage.output_tokens,
                usage.cache_read_tokens,
                usage.cache_write_tokens,
                usage.cost_usd,
            )
        elif isinstance(usage, Mapping):
            input_tokens, output_tokens, cache_read, cache_write, cost = (
                usage.get("input_tokens"),
                usage.get("output_tokens"),
                usage.get("cache_read_tokens"),
                usage.get("cache_write_tokens"),
                usage.get("cost_usd"),
            )
        else:
            input_tokens = output_tokens = cache_read = cache_write = cost = None
        explicit_cost = _cost(payload.get("cost_usd"))
        return ModelUsage(
            input_tokens=_nonnegative_int(input_tokens),
            output_tokens=_nonnegative_int(output_tokens),
            cache_read_tokens=_nonnegative_int(cache_read),
            cache_write_tokens=_nonnegative_int(cache_write),
            cost_usd=explicit_cost if explicit_cost is not None else _cost(cost),
            elapsed_ms=_nonnegative_int(payload.get("elapsed_ms")),
            ttft_ms=_nonnegative_int(payload.get("ttft_ms")),
        )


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
