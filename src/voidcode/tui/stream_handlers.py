"""Stream event handling split by event family.

``handle_stream_event`` keeps the session/cursor guards that decide whether an
event may touch this UI at all, then delegates each event family to one small
handler. Ordering and scrollback commit points are unchanged from the original
single-method implementation.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from voidcode.core.events import EventType
from voidcode.projections.model_usage import ModelUsage
from voidcode.sdk._ask_models import AskRequest
from voidcode.sdk._client_common import StreamEvent
from voidcode.sdk._client_run_models import QueuedFollowup
from voidcode.sdk.codec import decode_tool_call, decode_tool_result
from voidcode.sdk.commands import CommandResult, ConfirmationRequest
from voidcode.sdk.icons import Icon
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import ToolCall, ToolResult
from voidcode.sdk.transcript import TranscriptEntry, TranscriptTool

from . import catalog, events
from .artifact_viewer import InteractiveArtifactViewer
from .composer_types import HISTORY_DEPTH
from .formatting import NoticeTone, action_hint, command_result_rows, prefixed_rows, safe, tone_slot
from .gates import (
    ActivationCommitted,
    ApprovalRequested,
    AskGate,
    AskRequested,
    ConfirmationGate,
    ConfirmationRequested,
    GateChange,
    GateDecided,
    RunTerminated,
    approval_gate_from_payload,
)
from .rendering import ActiveToolProgress, content_rows

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp

_TERMINAL_RUN_EVENTS = (EventType.RUN_COMPLETED, EventType.RUN_FAILED, EventType.RUN_INTERRUPTED)


def _nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True, slots=True)
class _UserMessagePayload:
    continuation_id: str | None
    prompt: str | None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _UserMessagePayload:
        content = payload.get("content")
        prompt = content.strip() if isinstance(content, str) and content.strip() else None
        return _UserMessagePayload(continuation_id=_nonempty_str(payload.get("continuation_id")), prompt=prompt)


@dataclass(frozen=True, slots=True)
class _ToolIntent:
    invocation_id: str
    call: ToolCall
    icon: Icon | None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _ToolIntent | None:
        invocation_id = _nonempty_str(payload.get("invocation_id"))
        raw_call = payload.get("call")
        if invocation_id is None or not isinstance(raw_call, Mapping):
            return None
        return _ToolIntent(invocation_id, decode_tool_call(raw_call), _tool_icon(payload.get("icon")))


def _notice_tone(raw: object) -> NoticeTone | None:
    if raw == "info":
        return "info"
    if raw == "success":
        return "success"
    if raw == "warning":
        return "warning"
    if raw == "error":
        return "error"
    return None


@dataclass(frozen=True, slots=True)
class _ToolProgressPayload:
    invocation_id: str
    stream_name: str
    text: str | None
    phase: str | None = None
    current: int | None = None
    total: int | None = None
    tone: NoticeTone | None = None
    label: str | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _ToolProgressPayload | None:
        invocation_id = _nonempty_str(payload.get("invocation_id"))
        raw_progress = payload.get("progress")
        if invocation_id is None or not isinstance(raw_progress, Mapping):
            return None
        text = _nonempty_str(raw_progress.get("text"))
        phase = _nonempty_str(raw_progress.get("phase"))
        raw_current = raw_progress.get("current")
        raw_total = raw_progress.get("total")
        current = raw_current if type(raw_current) is int and raw_current >= 0 else None
        total = raw_total if type(raw_total) is int and raw_total >= 1 else None
        tone = _notice_tone(raw_progress.get("tone"))
        label = _nonempty_str(raw_progress.get("label"))
        if text is None and phase is None and current is None and total is None:
            return None
        return _ToolProgressPayload(
            invocation_id=invocation_id,
            stream_name=str(raw_progress.get("stream", "stdout")),
            text=text,
            phase=phase,
            current=current,
            total=total,
            tone=tone,
            label=label,
        )


@dataclass(frozen=True, slots=True)
class _ToolTerminalPayload:
    invocation_id: str | None
    fallback_result: ToolResult | None

    @staticmethod
    def from_payload(payload: Mapping[str, object], *, has_transcript_tool: bool) -> _ToolTerminalPayload:
        fallback_result: ToolResult | None = None
        if not has_transcript_tool:
            raw_result = payload.get("result")
            if isinstance(raw_result, Mapping):
                fallback_result = decode_tool_result(raw_result)
        return _ToolTerminalPayload(
            invocation_id=_nonempty_str(payload.get("invocation_id")),
            fallback_result=fallback_result,
        )


@dataclass(frozen=True, slots=True)
class _TranscriptPayloadMeta:
    dispatch_id: str | None
    invocation_id: str | None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _TranscriptPayloadMeta:
        return _TranscriptPayloadMeta(
            dispatch_id=_nonempty_str(payload.get("dispatch_id")),
            invocation_id=_nonempty_str(payload.get("invocation_id")),
        )


@dataclass(frozen=True, slots=True)
class _CompositionRequestedPayload:
    tool_name: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _CompositionRequestedPayload:
        tool_name = payload.get("tool_name")
        return _CompositionRequestedPayload(tool_name=tool_name if isinstance(tool_name, str) else "tool")


@dataclass(frozen=True, slots=True)
class _CompositionSettledPayload:
    status: str
    tool_name: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _CompositionSettledPayload:
        status = payload.get("status")
        tool_name = payload.get("tool_name")
        return _CompositionSettledPayload(
            status=status if isinstance(status, str) else "settled",
            tool_name=tool_name if isinstance(tool_name, str) else "tool",
        )


@dataclass(frozen=True, slots=True)
class _ProviderProgressPayload:
    dispatch_id: str
    text_delta: str
    channel: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _ProviderProgressPayload | None:
        dispatch_id = _nonempty_str(payload.get("dispatch_id"))
        text_delta = _nonempty_str(payload.get("text_delta"))
        if dispatch_id is None or text_delta is None:
            return None
        return _ProviderProgressPayload(
            dispatch_id=dispatch_id,
            text_delta=text_delta,
            channel=str(payload.get("channel", "text")),
        )


@dataclass(frozen=True, slots=True)
class _CommandCompletedPayload:
    name: str
    result: CommandResult | None
    invocation_id: str | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _CommandCompletedPayload:
        raw_result = payload.get("result")
        return _CommandCompletedPayload(
            name=str(payload.get("name") or "command"),
            result=CommandResult.from_payload(raw_result) if isinstance(raw_result, Mapping) else None,
            invocation_id=_nonempty_str(payload.get("invocation_id")),
        )


@dataclass(frozen=True, slots=True)
class _ActivationCommittedPayload:
    to_revision_id: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _ActivationCommittedPayload:
        return _ActivationCommittedPayload(to_revision_id=str(payload.get("to_revision_id") or ""))


@dataclass(frozen=True, slots=True)
class _RunNoticePayload:
    status: Literal["interrupted", "failed"]
    detail: str | None
    stop_cause: str | None

    @staticmethod
    def from_event(event_type: EventType, payload: Mapping[str, object]) -> _RunNoticePayload:
        if event_type == EventType.RUN_INTERRUPTED:
            raw_reason = payload.get("reason")
            raw_cause = payload.get("stop_cause")
            return _RunNoticePayload(
                status="interrupted",
                detail=str(raw_reason) if raw_reason else None,
                stop_cause=raw_cause if isinstance(raw_cause, str) else None,
            )
        raw_error = payload.get("error")
        return _RunNoticePayload(
            status="failed",
            detail=str(raw_error) if raw_error else None,
            stop_cause=None,
        )


@dataclass(frozen=True, slots=True)
class _ObserverErrorPayload:
    error: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _ObserverErrorPayload:
        return _ObserverErrorPayload(error=str(payload.get("error") or "Observer failed"))


@dataclass(frozen=True, slots=True)
class _PluginNoticePayload:
    owner: str
    level: NoticeTone
    message: str
    ephemeral: bool
    detail_uri: str | None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _PluginNoticePayload | None:
        message = _nonempty_str(payload.get("message"))
        if message is None:
            return None
        owner = _nonempty_str(payload.get("owner")) or "plugin"
        raw_level = payload.get("level")
        level: NoticeTone
        if raw_level == "success":
            level = "success"
        elif raw_level == "warning":
            level = "warning"
        elif raw_level == "error":
            level = "error"
        else:
            level = "info"
        ephemeral = payload.get("ephemeral") is True
        detail_uri = _nonempty_str(payload.get("detail_uri"))
        return _PluginNoticePayload(owner=owner, level=level, message=message, ephemeral=ephemeral, detail_uri=detail_uri)


@dataclass(frozen=True, slots=True)
class _HookInvokedPayload:
    owner: str
    kind: str
    outcome: str
    note: str | None
    failure: str | None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> _HookInvokedPayload:
        return _HookInvokedPayload(
            owner=_nonempty_str(payload.get("owner")) or "hook",
            kind=_nonempty_str(payload.get("kind")) or "hook",
            outcome=_nonempty_str(payload.get("outcome")) or "silent",
            note=_nonempty_str(payload.get("note")),
            failure=_nonempty_str(payload.get("failure")),
        )


def _followup_from_payload(payload: Mapping[str, object], *, revision_id: str) -> QueuedFollowup | None:
    cid = _nonempty_str(payload.get("continuation_id"))
    prompt = payload.get("prompt")
    if cid is None or not isinstance(prompt, str):
        return None
    raw_steps = payload.get("max_steps")
    raw_images = payload.get("image_count")
    return QueuedFollowup(
        continuation_id=cid,
        prompt=prompt,
        revision_id=revision_id,
        created_at=0,
        max_steps=raw_steps if type(raw_steps) is int else None,
        image_count=raw_images if type(raw_images) is int and raw_images >= 0 else 0,
        has_output_schema=payload.get("has_output_schema") is True or payload.get("output_schema") is not None,
    )


def _decode_confirmation_request(payload: Mapping[str, object]) -> ConfirmationRequest | None:
    if str(payload.get("ui_type", "")) != "confirmation":
        return None
    return ConfirmationRequest.from_payload(payload)


def _decode_ask_request(payload: Mapping[str, object]) -> AskRequest | None:
    raw = payload.get("request")
    return AskRequest.from_payload(raw) if isinstance(raw, Mapping) else None


def _has_approval_request(payload: Mapping[str, object]) -> bool:
    return _nonempty_str(payload.get("request_id")) is not None and isinstance(payload.get("call"), Mapping)


def _decode_request_id(payload: Mapping[str, object]) -> str | None:
    return _nonempty_str(payload.get("request_id"))


def _decode_event_type(raw: str) -> EventType | None:
    """One typed decode at the stream boundary; ``plugin.*``/future types are non-core."""
    try:
        return EventType(raw)
    except ValueError:
        return None


def handle_stream_event(app: CoreTuiApp, event: StreamEvent, rows: list[str]) -> None:
    if event.session_id != app.state.session_id:
        return  # Reject wrong-session events immediately without advancing this session's cursor
    committed = app.state.session_cursors.get(app.state.session_id, 0)
    if event.sequence <= committed:
        return  # Settled ledger: never replay already committed events
    event_type = _decode_event_type(event.type)
    if event_type is None:
        if event.type.startswith("plugin."):
            app.state.session_cursors[app.state.session_id] = event.sequence
        return  # Non-core bookkeeping: cursor advances for plugin.* without transcript rows
    app.state.session_cursors[app.state.session_id] = event.sequence
    payload = event.payload
    entry = event.transcript
    _transcript_entry(app, event, event_type, entry, rows)
    match event_type:
        case EventType.USER_MESSAGE | EventType.RUN_RESUMED:
            if event_type == EventType.USER_MESSAGE:
                msg = _UserMessagePayload.from_payload(payload)
                if msg.continuation_id is not None:
                    app.state.working.queued_followups = tuple(
                        item for item in app.state.working.queued_followups if item.continuation_id != msg.continuation_id
                    )
                if msg.prompt is not None:
                    app._record_user_prompt_history(msg.prompt)
            _run_started(app)
        case EventType.FOLLOWUP_QUEUED:
            if queued := _followup_from_payload(payload, revision_id=event.revision_id):
                _followup_queued(app, queued)
        case EventType.FOLLOWUP_WITHDRAWN:
            _remove_queued_followup(app, _nonempty_str(payload.get("continuation_id")))
        case EventType.FOLLOWUP_CANCELLED:
            _followup_cancelled(app, payload, rows)
        case EventType.MODEL_TURN:
            usage = ModelUsage.from_event(payload, entry.content if entry else None)
            app._record_model_turn(
                usage.input_tokens,
                usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cost_usd=usage.cost_usd,
                elapsed_ms=usage.elapsed_ms,
                ttft_ms=usage.ttft_ms,
            )
        case EventType.MODEL_QUERY:
            usage = ModelUsage.from_event(payload)
            app._record_model_query(usage.input_tokens, usage.output_tokens, cost_usd=usage.cost_usd)
        case EventType.TOOL_INTENT:
            if intent := _ToolIntent.from_payload(payload):
                _tool_intent(app, event, intent)
        case EventType.TOOL_PROGRESS:
            if progress := _ToolProgressPayload.from_payload(payload):
                _tool_progress(app, event, progress)
        case EventType.TOOL_COMPLETED | EventType.TOOL_INTERRUPTED:
            has_tool = entry is not None and isinstance(entry.content, TranscriptTool)
            _tool_terminal(app, event, _ToolTerminalPayload.from_payload(payload, has_transcript_tool=has_tool))
        case EventType.COMPOSITION_REQUESTED:
            comp = _CompositionRequestedPayload.from_payload(payload)
            rows.append(safe(f"foreground composition started for {comp.tool_name}"))
        case EventType.COMPOSITION_SETTLED:
            settled = _CompositionSettledPayload.from_payload(payload)
            rows.append(safe(f"foreground composition {settled.status}: {settled.tool_name}"))
        case EventType.PROVIDER_PROGRESS:
            if chunk := _ProviderProgressPayload.from_payload(payload):
                _provider_progress(app, chunk)
        case EventType.PROVIDER_RETRY:
            _provider_retry(app, payload)
        case EventType.COMMAND_COMPLETED:
            _command_completed(app, _CommandCompletedPayload.from_payload(payload), rows)
        case EventType.ACTIVATION_COMMITTED:
            _activation_committed(app, _ActivationCommittedPayload.from_payload(payload), rows)
        case (
            EventType.CONFIRMATION_REQUESTED
            | EventType.CONFIRMATION_DECIDED
            | EventType.APPROVAL_REQUESTED
            | EventType.APPROVAL_DECIDED
            | EventType.ASK_REQUESTED
            | EventType.ASK_ANSWERED
        ):
            _gate_change(app, event, event_type)
        case EventType.RUN_INTERRUPTED | EventType.RUN_FAILED:
            _run_notice(app, event, event_type, _RunNoticePayload.from_event(event_type, payload), rows)
        case EventType.RUN_COMPLETED:
            _run_completed(app, event, event_type)
        case EventType.SESSION_REWOUND:
            _session_rewound(app, payload, rows)
        case EventType.OBSERVER_ERROR:
            _observer_error(app, _ObserverErrorPayload.from_payload(payload), rows)
        case EventType.PLUGIN_NOTICE:
            if notice := _PluginNoticePayload.from_payload(payload):
                _plugin_notice(app, notice, rows)
        case EventType.HOOK_INVOKED:
            _hook_invoked(app, _HookInvokedPayload.from_payload(payload), rows)


def _run_started(app: CoreTuiApp) -> None:
    app._mark_run_active()
    app.status_line = ""


def _followup_queued(app: CoreTuiApp, item: QueuedFollowup) -> None:
    if any(existing.continuation_id == item.continuation_id for existing in app.state.working.queued_followups):
        return
    app.state.working.queued_followups = (*app.state.working.queued_followups, item)


def _remove_queued_followup(app: CoreTuiApp, continuation_id: str | None) -> None:
    if continuation_id is not None:
        app.state.working.queued_followups = tuple(item for item in app.state.working.queued_followups if item.continuation_id != continuation_id)
    if not app.state.working.queued_followups:
        app.clear_followup_queued_status()


def _followup_cancelled(app: CoreTuiApp, payload: Mapping[str, object], rows: list[str]) -> None:
    queued = _followup_from_payload(payload, revision_id="")
    if queued is None:
        return
    _remove_queued_followup(app, queued.continuation_id)
    raw_images = payload.get("images")
    try:
        images = (
            tuple(ArtifactReference.from_payload(ref) for ref in raw_images if isinstance(ref, Mapping))
            if isinstance(raw_images, (list, tuple))
            else ()
        )
    except ValueError:
        images = ()
    record = events.CancelledFollowup(
        queued.continuation_id, queued.prompt, queued.image_count, images, queued.max_steps, has_output_schema=queued.has_output_schema
    )
    previous = app.state.cancelled_followups.get(app.state.session_id, ())
    if not any(item.continuation_id == record.continuation_id for item in previous):
        app.state.cancelled_followups[app.state.session_id] = (*previous, record)[-HISTORY_DEPTH:]
    if record.prompt and record.prompt not in app.composer.history:
        app._record_user_prompt_history(record.prompt)
    preview = " ".join(record.prompt.split())
    preview = safe(preview[:120] + ("…" if len(preview) > 120 else ""))
    hint = action_hint(app.effective_shortcut_for, "followup.withdraw", "recall cancelled")
    if record.max_steps is not None or len(images) != record.image_count or record.has_output_schema:
        hint = ""
    image_hint = ""
    if record.image_count:
        image_hint = f" ({record.image_count} image{'s' if record.image_count != 1 else ''})"
        if not hint:
            image_hint += " · reattach images to resend"
    if record.max_steps is not None:
        image_hint += f" · original step cap {record.max_steps}; resend with explicit cap"
    if record.has_output_schema:
        image_hint += " · original output schema; resend with SDK"
    if not hint:
        hint = " · text in Up history"
    rows.extend(prefixed_rows("Cancelled queued follow-up (not sent):", f"{preview}{image_hint}{hint}", app.styles, slot="warning"))


def _active_tool_matches(app: CoreTuiApp, event: StreamEvent, active: ActiveToolProgress) -> bool:
    return (
        event.session_id == active.session_id
        and event.run_id == active.run_id
        and event.revision_id == active.revision_id
        and app._generation == active.generation
    )


def _pop_matching_tool(app: CoreTuiApp, event: StreamEvent, invocation_id: str | None) -> ActiveToolProgress | None:
    if invocation_id is None or invocation_id not in app.state.working.active_tools:
        return None
    if _active_tool_matches(app, event, app.state.working.active_tools[invocation_id]):
        return app.state.working.active_tools.pop(invocation_id, None)
    return None


def _transcript_entry(
    app: CoreTuiApp,
    event: StreamEvent,
    event_type: EventType,
    entry: TranscriptEntry | None,
    rows: list[str],
) -> None:
    if entry is None or entry.sequence != event.sequence or event_type in _TERMINAL_RUN_EVENTS:
        return
    meta = _TranscriptPayloadMeta.from_payload(event.payload)
    if isinstance(entry.content, ProviderTurnResult):
        app._settle_stream(meta.dispatch_id)
    content = entry.content
    if isinstance(content, TranscriptTool):
        active = _pop_matching_tool(app, event, meta.invocation_id)
        if active is not None and content.icon is None and active.icon is not None:
            content = TranscriptTool(
                content.call,
                content.result,
                interrupted=content.interrupted,
                batch_sequence=content.batch_sequence,
                deferred=content.deferred,
                icon=active.icon,
            )
        app._record_tool_artifact(content)
        tool_rows = content_rows(content, app.terminal.content_width, app.styles, include_tool_header=True, sequence=entry.sequence)
        kind: Literal["compact_tool", "tool_card"] = "compact_tool" if len(tool_rows) == 1 else "tool_card"
        prev = app.state.working.last_committed_kind
        # Consecutive compact reads/globs stay tightly grouped; cards keep 1 breathing row apart.
        if tool_rows and ((kind == "tool_card" and prev in ("compact_tool", "tool_card")) or (kind == "compact_tool" and prev == "tool_card")):
            rows.append("")
        rows.extend(tool_rows)
        if tool_rows:
            app.state.working.last_committed_kind = kind
        return
    emitted = content_rows(
        content,
        app.terminal.content_width,
        app.styles,
        include_tool_header=True,
        thinking_collapsed=not app.state.thinking_expanded,
    )
    if emitted:
        app.state.working.last_committed_kind = "other"
    rows.extend(emitted)


def _tool_intent(app: CoreTuiApp, event: StreamEvent, intent: _ToolIntent) -> None:
    app.state.working.active_tools[intent.invocation_id] = ActiveToolProgress(
        invocation_id=intent.invocation_id,
        tool_name=safe(intent.call.tool_name or "tool"),
        icon=intent.icon,
        start_time=time.monotonic(),
        session_id=event.session_id,
        run_id=event.run_id,
        revision_id=event.revision_id,
        generation=app._generation,
    )
    app._mark_run_active()


def _tool_progress(app: CoreTuiApp, event: StreamEvent, progress: _ToolProgressPayload) -> None:
    active = app.state.working.active_tools.get(progress.invocation_id)
    if active is None and progress.label is not None:
        active = ActiveToolProgress(
            invocation_id=progress.invocation_id,
            tool_name=safe(progress.label),
            icon=None,
            start_time=time.monotonic(),
            session_id=event.session_id,
            run_id=event.run_id,
            revision_id=event.revision_id,
            generation=app._generation,
        )
        app.state.working.active_tools[progress.invocation_id] = active
    if active is not None and _active_tool_matches(app, event, active):
        if progress.phase is not None:
            active.phase = progress.phase
        if progress.current is not None:
            active.current = progress.current
        if progress.total is not None:
            active.total = progress.total
        if progress.tone is not None:
            active.tone = progress.tone
        if progress.text is not None:
            cols = max(1, app.terminal.width)
            rows_budget = max(1, app.terminal.height)
            active.append_chunk(progress.stream_name, progress.text, cols=cols, rows=rows_budget)


def _tool_terminal(app: CoreTuiApp, event: StreamEvent, terminal: _ToolTerminalPayload) -> None:
    _pop_matching_tool(app, event, terminal.invocation_id)
    if terminal.fallback_result is not None:
        app._record_tool_artifact(terminal.fallback_result)


def _provider_progress(app: CoreTuiApp, progress: _ProviderProgressPayload) -> None:
    target = app.state.working.stream_reasoning if progress.channel == "reasoning" else app.state.working.stream_buffers
    target.setdefault(progress.dispatch_id, []).append(progress.text_delta)
    app.state.working.stream_dispatch = progress.dispatch_id
    app._mark_run_active()


def _provider_retry(app: CoreTuiApp, payload: Mapping[str, object]) -> None:
    from voidcode.projections.provider_retry import provider_retry_text

    if text := provider_retry_text(payload):
        app.status_line = text
        app._mark_run_active()


def _command_completed(app: CoreTuiApp, completed: _CommandCompletedPayload, rows: list[str]) -> None:
    if completed.invocation_id is not None:
        app.state.working.active_tools.pop(completed.invocation_id, None)
    result = completed.result
    if result is None:
        return
    if result.status == "error":
        error_text = result.error or "Command failed"
        if not app._overlay_actions.claim_command_error(completed.name, error_text):
            return
    elif result.status == "ok" and result.presentation is not None:
        if result.presentation.view_type in ("markdown", "ui") and app._overlay_actions.consume_overlay_command(completed.name):
            return
    rows.extend(command_result_rows(completed.name, result, app.styles, app.terminal.content_width))


def _activation_committed(app: CoreTuiApp, committed: _ActivationCommittedPayload, rows: list[str]) -> None:
    # The displayed generation changed: the command catalog is
    # refetched and anything captured under the previous revision is
    # dropped — never relabelled, never retried. Optional views are
    # explicit-only, so activation never fetches or renders them.
    to_revision_id = committed.to_revision_id
    overlay = app.active_overlay
    if isinstance(overlay, InteractiveArtifactViewer):
        overlay.mark_revision_changed(to_revision_id)
        dropped = False
    else:
        dropped = overlay is not None and overlay.revision_id != to_revision_id
    if dropped:
        app._close_live_input()
        app.state.overlays.clear_active()
    app._apply_gate_change(ActivationCommitted(to_revision_id))
    if app.state.workspace_config_in_flight == "activation" or app.state.suppressed_reload_revision != to_revision_id:
        app._reload_tui_config()
    catalog.invalidate(app, to_revision_id)
    if not app.catalog_revision:
        catalog.load(app, rows=rows)
    app._streams.refresh_health_async()
    app._present_queued_confirmation()
    suppress_notice = False
    if app.state.workspace_config_in_flight == "activation":
        app.state.suppressed_reload_revision = to_revision_id
        suppress_notice = True
    elif app.state.suppressed_reload_revision == to_revision_id:
        app.state.suppressed_reload_revision = None
        suppress_notice = True
    if not suppress_notice:
        short_rev = to_revision_id[:8] if len(to_revision_id) > 8 else to_revision_id
        rows.append(app.styles.fg("success", f"[Reloaded: revision {safe(short_rev)} admitted]"))
    if dropped:
        rows.append(app.styles.fg("warning", "Warning: pending action discarded after configuration changed"))


def _gate_change(app: CoreTuiApp, event: StreamEvent, event_type: EventType) -> None:
    for change in _gate_changes(event, event_type)[0]:
        app._apply_gate_change(change)


def _run_notice(app: CoreTuiApp, event: StreamEvent, event_type: EventType, notice: _RunNoticePayload, rows: list[str]) -> None:
    if notice.status == "interrupted" and notice.stop_cause in ("user_stop", "owner_cancel"):
        app.state.working.queued_followups = ()
    app._render_run_notice(notice.status, notice.detail, rows, stop_cause=notice.stop_cause)
    app._clear_run_tools(event.session_id, event.run_id)
    for change in _gate_changes(event, event_type)[0]:
        app._apply_gate_change(change)
    app._clear_stream()
    app._present_queued_confirmation()


def _run_completed(app: CoreTuiApp, event: StreamEvent, event_type: EventType) -> None:
    app._clear_run_tools(event.session_id, event.run_id)
    for change in _gate_changes(event, event_type)[0]:
        app._apply_gate_change(change)
    app._clear_stream()


def _observer_error(app: CoreTuiApp, error: _ObserverErrorPayload, rows: list[str]) -> None:
    rows.extend(prefixed_rows("Warning: plugin observer:", error.error, app.styles, slot="warning"))


def _plugin_notice(app: CoreTuiApp, notice: _PluginNoticePayload, rows: list[str]) -> None:
    if notice.ephemeral:
        gate_open = app.pending_approval is not None or app.active_overlay is not None
        if not gate_open:
            app.status_line = f"[{safe(notice.owner)}] {safe(notice.message)}"
        return
    body = f"{notice.message} ({notice.detail_uri})" if notice.detail_uri else notice.message
    rows.extend(prefixed_rows(f"[{safe(notice.owner)}]", body, app.styles, slot=tone_slot(notice.level)))


def _hook_invoked(app: CoreTuiApp, hook: _HookInvokedPayload, rows: list[str]) -> None:
    if hook.outcome == "failed" and hook.failure:
        rows.extend(prefixed_rows(f"[hook:{safe(hook.owner)}]", f"{hook.kind} failed: {hook.failure}", app.styles, slot="error"))
    elif hook.outcome == "noted" and hook.note:
        rows.extend(prefixed_rows(f"[hook:{safe(hook.owner)}]", hook.note, app.styles, slot="dim"))


def _session_rewound(app: CoreTuiApp, payload: Mapping[str, object], rows: list[str]) -> None:
    source_sid = _nonempty_str(payload.get("source_session_id"))
    through_seq = payload.get("through_sequence")
    kept = through_seq if type(through_seq) is int and through_seq >= 0 else 0
    origin = source_sid[:8] if source_sid is not None else "session"
    summary_suffix = " · carried abandoned-branch summary" if _nonempty_str(payload.get("branch_summary")) else ""
    rows.append(app.styles.fg("dim", f"↺ Forked from {safe(origin)} (kept {kept} events{summary_suffix})"))


def _gate_changes(event: StreamEvent, event_type: EventType) -> tuple[list[GateChange], bool]:
    """Decode one stream event's gate changes plus whether the run terminated.

    Returns ``(changes, run_terminated)``; the caller folds changes through
    the reducer and applies the same gate UI rules as before.
    """
    payload = event.payload
    match event_type:
        case EventType.CONFIRMATION_REQUESTED:
            request = _decode_confirmation_request(payload)
            if request is None:
                return [], False
            return [ConfirmationRequested(ConfirmationGate.from_request(request, revision_id=event.revision_id))], False
        case EventType.CONFIRMATION_DECIDED | EventType.APPROVAL_DECIDED | EventType.ASK_ANSWERED:
            request_id = _decode_request_id(payload)
            return ([GateDecided(request_id)] if request_id else []), False
        case EventType.APPROVAL_REQUESTED:
            if not _has_approval_request(payload):
                return [], False
            gate = approval_gate_from_payload(payload, run_id=event.run_id, revision_id=event.revision_id)
            return [ApprovalRequested(gate)], False
        case EventType.ASK_REQUESTED:
            ask_req = _decode_ask_request(payload)
            if ask_req is None:
                return [], False
            return [AskRequested(AskGate.from_request(ask_req, revision_id=event.revision_id))], False
        case EventType.ACTIVATION_COMMITTED:
            committed = _ActivationCommittedPayload.from_payload(payload)
            return [ActivationCommitted(committed.to_revision_id)], False
        case EventType.RUN_INTERRUPTED | EventType.RUN_FAILED:
            return [RunTerminated(event.run_id)], True
        case EventType.RUN_COMPLETED:
            return [RunTerminated(event.run_id)], False
    return [], False


def _tool_icon(raw: object) -> Icon | None:
    """Strict birth icon: None stays generic, malformed fails visibly."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"tool icon must be an object or null, got {type(raw).__name__}")
    glyph = raw.get("glyph")
    if not isinstance(glyph, str):
        raise ValueError("tool icon requires a glyph string")
    return Icon(glyph=glyph)
