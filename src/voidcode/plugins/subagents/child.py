"""Child spawn and join primitives shared by the task surfaces."""

from __future__ import annotations

import time
from collections.abc import Mapping
from concurrent.futures import CancelledError

from voidcode.capabilities.agent_queries import AgentDefinition, apply_agent_profile, resolve_agent_model
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ChildOutcome, ChildServices, PluginServices

_PROGRESS_HEARTBEAT_SECONDS = 1.0


def emit_progress_note(
    context: ToolContext,
    text: str,
    *,
    child_session_id: str | None = None,
    status: str | None = None,
) -> None:
    """Emit one bounded progress chunk if the core invocation attached a progress sink."""
    emit = context.emit_tool_progress
    if emit is None or not text:
        return
    payload: dict[str, object] = {"stream": "stdout", "text": text}
    if context.run_id:
        payload["run_id"] = context.run_id
    if context.invocation_id:
        payload["invocation_id"] = context.invocation_id
    if child_session_id is not None:
        payload["child_session_id"] = child_session_id
    if status is not None:
        payload["status"] = status
    emit(payload)


def _parent_stopped(context: ToolContext) -> bool:
    """Whether this invocation's parent run was cancelled; checked between side effects."""
    signal = context.abort_signal
    return signal is not None and signal.cancelled


def _spawn_child(
    services: PluginServices,
    *,
    prompt: str,
    label: str,
    max_steps: int | None,
    profile: AgentDefinition | None,
    tool_allowlist: tuple[str, ...] | None,
    notify_on_completion: bool,
    origin_readonly: bool | None,
    result_schema: Mapping[str, object] | None = None,
    workspace_override: str | None = None,
) -> str:
    """Apply profile text, model role, and stance; a read-only parent keeps the child read-only."""
    body, readonly, tool_allowlist, max_steps = apply_agent_profile(profile, prompt, tool_allowlist, max_steps)
    model = resolve_agent_model(profile, services)
    child_id = services.spawn_child(
        body,
        label=label,
        tool_allowlist=tool_allowlist,
        max_steps=max_steps,
        readonly=readonly or origin_readonly is True,
        notify_on_completion=notify_on_completion,
        result_schema=result_schema,
        model=model,
        workspace_override=workspace_override,
    )
    return child_id


def _join_child_abortable(
    services: ChildServices,
    child_id: str,
    timeout_seconds: float,
    context: ToolContext,
) -> ChildOutcome | None:
    """Wait on one child run; ``None`` means the parent was stopped.

    Core's ``join_child`` wakes immediately on parent cancellation via its lease
    ``admission_guard``. Without a progress sink, block in a single call; with a
    progress sink, slice at ``_PROGRESS_HEARTBEAT_SECONDS`` solely to emit notes.
    """
    if _parent_stopped(context):
        return None
    if context.emit_tool_progress is None:
        try:
            outcome = services.join_child(child_id, timeout_seconds=timeout_seconds)
        except CancelledError:
            return None
        return None if _parent_stopped(context) else outcome

    remaining = timeout_seconds
    started_at = time.monotonic()
    last_progress = started_at
    slices = 0
    while True:
        if _parent_stopped(context):
            return None
        slice_seconds = min(_PROGRESS_HEARTBEAT_SECONDS, remaining)
        try:
            outcome = services.join_child(child_id, timeout_seconds=slice_seconds)
        except CancelledError:
            return None
        slices += 1
        if _parent_stopped(context):
            return None
        if outcome.status != "running" or remaining <= slice_seconds:
            if slices > 1 or outcome.status != "running":
                emit_progress_note(
                    context,
                    f"child {child_id[:8]}: {outcome.status}\n",
                    child_session_id=child_id,
                    status=outcome.status,
                )
            return outcome
        now = time.monotonic()
        if now - last_progress >= _PROGRESS_HEARTBEAT_SECONDS:
            last_progress = now
            emit_progress_note(
                context,
                f"waiting on child {child_id[:8]} ({now - started_at:.1f}s)\n",
                child_session_id=child_id,
                status=outcome.status,
            )
        remaining -= slice_seconds


def _is_reportable_current(outcome: ChildOutcome) -> bool:
    return outcome.run_id is not None and outcome.status not in ("running", "waiting")
