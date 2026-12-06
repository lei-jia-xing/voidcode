"""Single-drive in-memory guard against repeated failing tool-call loops."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ...sdk.codec import decode_provider_result, decode_tool_result
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolCall, ToolFailure, ToolResult
from ..events import EventType
from ..execution import wire_object
from ..storage.store import StoredEvent

DEFAULT_LOOP_GUARD_THRESHOLD = 3
DEFAULT_LOOP_GUARD_HARD_STOP = 5
_ARGUMENT_SUMMARY_LIMIT = 400
_ERROR_SUMMARY_LIMIT = 200

_VERBATIM_ARG_KEY_RE = re.compile(
    r"(?:^|[_-])(?:paths?|files?|filepaths?|filenames?|dirs?|directories?|cwd|urls?|uris?"
    r"|skip|offset|limit|page(?:num|index|size)?|cursor|since|before|after|start|from|first|take|line)(?:[_-]|$)",
    re.IGNORECASE,
)
_PATH_TOKEN_RE = re.compile(r"[/\\]|\.[A-Za-z0-9_-]{1,8}$")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_DIGITS_RE = re.compile(r"\d+")
_WS_RE = re.compile(r"\s+")
_UNRESOLVED_MARKERS = (
    "is not in the active capability revision",
    "outside this session's profile scope",
    "outside the captured origin scope",
)


@dataclass(frozen=True, slots=True)
class LoopGuardAction:
    """Corrective action raised when repeated failing tool calls stall a drive."""

    kind: str  # "steer" | "abort"
    count: int
    tool_name: str
    message: str


def canonicalize_tool_value(value: object) -> object:
    """Canonicalize arguments with sorted keys and deterministic primitive wrappers."""
    if isinstance(value, (list, tuple)):
        return [canonicalize_tool_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): canonicalize_tool_value(val) for key, val in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return value


def _normalize_digits(text: str) -> str:
    parts = re.split(r"(\s+)", text)
    return "".join(part if _PATH_TOKEN_RE.search(part) else _DIGITS_RE.sub("<n>", part) for part in parts)


def normalize_tool_value(value: object, *, key: str | None = None) -> object:
    """Normalize minor numeric prose tweaks while keeping paths and pagination keys verbatim."""
    if isinstance(value, (list, tuple)):
        return [normalize_tool_value(item, key=key) for item in value]
    snake = None if key is None else _CAMEL_BOUNDARY_RE.sub(r"\1_\2", key)
    verbatim = snake is not None and bool(_VERBATIM_ARG_KEY_RE.search(snake))
    if isinstance(value, str):
        return ["str", value if verbatim else _normalize_digits(value)]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value if verbatim else ["num"]
    if isinstance(value, Mapping):
        return _normalized_args_dict(value)
    return value


def _canonical_args_dict(arguments: Mapping[str, object]) -> dict[str, object]:
    return {str(key): canonicalize_tool_value(val) for key, val in sorted(arguments.items(), key=lambda kv: str(kv[0]))}


def _normalized_args_dict(arguments: Mapping[str, object]) -> dict[str, object]:
    return {
        str(item_key): normalize_tool_value(item_val, key=str(item_key))
        for item_key, item_val in sorted(arguments.items(), key=lambda kv: str(kv[0]))
    }


def _summarize(text: str, limit: int) -> str:
    compact = _WS_RE.sub(" ", text).strip()
    if len(compact) <= limit:
        return compact
    return f"{compact[:limit]}..."


def _is_unresolved_error(error_text: str) -> bool:
    lowered = error_text.lower()
    return any(marker in lowered for marker in _UNRESOLVED_MARKERS)


class ToolCallLoopGuard:
    """In-memory consecutive failing tool-call loop detector for one drive."""

    def __init__(
        self,
        *,
        threshold: int = DEFAULT_LOOP_GUARD_THRESHOLD,
        hard_stop: int = DEFAULT_LOOP_GUARD_HARD_STOP,
    ) -> None:
        self._threshold = max(2, threshold)
        self._hard_stop = max(self._threshold + 1, hard_stop)
        self._last_exact_hash: str | None = None
        self._last_normalized_hash: str | None = None
        self._last_error_head: str | None = None
        self._streak = 0
        self._unresolved_streak = 0

    def reset(self) -> None:
        """Clear consecutive failing streak after productive progress or text answer."""
        self._last_exact_hash = None
        self._last_normalized_hash = None
        self._last_error_head = None
        self._streak = 0
        self._unresolved_streak = 0

    def record_batch(
        self,
        calls: Sequence[ToolCall],
        results: Sequence[ToolResult],
        *,
        interrupted_count: int = 0,
    ) -> LoopGuardAction | None:
        """Record one completed native batch and return steering/abort on failing loop."""
        if not calls or not results:
            self.reset()
            return None
        # Only track turns where the entire batch failed without any successful call.
        failures = [res for res in results if isinstance(res, ToolFailure)]
        if interrupted_count > 0 or len(failures) != len(calls):
            self.reset()
            return None

        error_heads = [_summarize(res.error, _ERROR_SUMMARY_LIMIT) for res in failures]
        combined_error = error_heads[0] if error_heads else "tool failed"
        if all(_is_unresolved_error(err) for err in error_heads):
            self._unresolved_streak += 1
            if self._unresolved_streak >= self._hard_stop:
                return LoopGuardAction(
                    kind="abort",
                    count=self._unresolved_streak,
                    tool_name=calls[-1].tool_name,
                    message=(
                        f"ToolCallLoopGuard stopped run after {self._unresolved_streak} consecutive turns "
                        f"calling unavailable tool(s) (latest: {calls[-1].tool_name}: {combined_error})."
                    ),
                )
            if self._unresolved_streak >= self._threshold:
                return LoopGuardAction(
                    kind="steer",
                    count=self._unresolved_streak,
                    tool_name=calls[-1].tool_name,
                    message=(
                        f"[Loop guard] Tool {calls[-1].tool_name!r} failed {self._unresolved_streak} consecutive times "
                        f"as unavailable/denied ({combined_error}). Use only declared visible tools."
                    ),
                )
        else:
            self._unresolved_streak = 0

        exact_calls = sorted(
            json.dumps([c.tool_name, json_wire_object(_canonical_args_dict(c.arguments))], sort_keys=True, ensure_ascii=False) for c in calls
        )
        exact_hash = json.dumps(exact_calls)
        normalized_calls = sorted(
            json.dumps([c.tool_name, json_wire_object(_normalized_args_dict(c.arguments))], sort_keys=True, ensure_ascii=False) for c in calls
        )
        normalized_hash = json.dumps(normalized_calls)
        error_sig = json.dumps(error_heads, ensure_ascii=False)

        if exact_hash == self._last_exact_hash or (normalized_hash == self._last_normalized_hash and error_sig == self._last_error_head):
            self._streak += 1
        else:
            self._streak = 1

        self._last_exact_hash = exact_hash
        self._last_normalized_hash = normalized_hash
        self._last_error_head = error_sig

        if self._streak < self._threshold:
            return None

        primary = calls[0]
        args_summary = _summarize(
            json.dumps(json_wire_object(_canonical_args_dict(primary.arguments)), sort_keys=True, ensure_ascii=False),
            _ARGUMENT_SUMMARY_LIMIT,
        )
        if self._streak >= self._hard_stop:
            return LoopGuardAction(
                kind="abort",
                count=self._streak,
                tool_name=primary.tool_name,
                message=(
                    f"ToolCallLoopGuard stopped run after {self._streak} consecutive identical failed calls "
                    f"to {primary.tool_name}({args_summary}): {combined_error}."
                ),
            )
        return LoopGuardAction(
            kind="steer",
            count=self._streak,
            tool_name=primary.tool_name,
            message=(
                f"[Loop guard] {primary.tool_name} failed {self._streak} consecutive times with matching inputs "
                f"({args_summary}): {combined_error}. Change arguments, investigate why it fails, or stop retrying."
            ),
        )


def last_completed_native_batch(events: Sequence[StoredEvent]) -> tuple[int, tuple[ToolCall, ...], tuple[ToolResult, ...], int] | None:
    """Return ``(batch_sequence, calls, results, interrupted_count)`` for the newest completed native batch."""
    last_turn_seq: int | None = None
    calls: tuple[ToolCall, ...] = ()
    for event in reversed(events):
        if event.event_type == EventType.MODEL_TURN:
            turn = decode_provider_result(wire_object(event.payload["result"], "model turn"))
            last_turn_seq = event.sequence
            calls = turn.tool_calls
            break
        if event.event_type == EventType.USER_MESSAGE:
            break
    if last_turn_seq is None:
        return None
    if not calls:
        return (last_turn_seq, (), (), 0)
    results: list[ToolResult] = []
    interrupted = 0
    for event in events:
        if event.sequence <= last_turn_seq:
            continue
        if event.payload.get("deferred") is True:
            continue
        if event.payload.get("batch_sequence") != last_turn_seq:
            continue
        if event.event_type == EventType.TOOL_COMPLETED:
            results.append(decode_tool_result(wire_object(event.payload["result"], "tool result")))
        elif event.event_type == EventType.TOOL_INTERRUPTED:
            interrupted += 1
            results.append(decode_tool_result(wire_object(event.payload["result"], "tool result")))
    if len(results) != len(calls):
        return None
    return (last_turn_seq, calls, tuple(results), interrupted)
