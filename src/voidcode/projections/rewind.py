"""Abandoned-branch summary projection helpers for session rewind."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ..core.events import EventType
from ..core.execution import bound_session_events, wire_object
from ..core.storage.store import StoredEvent
from ..sdk.codec import decode_provider_result, decode_tool_call, decode_tool_result
from ..sdk.tools import ToolFailure, clip_utf8_bytes

if TYPE_CHECKING:
    from ..core.engine import Core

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


def prepare_branch_summary(
    core: Core,
    session_id: str,
    *,
    before_sequence: int | None = None,
    through_sequence: int | None = None,
    carry_summary: bool = False,
    branch_summary: str | None = None,
) -> str | None:
    """Resolve an explicit or deterministically projected abandoned-branch summary."""
    if branch_summary is not None or not carry_summary:
        return branch_summary
    plan = core.rewind_plan(
        session_id,
        before_sequence=before_sequence,
        through_sequence=through_sequence,
    )
    session = core.session(session_id)
    events = bound_session_events(core.store, session)
    return summarize_abandoned_branch(events, after_sequence=plan.through_sequence)
