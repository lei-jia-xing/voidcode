"""Bound consecutive failed tool calls and batches within one drive."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ...sdk.codec import decode_provider_result, decode_tool_result
from ...sdk.tools import ToolCall, ToolFailure, ToolResult
from ..events import EventType
from ..execution import wire_object
from ..storage.store import StoredEvent, canonical_json

_WARN_AFTER = 3
_STOP_AFTER = 5


@dataclass(frozen=True, slots=True)
class LoopGuardAction:
    kind: Literal["steer", "abort"]
    count: int
    message: str


class ToolCallLoopGuard:
    """Detect repeated identical failing tool calls even across mixed-success batches."""

    def __init__(self) -> None:
        self._last_batch = 0
        self._failing_streaks: dict[tuple[str, str], int] = {}
        self._unavailable_streaks: dict[tuple[str, str], int] = {}
        self._last_failed_sigs: set[tuple[str, str]] = set()
        self._unavailable_batches = 0

    def _reset(self) -> None:
        self._failing_streaks.clear()
        self._unavailable_streaks.clear()
        self._last_failed_sigs.clear()
        self._unavailable_batches = 0

    def check(self, events: Sequence[StoredEvent]) -> LoopGuardAction | None:
        """Inspect only the latest committed native batch, once before dispatch."""
        for index in range(len(events) - 1, -1, -1):
            event = events[index]
            if event.sequence <= self._last_batch or event.event_type == EventType.USER_MESSAGE:
                return None
            if event.event_type != EventType.MODEL_TURN:
                continue
            calls = decode_provider_result(wire_object(event.payload["result"], "model turn")).tool_calls
            results: list[ToolResult] = []
            interrupted = 0
            for item in events[index + 1 :]:
                if item.event_type not in (EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED):
                    continue
                if item.payload.get("deferred") is True or item.payload.get("batch_sequence") != event.sequence:
                    continue
                interrupted += item.event_type == EventType.TOOL_INTERRUPTED
                results.append(decode_tool_result(wire_object(item.payload["result"], "tool result")))
            if len(results) != len(calls):
                return None
            self._last_batch = event.sequence
            return self.record_batch(calls, results, interrupted_count=interrupted)
        return None

    def record_batch(
        self,
        calls: Sequence[ToolCall],
        results: Sequence[ToolResult],
        *,
        interrupted_count: int = 0,
    ) -> LoopGuardAction | None:
        if not calls or interrupted_count:
            self._reset()
            return None

        batch_failures: list[tuple[ToolCall, ToolFailure, tuple[str, str]]] = []
        succeeded_sigs: set[tuple[str, str]] = set()
        for call, result in zip(calls, results, strict=True):
            sig = (call.tool_name, canonical_json(call.arguments))
            if isinstance(result, ToolFailure):
                batch_failures.append((call, result, sig))
            else:
                succeeded_sigs.add(sig)

        if not batch_failures:
            self._reset()
            return None

        # A previously failing call succeeding in this batch is genuine progress:
        # reset accumulated streaks rather than penalizing partial recovery.
        if self._last_failed_sigs & succeeded_sigs:
            self._reset()
            return None

        # Track consecutive failing signatures across batches even when unrelated sibling
        # calls succeed in the same batch (e.g. [read(ok), edit(fail)] repeated N times).
        next_fail_streaks: dict[tuple[str, str], int] = {}
        next_unavail_streaks: dict[tuple[str, str], int] = {}
        for _call, failure, sig in batch_failures:
            if sig in succeeded_sigs:
                continue
            next_fail_streaks[sig] = self._failing_streaks.get(sig, 0) + 1
            if failure.diagnostics is not None and failure.diagnostics.kind == "tool_unavailable":
                next_unavail_streaks[sig] = self._unavailable_streaks.get(sig, 0) + 1

        self._failing_streaks = next_fail_streaks
        self._unavailable_streaks = next_unavail_streaks
        self._last_failed_sigs = set(next_fail_streaks)

        all_failed_unavailable = len(batch_failures) == len(calls) and all(
            f.diagnostics is not None and f.diagnostics.kind == "tool_unavailable" for _, f, _ in batch_failures
        )
        self._unavailable_batches = self._unavailable_batches + 1 if all_failed_unavailable else 0

        worst_fail_sig: tuple[str, str] | None = None
        worst_fail_count = 0
        for sig, streak in self._failing_streaks.items():
            if streak > worst_fail_count:
                worst_fail_count = streak
                worst_fail_sig = sig

        worst_unavail_count = max(
            self._unavailable_batches,
            max(self._unavailable_streaks.values(), default=0),
        )
        count = max(worst_fail_count, worst_unavail_count)
        if count < _WARN_AFTER:
            return None

        if worst_unavail_count == count:
            reason = "unavailable tools"
            culprit = next(
                (call.tool_name for call, f, _ in batch_failures if f.diagnostics is not None and f.diagnostics.kind == "tool_unavailable"),
                calls[0].tool_name,
            )
        else:
            reason = "the same failed calls"
            culprit = worst_fail_sig[0] if worst_fail_sig is not None else batch_failures[0][0].tool_name

        detail = f"{count} consecutive batches with {reason} (including {culprit})"
        if count >= _STOP_AFTER:
            return LoopGuardAction("abort", count, f"ToolCallLoopGuard stopped run after {detail}.")
        return LoopGuardAction("steer", count, f"[Loop guard] {detail}.")
