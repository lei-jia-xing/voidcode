"""Bundled loop-guard plugin: bounds consecutive repeated failing tool batches per run."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from voidcode.sdk.hooks import (
    ContextContribution,
    InvocationFinishedFact,
    RunRequestedFact,
    TurnAbort,
    TurnGuardDecision,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin, parse_plugin_config
from voidcode.sdk.services import PluginServices

DEFAULT_WARN_AFTER = 3
DEFAULT_STOP_AFTER = 5
_MAX_TRACKED_SESSIONS = 256


class LoopGuardConfig(BaseModel):
    """Strict configuration for the ``loop_guard`` plugin."""

    model_config = ConfigDict(extra="forbid")

    warn_after: int = Field(default=DEFAULT_WARN_AFTER, ge=1, le=50)
    stop_after: int = Field(default=DEFAULT_STOP_AFTER, ge=1, le=100)

    @model_validator(mode="after")
    def _validate_thresholds(self) -> LoopGuardConfig:
        if self.warn_after > self.stop_after:
            raise ValueError("loop_guard warn_after must be <= stop_after")
        return self


@dataclass(frozen=True, slots=True)
class LoopGuardAction:
    """Computed loop-guard verdict for the latest completed tool batch."""

    kind: Literal["steer", "abort"]
    count: int
    message: str


@dataclass(slots=True)
class LoopGuardTracker:
    """Track consecutive repeated failing tool signatures across batches in one run."""

    warn_after: int = DEFAULT_WARN_AFTER
    stop_after: int = DEFAULT_STOP_AFTER
    last_batch: int = 0
    _failing_streaks: dict[tuple[str, str], int] = field(default_factory=dict)
    _unavailable_streaks: dict[tuple[str, str], int] = field(default_factory=dict)
    _last_failed_sigs: set[tuple[str, str]] = field(default_factory=set)
    _unavailable_batches: int = 0

    def reset(self) -> None:
        self._failing_streaks.clear()
        self._unavailable_streaks.clear()
        self._last_failed_sigs.clear()
        self._unavailable_batches = 0

    def record_batch(self, batch: Sequence[InvocationFinishedFact]) -> LoopGuardAction | None:
        """Process one completed native tool batch and return steering, abort, or None."""
        if not batch or any(item.interrupted for item in batch):
            self.reset()
            return None

        batch_failures: list[tuple[InvocationFinishedFact, tuple[str, str]]] = []
        succeeded_sigs: set[tuple[str, str]] = set()
        for item in batch:
            sig = (item.tool_name, item.arguments_digest or "")
            if item.status == "error":
                batch_failures.append((item, sig))
            else:
                succeeded_sigs.add(sig)

        if not batch_failures:
            self.reset()
            return None

        # A previously failing call succeeding in this batch is genuine progress:
        # reset accumulated streaks rather than penalizing partial recovery.
        if self._last_failed_sigs & succeeded_sigs:
            self.reset()
            return None

        # Track consecutive failing signatures across batches even when unrelated sibling
        # calls succeed in the same batch (e.g. [read(ok), edit(fail)] repeated N times).
        next_fail_streaks: dict[tuple[str, str], int] = {}
        next_unavail_streaks: dict[tuple[str, str], int] = {}
        for item, sig in batch_failures:
            if sig in succeeded_sigs:
                continue
            next_fail_streaks[sig] = self._failing_streaks.get(sig, 0) + 1
            if item.error_kind == "tool_unavailable":
                next_unavail_streaks[sig] = self._unavailable_streaks.get(sig, 0) + 1

        self._failing_streaks = next_fail_streaks
        self._unavailable_streaks = next_unavail_streaks
        self._last_failed_sigs = set(next_fail_streaks)

        all_failed_unavailable = len(batch_failures) == len(batch) and all(item.error_kind == "tool_unavailable" for item, _ in batch_failures)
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
        if count < self.warn_after:
            return None

        if worst_unavail_count == count:
            reason = "unavailable tools"
            culprit = next(
                (item.tool_name for item, _ in batch_failures if item.error_kind == "tool_unavailable"),
                batch[0].tool_name,
            )
        else:
            reason = "the same failed calls"
            culprit = worst_fail_sig[0] if worst_fail_sig is not None else batch_failures[0][0].tool_name

        detail = f"{count} consecutive batches with {reason} (including {culprit})"
        if count >= self.stop_after:
            return LoopGuardAction("abort", count, f"ToolCallLoopGuard stopped run after {detail}.")
        return LoopGuardAction("steer", count, f"[Loop guard] {detail}.")


@dataclass(slots=True)
class _SessionRunState:
    run_id: str
    cursor: int
    tracker: LoopGuardTracker


class _LoopGuardRuntime:
    """Ephemeral per-run loop tracker driven by public SDK facts via ``before_turn``."""

    def __init__(self, config: LoopGuardConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, _SessionRunState] = OrderedDict()

    def _initial_cursor(self, run_id: str, services: PluginServices) -> int:
        own_user = services.latest_event("core.user_message", run_id=run_id)
        if own_user is not None:
            return own_user.sequence
        latest_user = services.latest_event("core.user_message")
        if latest_user is not None:
            return latest_user.sequence
        return 0

    def before_turn(self, context: ToolContext, services: PluginServices) -> TurnGuardDecision:
        with self._lock:
            state = self._sessions.get(context.session_id)
            if state is None or state.run_id != context.run_id:
                state = _SessionRunState(
                    run_id=context.run_id,
                    cursor=self._initial_cursor(context.run_id, services),
                    tracker=LoopGuardTracker(
                        warn_after=self._config.warn_after,
                        stop_after=self._config.stop_after,
                    ),
                )
                self._sessions[context.session_id] = state
                self._sessions.move_to_end(context.session_id)
                while len(self._sessions) > _MAX_TRACKED_SESSIONS:
                    self._sessions.popitem(last=False)
            else:
                self._sessions.move_to_end(context.session_id)

            action: LoopGuardAction | None = None
            batches: dict[int, list[InvocationFinishedFact]] = {}
            while True:
                prev_cursor = state.cursor
                page = services.read_facts(after_sequence=prev_cursor, limit=200)
                for fact in page.facts:
                    if fact.run_id != context.run_id:
                        continue
                    if isinstance(fact, RunRequestedFact):
                        batches.clear()
                        state.tracker.reset()
                        action = None
                    elif isinstance(fact, InvocationFinishedFact) and fact.batch_sequence is not None:
                        if fact.batch_sequence <= state.tracker.last_batch:
                            continue
                        batches.setdefault(fact.batch_sequence, []).append(fact)
                state.cursor = page.next_sequence
                if not page.has_more:
                    break
                if page.next_sequence <= prev_cursor:
                    raise ValueError("loop_guard fact paging did not advance")

            for batch_seq, items in batches.items():
                state.tracker.last_batch = batch_seq
                action = state.tracker.record_batch(items)

            if action is None:
                return None
            if action.kind == "abort":
                return TurnAbort(action.message)
            return ContextContribution(action.message, role="system", cache_scope="dynamic")


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    """Create the bundled ``loop_guard`` plugin."""
    parsed = parse_plugin_config(config, "loop_guard", LoopGuardConfig)
    runtime = _LoopGuardRuntime(parsed)
    return Plugin(before_turn=runtime.before_turn)
