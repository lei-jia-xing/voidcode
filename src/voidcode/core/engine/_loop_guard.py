"""Bound consecutive failed tool batches within one drive."""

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
    def __init__(self) -> None:
        self._last_batch = 0
        self._last_calls: list[tuple[str, str]] = []
        self._repeats = 0
        self._unavailable = 0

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
        failures = [result for result in results if isinstance(result, ToolFailure)]
        if not calls or interrupted_count or len(failures) != len(calls):
            self._last_calls = []
            self._repeats = self._unavailable = 0
            return None

        # Call IDs and execution order may change across retries. Every argument matters.
        signature = sorted((call.tool_name, canonical_json(call.arguments)) for call in calls)
        self._repeats = self._repeats + 1 if signature == self._last_calls else 1
        self._last_calls = signature
        unavailable = all(f.diagnostics is not None and f.diagnostics.kind == "tool_unavailable" for f in failures)
        self._unavailable = self._unavailable + 1 if unavailable else 0
        count = max(self._repeats, self._unavailable)
        if count < _WARN_AFTER:
            return None
        reason = "unavailable tools" if self._unavailable == count else "the same failed calls"
        detail = f"{count} consecutive batches with {reason} (including {calls[0].tool_name})"
        if count >= _STOP_AFTER:
            return LoopGuardAction("abort", count, f"ToolCallLoopGuard stopped run after {detail}.")
        return LoopGuardAction("steer", count, f"[Loop guard] {detail}.")
