"""Derived-session rewind validation and target resolution helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ...sdk._client_rewind_models import RewindPoint
from ...sdk.codec import decode_provider_result, decode_tool_call, decode_tool_result, encode_tool_call
from ...sdk.json_values import json_wire_object
from ...sdk.provider import ImageAttachment
from ...sdk.tools import ToolCall, ToolFailure, clip_utf8_bytes
from ..events import EventType
from ..execution import wire_object
from ..storage.store import StoredEvent

_TURN_EVENT_TYPES = frozenset({EventType.USER_MESSAGE, EventType.CONTINUATION_STARTED, EventType.WAKEUP_FIRED})


def decode_user_prompt_and_images(event: StoredEvent) -> tuple[str, tuple[ImageAttachment, ...]]:
    """Decode prompt text and attachments from a committed ``core.user_message`` event."""
    if event.event_type != EventType.USER_MESSAGE:
        raise ValueError(f"event {event.sequence} is {event.event_type}, expected {EventType.USER_MESSAGE}")
    content = event.payload.get("content")
    if not isinstance(content, str):
        raise ValueError(f"user message at sequence {event.sequence} has invalid content")
    raw_images = event.payload.get("images")
    images = tuple(ImageAttachment.from_payload(item) for item in raw_images) if isinstance(raw_images, (list, tuple)) else ()
    return content, images


def list_rewind_points(events: Sequence[StoredEvent]) -> tuple[RewindPoint, ...]:
    """Extract ordered user-turn rewind points from committed session events."""
    points: list[RewindPoint] = []
    turn_index = 0
    for event in events:
        if event.event_type != EventType.USER_MESSAGE:
            continue
        turn_index += 1
        prompt, images = decode_user_prompt_and_images(event)
        points.append(
            RewindPoint(
                sequence=event.sequence,
                through_sequence=event.sequence - 1,
                turn_index=turn_index,
                prompt=prompt,
                images=images,
            )
        )
    return tuple(points)


def rewind_turn_count(events: Sequence[StoredEvent]) -> int:
    """Count durable turns represented in a copied event prefix."""
    return sum(1 for event in events if event.event_type in _TURN_EVENT_TYPES)


def validate_prefix_batch_boundary(events: Sequence[StoredEvent]) -> None:
    """Ensure a copied event prefix leaves no unfinished native provider tool batch."""
    pending_calls: tuple[ToolCall, ...] = ()
    pending_index = 0
    batch_sequence: int | None = None
    for event in events:
        if event.event_type == EventType.MODEL_TURN:
            if pending_calls:
                raise ValueError("source history contains an unfinished native tool batch")
            turn = decode_provider_result(wire_object(event.payload["result"], "model turn"))
            if turn.tool_calls:
                pending_calls = turn.tool_calls
                pending_index = 0
                batch_sequence = event.sequence
        elif event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}:
            if event.payload.get("deferred") is True:
                continue
            if not pending_calls or event.payload.get("batch_sequence") != batch_sequence:
                raise ValueError("source history tool result crossed batch boundary")
            expected = pending_calls[pending_index]
            if wire_object(event.payload["call"], "tool call") != json_wire_object(encode_tool_call(expected)):
                raise ValueError("source history tool result mismatched its batch call")
            pending_index += 1
            if pending_index == len(pending_calls):
                pending_calls = ()
    if pending_calls:
        raise ValueError("cannot rewind into the middle of an unfinished tool batch")


def resolve_rewind_target(
    events: Sequence[StoredEvent],
    *,
    last_event_sequence: int,
    before_sequence: int | None,
    through_sequence: int | None,
) -> tuple[int, int | None, str | None, tuple[ImageAttachment, ...]]:
    """Resolve ``(through_sequence, rewound_user_sequence, restored_prompt, restored_images)``."""
    if before_sequence is not None and through_sequence is not None:
        raise ValueError("specify at most one of before_sequence or through_sequence")
    if before_sequence is not None:
        if type(before_sequence) is not int or not 1 <= before_sequence <= last_event_sequence:
            raise ValueError(f"before_sequence must be in 1..{last_event_sequence}")
        target = events[before_sequence - 1]
        if target.event_type != EventType.USER_MESSAGE:
            raise ValueError(f"event at sequence {before_sequence} is not a user message")
        prompt, images = decode_user_prompt_and_images(target)
        return before_sequence - 1, before_sequence, prompt, images
    if through_sequence is not None:
        if type(through_sequence) is not int or not 0 <= through_sequence <= last_event_sequence:
            raise ValueError(f"through_sequence must be in 0..{last_event_sequence}")
        if through_sequence < len(events) and events[through_sequence].event_type == EventType.USER_MESSAGE:
            next_user = events[through_sequence]
            prompt, images = decode_user_prompt_and_images(next_user)
            return through_sequence, next_user.sequence, prompt, images
        return through_sequence, None, None, ()
    latest_user = next((event for event in reversed(events) if event.event_type == EventType.USER_MESSAGE), None)
    if latest_user is None:
        raise ValueError("session has no user prompt to rewind")
    prompt, images = decode_user_prompt_and_images(latest_user)
    return latest_user.sequence - 1, latest_user.sequence, prompt, images


_MAX_BRANCH_SUMMARY_BYTES = 2048


def summarize_abandoned_branch(events: Sequence[StoredEvent], *, after_sequence: int) -> str | None:
    """Deterministically distill dead ends and findings from events dropped past a rewind cut."""
    dropped = [ev for ev in events if ev.sequence > after_sequence]
    if not dropped:
        return None
    prompts: list[str] = []
    failed_tools: list[str] = []
    attempted_tools: list[str] = []
    seen_tools: set[str] = set()
    last_assistant: str | None = None

    for ev in dropped:
        if ev.event_type == EventType.USER_MESSAGE:
            raw = ev.payload.get("content")
            if isinstance(raw, str) and raw.strip():
                line = " ".join(raw.strip().splitlines())
                prompts.append(line[:200] + ("..." if len(line) > 200 else ""))
        elif ev.event_type == EventType.MODEL_TURN:
            raw_res = ev.payload.get("result")
            if isinstance(raw_res, Mapping):
                try:
                    turn = decode_provider_result(wire_object(raw_res, "model turn"))
                except ValueError:
                    continue
                if turn.output and turn.output.strip():
                    last_assistant = " ".join(turn.output.strip().splitlines())
        elif ev.event_type in (EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED):
            raw_call = ev.payload.get("call")
            raw_res = ev.payload.get("result")
            if not isinstance(raw_call, Mapping) or not isinstance(raw_res, Mapping):
                continue
            try:
                call = decode_tool_call(wire_object(raw_call, "tool call"))
                res = decode_tool_result(wire_object(raw_res, "tool result"))
            except ValueError:
                continue
            if call.tool_name not in seen_tools:
                seen_tools.add(call.tool_name)
                attempted_tools.append(call.tool_name)
            if isinstance(res, ToolFailure):
                err = " ".join(res.error.strip().splitlines())[:180]
                failed_tools.append(f"{call.tool_name}: {err}")

    lines: list[str] = []
    if prompts:
        lines.append("Abandoned prompt(s):")
        lines.extend(f"- {p}" for p in prompts[:3])
    if attempted_tools:
        lines.append(f"Tools tried on abandoned branch: {', '.join(attempted_tools[:12])}")
    if failed_tools:
        lines.append("Dead ends / tool failures:")
        lines.extend(f"- {item}" for item in failed_tools[:6])
    if last_assistant:
        excerpt = last_assistant[:400] + ("..." if len(last_assistant) > 400 else "")
        lines.append(f"Last branch finding: {excerpt}")
    if not lines:
        return None
    raw_summary = "\n".join(lines)
    clipped, cut = clip_utf8_bytes(raw_summary, _MAX_BRANCH_SUMMARY_BYTES)
    return f"{clipped}..." if cut else clipped
