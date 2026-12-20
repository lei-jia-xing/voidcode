"""Derived-session rewind validation and target resolution helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import islice

from ...sdk._client_rewind_models import RewindPoint
from ...sdk.codec import decode_provider_result, encode_tool_call
from ...sdk.json_values import json_wire_object
from ...sdk.provider import ImageAttachment
from ...sdk.tools import ToolCall
from ..events import EventType
from ..storage.store import StoredEvent

_TURN_EVENT_TYPES = frozenset({EventType.USER_MESSAGE, EventType.CONTINUATION_STARTED})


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


def _scan_batches(events: Iterable[StoredEvent]) -> tuple[int, str | None]:
    """Return the last complete prefix length and the first batch violation, if any."""
    complete = 0
    pending_calls: tuple[ToolCall, ...] = ()
    pending_index = 0
    batch_sequence: int | None = None
    for index, event in enumerate(events, start=1):
        if event.event_type == EventType.MODEL_TURN:
            if pending_calls:
                return complete, "source history contains an unfinished native tool batch"
            pending_calls = decode_provider_result(event.object_field("result")).tool_calls
            pending_index = 0
            batch_sequence = event.sequence
        elif event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED} and event.payload.get("deferred") is not True:
            if not pending_calls or event.payload.get("batch_sequence") != batch_sequence:
                return complete, "source history tool result crossed batch boundary"
            if json_wire_object(event.object_field("call")) != encode_tool_call(pending_calls[pending_index]):
                return complete, "source history tool result mismatched its batch call"
            pending_index += 1
            if pending_index == len(pending_calls):
                pending_calls = ()
        if not pending_calls:
            complete = index
    if pending_calls:
        return complete, "cannot rewind into the middle of an unfinished tool batch"
    return complete, None


def validate_prefix_batch_boundary(events: Sequence[StoredEvent]) -> None:
    """An explicit root rewind must land exactly at the requested boundary."""
    _, error = _scan_batches(events)
    if error is not None:
        raise ValueError(error)


def safe_prefix_cut(events: Sequence[StoredEvent], target_through: int, *, minimum: int = 0) -> int:
    """Retreat a child cut to the last complete batch, preserving its birth event."""
    capped = min(target_through, len(events))
    if capped <= minimum:
        return min(minimum, len(events))
    complete, _ = _scan_batches(islice(events, capped))
    return max(minimum, complete)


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
