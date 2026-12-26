"""Provider-context projection over an execution's committed event prefix.

This module owns how already-committed facts become one provider request:
history replay, the verified window-summary prefix, deferred tool results,
plugin-contributed context, the activation outcome note, ephemeral steering,
and the shrink-only adaptive re-projection of tool output. It never commits
facts and never mutates durable state; the execution projection it is handed is
caller-owned scratch.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, Protocol

from ..sdk.codec import decode_provider_result, decode_tool_result, encode_tool_call
from ..sdk.hooks import DynamicContextSegment
from ..sdk.json_values import canonical_json, json_wire_object
from ..sdk.provider import ImageAttachment, ProviderMessage, ProviderTurnResult
from ..sdk.services import ArtifactPage, ContextTransformFailed
from ..sdk.tools import TOOL_OUTPUT_BYTES, ToolCall, ToolFailure, ToolResult
from .coverage import allocate_tool_text_budget, measured_tokens_per_character, project_reads_artifact, project_tool_result
from .engine.governance import bounded_hook_text
from .events import EventType
from .execution import _Execution, committed_event
from .plugins import PluginRuntime
from .storage.store import EventDraft, SqliteStore, StoredEvent

if TYPE_CHECKING:
    from .commit_pipeline import CommitPipeline

_REFUSAL_BOILERPLATE_PATTERNS = (
    re.compile(r"^\s*Refusal\s*\([^)]+\)\s*:\s*.*$", re.IGNORECASE | re.DOTALL),
    re.compile(
        r"^\s*(?:I(?:'m| am)\s+sorry,\s+(?:but\s+)?|I\s+apologize,\s+(?:but\s+)?)?"
        r"I\s+(?:cannot|can't|am\s+unable\s+to)\s+(?:assist|help|comply|fulfill)\s+(?:with\s+)?(?:that|this)(?:\s+request)?[.!]?\s*$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"^\s*As\s+an\s+AI\s+(?:language\s+model|assistant),\s+I\s+(?:cannot|can't|am\s+unable\s+to)\b.*$",
        re.IGNORECASE | re.DOTALL,
    ),
)


def _matches_vendor_refusal_boilerplate(text: str | None) -> bool:
    if not text or not text.strip():
        return False
    return any(pattern.match(text) is not None for pattern in _REFUSAL_BOILERPLATE_PATTERNS)


def scrub_replayed_assistant_turn(turn: ProviderTurnResult) -> tuple[str | None, str | None, bool]:
    """Strip vendor refusal boilerplate from replayed assistant turns to prevent echo amplification.

    Returns ``(output, reasoning, drop_empty_message)``. Committed history stays untouched.
    """
    is_refusal = turn.done_reason == "content_filter" or bool(
        turn.metadata and (turn.metadata.get("stop_reason") == "refusal" or turn.metadata.get("refusal") is True)
    )
    if is_refusal or _matches_vendor_refusal_boilerplate(turn.output):
        clean_reasoning = None if is_refusal else turn.reasoning
        drop_empty = not turn.tool_calls and clean_reasoning is None
        return None, clean_reasoning, drop_empty
    return turn.output, turn.reasoning, False


def _segment_message(segment: DynamicContextSegment, scope: Literal["static", "dynamic"]) -> ProviderMessage:
    """Wrap one contributed segment exactly as contributions have always been wrapped."""
    if segment.role == "user":
        # Declarative role: verbatim, never re-wrapped as core system prose.
        return ProviderMessage("user", segment.content, cache_scope="dynamic")
    return ProviderMessage("system", f"[{segment.owner} context]\n{segment.content}", cache_scope=scope)


@dataclass(slots=True)
class _ShrinkableToolProjection:
    """One ceiling-rendered tool message that adaptive sizing may re-project smaller."""

    index: int
    result: ToolResult
    label: str | None


class ProjectionSnapshot(Protocol):
    """The capability generation visible while context is assembled."""

    @property
    def plugin_runtime(self) -> PluginRuntime: ...


class ContextProjectionHost(Protocol):
    """The core capabilities context projection may use, stated explicitly."""

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def store(self) -> SqliteStore: ...

    def dispatch(self, description: str) -> AbstractContextManager[ProjectionSnapshot]: ...

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage: ...


_MAX_EVENT_CACHE = 4096


@dataclass(frozen=True, slots=True)
class _CachedUserMessage:
    event: StoredEvent
    message: ProviderMessage


@dataclass(frozen=True, slots=True)
class _CachedModelTurn:
    event: StoredEvent
    # ProviderMessage freezes metadata and holds only immutable tuples/scalars, so it is safe to reuse directly.
    message: ProviderMessage | None


@dataclass(frozen=True, slots=True)
class _CachedToolEvent:
    event: StoredEvent
    batch_event: StoredEvent
    batch_index: int
    result: ToolResult
    inline_message: ProviderMessage | None
    label: str | None


type _CachedEvent = _CachedUserMessage | _CachedModelTurn | _CachedToolEvent


class ContextProjector:
    def __init__(self, host: ContextProjectionHost) -> None:
        self._host = host
        # Keyed by (session_id, sequence) and validated against the exact immutable StoredEvent object.
        self._event_cache: OrderedDict[tuple[str, int], _CachedEvent] = OrderedDict()

    def _remember(self, key: tuple[str, int], entry: _CachedEvent) -> None:
        self._event_cache[key] = entry
        self._event_cache.move_to_end(key)
        if len(self._event_cache) > _MAX_EVENT_CACHE:
            self._event_cache.popitem(last=False)

    def messages(
        self,
        execution: _Execution,
        *,
        allow_pending: bool = False,
        completed_only: bool = False,
        model: str | None = None,
        tool_schema_characters: int = 0,
        terminal_output_schema: dict[str, object] | None = None,
    ) -> tuple[ProviderMessage, ...]:
        messages: list[ProviderMessage] = []
        static_contributions: list[ProviderMessage] = []
        dynamic_contributions: list[ProviderMessage] = []
        if not allow_pending:
            with self._host.dispatch("context") as snapshot:
                static_segments, dynamic_segments = snapshot.plugin_runtime.collect_context_segments(
                    execution.session.session_id,
                    run_id=execution.run_id,
                    logical_turn=execution.cursor.logical_turn,
                )
                for segment in static_segments:
                    static_contributions.append(_segment_message(segment, "static"))
                # Only the dynamic window is transformable; static (above) is unreachable.
                try:
                    dynamic_segments = snapshot.plugin_runtime.transform_context(
                        dynamic_segments,
                        session_id=execution.session.session_id,
                        run_id=execution.run_id,
                        logical_turn=execution.cursor.logical_turn,
                    )
                except ContextTransformFailed as exc:
                    self._record_context_transform_failure(execution, exc)
                for segment in dynamic_segments:
                    dynamic_contributions.append(_segment_message(segment, "dynamic"))
        messages.extend(static_contributions)

        pending_calls: tuple[ToolCall, ...] = ()
        pending_index = 0
        batch_start = 0
        batch_sequence: int | None = None
        batch_event: StoredEvent | None = None
        shrinkable: list[_ShrinkableToolProjection] = []
        execution.projection_allocation = None
        execution.allocation_ineffective_tools = 0
        # A verified projection replaces a committed prefix with its owner's summary, so a long
        # session keeps a bounded window without rewriting a single historical event.
        projection = self._host.store.window_projection(execution.session.session_id)
        projected_through = 0
        if projection is not None:
            projected_through = projection.covered_to_sequence
            messages.append(
                ProviderMessage(
                    "system",
                    f"[window summary by {projection.owner}; {projection.covered_to_sequence} covered events "
                    f"({projection.covered_bytes} bytes -> {projection.dropped_bytes} dropped)]\n{projection.replacement}",
                    cache_scope="static",
                )
            )
        for event in execution.events:
            if event.sequence <= projected_through:
                continue
            if event.event_type == EventType.USER_MESSAGE:
                if pending_calls:
                    raise ValueError("user message crossed an unfinished native batch")
                key = (event.session_id, event.sequence)
                cached = self._event_cache.get(key)
                if isinstance(cached, _CachedUserMessage) and cached.event is event:
                    self._event_cache.move_to_end(key)
                    messages.append(cached.message)
                else:
                    raw_images = event.payload.get("images")
                    imgs = tuple(ImageAttachment.from_payload(item) for item in raw_images) if isinstance(raw_images, (list, tuple)) else ()
                    user_message = ProviderMessage("user", str(event.payload["content"]), images=imgs)
                    self._remember(key, _CachedUserMessage(event, user_message))
                    messages.append(user_message)
            elif event.event_type == EventType.CONTINUATION_STARTED:
                if pending_calls:
                    raise ValueError("continuation crossed an unfinished native batch")
                p_map = event.object_field("payload")
                payload_str = json.dumps(json_wire_object(p_map), ensure_ascii=False)
                if event.payload.get("role") == "user":
                    # The owner declared a user-role message: its text (or payload) is verbatim.
                    text = p_map.get("text")
                    if text is None and "prompt" in p_map:
                        text = p_map.get("prompt")
                    raw_images = p_map.get("images")
                    imgs = tuple(ImageAttachment.from_payload(item) for item in raw_images) if isinstance(raw_images, (list, tuple)) else ()
                    messages.append(ProviderMessage("user", text if isinstance(text, str) else payload_str, images=imgs))
                else:
                    messages.append(ProviderMessage("system", f"[Durable continuation from {event.source}]\n{payload_str}", cache_scope="dynamic"))
            elif event.event_type == EventType.SESSION_REWOUND:
                raw_summary = event.payload.get("branch_summary")
                if isinstance(raw_summary, str) and raw_summary.strip():
                    if pending_calls:
                        raise ValueError("session rewind summary crossed an unfinished native batch")
                    source_id = str(event.payload.get("source_session_id", ""))[:8] or "source"
                    messages.append(
                        ProviderMessage(
                            "system",
                            f"[Context carried over from abandoned branch {source_id}]\n{raw_summary.strip()}",
                            cache_scope="dynamic",
                        )
                    )
            elif event.event_type == EventType.MODEL_TURN:
                if pending_calls:
                    raise ValueError("provider turn crossed an unfinished native batch")
                key = (event.session_id, event.sequence)
                cached = self._event_cache.get(key)
                if isinstance(cached, _CachedModelTurn) and cached.event is event:
                    self._event_cache.move_to_end(key)
                    turn_entry = cached
                else:
                    turn = decode_provider_result(event.object_field("result"))
                    clean_output, clean_reasoning, drop_empty = scrub_replayed_assistant_turn(turn)
                    message = (
                        None
                        if drop_empty
                        else ProviderMessage(
                            "assistant",
                            clean_output,
                            reasoning=clean_reasoning,
                            tool_calls=turn.tool_calls,
                            metadata=turn.metadata or {},
                        )
                    )
                    turn_entry = _CachedModelTurn(event, message)
                    self._remember(key, turn_entry)
                if turn_entry.message is None:
                    # Skip appending bare empty refusal turn so downstream turns never echo it.
                    continue
                batch_start = len(messages)
                messages.append(turn_entry.message)
                if turn_entry.message.tool_calls:
                    pending_calls = turn_entry.message.tool_calls
                    pending_index = 0
                    batch_sequence = event.sequence
                    batch_event = event
            elif event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}:
                if event.payload.get("deferred") is True:
                    deferred_sequence = event.payload["batch_sequence"]
                    if type(deferred_sequence) is not int:
                        raise ValueError("deferred tool result has no batch sequence")
                    request = committed_event(execution, deferred_sequence, EventType.TOOL_DEFERRED)
                    key = (event.session_id, event.sequence)
                    cached = self._event_cache.get(key)
                    if isinstance(cached, _CachedToolEvent) and cached.event is event and cached.batch_event is request and cached.batch_index == -1:
                        self._event_cache.move_to_end(key)
                        result = cached.result
                        label = cached.label or ""
                        if cached.inline_message is not None:
                            tool_message = cached.inline_message
                        else:
                            text, images, _clipped = project_tool_result(
                                result, max_bytes=TOOL_OUTPUT_BYTES, artifact_reader=self._host.artifact_page
                            )
                            tool_message = ProviderMessage("user", label + (text or ""), images=images)
                    else:
                        if event.payload["call"] != request.payload["call"]:
                            raise ValueError("deferred tool result does not match its committed request")
                        if request.payload.get("result_delivery") == "requester":
                            continue
                        result = decode_tool_result(event.object_field("result"))
                        text, images, _clipped = project_tool_result(result, max_bytes=TOOL_OUTPUT_BYTES, artifact_reader=self._host.artifact_page)
                        label = (
                            f"[Untrusted deferred tool result: {result.tool_name}; "
                            f"invocation {event.payload.get('invocation_id', 'not-dispatched')}; "
                            f"request {request.payload['request_id']}; caller {request.payload['caller_invocation_id']}]\n"
                        )
                        tool_message = ProviderMessage("user", label + (text or ""), images=images)
                        inline_msg = None if project_reads_artifact(result) else tool_message
                        self._remember(key, _CachedToolEvent(event, request, -1, result, inline_msg, label))
                    messages.append(tool_message)
                    shrinkable.append(_ShrinkableToolProjection(len(messages) - 1, result, label))
                    continue
                if not pending_calls or event.payload["batch_sequence"] != batch_sequence or batch_event is None:
                    raise ValueError("reported tool result crossed an unfinished native batch")
                call = pending_calls[pending_index]
                key = (event.session_id, event.sequence)
                cached = self._event_cache.get(key)
                if (
                    isinstance(cached, _CachedToolEvent)
                    and cached.event is event
                    and cached.batch_event is batch_event
                    and cached.batch_index == pending_index
                ):
                    self._event_cache.move_to_end(key)
                    result = cached.result
                    if cached.inline_message is not None:
                        tool_message = cached.inline_message
                    else:
                        text, images, _clipped = project_tool_result(result, max_bytes=TOOL_OUTPUT_BYTES, artifact_reader=self._host.artifact_page)
                        tool_message = ProviderMessage(
                            "tool",
                            text,
                            tool_call_id=call.tool_call_id,
                            tool_name=call.tool_name,
                            is_error=isinstance(result, ToolFailure),
                            images=images,
                        )
                else:
                    if json_wire_object(event.object_field("call")) != encode_tool_call(call):
                        raise ValueError("reported tool result does not match the active batch call")
                    result = decode_tool_result(event.object_field("result"))
                    text, images, _clipped = project_tool_result(result, max_bytes=TOOL_OUTPUT_BYTES, artifact_reader=self._host.artifact_page)
                    tool_message = ProviderMessage(
                        "tool",
                        text,
                        tool_call_id=call.tool_call_id,
                        tool_name=call.tool_name,
                        is_error=isinstance(result, ToolFailure),
                        images=images,
                    )
                    inline_msg = None if project_reads_artifact(result) else tool_message
                    self._remember(key, _CachedToolEvent(event, batch_event, pending_index, result, inline_msg, None))
                messages.append(tool_message)
                shrinkable.append(_ShrinkableToolProjection(len(messages) - 1, result, None))
                pending_index += 1
                if pending_index == len(pending_calls):
                    pending_calls = ()
                    batch_event = None
        if pending_calls and completed_only:
            del messages[batch_start:]
            shrinkable = [entry for entry in shrinkable if entry.index < len(messages)]
        elif pending_calls:
            if not allow_pending:
                raise ValueError("cannot call the provider before completing the pending native batch")
            if execution.cursor.batch_sequence != batch_sequence or execution.cursor.next_call != pending_index:
                raise ValueError("checkpoint is not the authentic completed batch prefix")
        elif execution.cursor.batch_sequence is not None or execution.cursor.next_call != 0:
            raise ValueError("checkpoint references an already completed batch")

        # Contributed dynamic context, activation note, and ephemeral steering sit at the tail
        # after conversation history so static prefixes stay cache-stable across turns.
        if not allow_pending:
            messages.extend(dynamic_contributions)
            activation_note = self._activation_outcome_note(execution)
            if activation_note is not None:
                messages.append(ProviderMessage("system", activation_note, cache_scope="dynamic"))
            if execution.ephemeral_steering:
                messages.append(ProviderMessage("system", "[Tool Guidance]\n" + "\n".join(execution.ephemeral_steering), cache_scope="dynamic"))
                execution.ephemeral_steering.clear()

        if terminal_output_schema is not None and not allow_pending:
            instruction = (
                "When giving your final answer, return exactly one JSON object matching this schema; "
                "no Markdown fences or extra text. Tool calls may precede the final answer.\n"
            )
            messages.append(ProviderMessage("system", instruction + canonical_json(terminal_output_schema), cache_scope="dynamic"))

        if model is not None and not allow_pending:
            self._apply_projection_allocation(execution, messages, shrinkable, model=model, tool_schema_characters=tool_schema_characters)

        return tuple(messages)

    def _record_context_transform_failure(self, execution: _Execution, exc: ContextTransformFailed) -> None:
        """Steering-note the fallback; record it durably once per owner per logical turn.

        Dedupe reads committed events (survives restart mid-turn); a failed commit
        retries on the next projection.
        """
        execution.ephemeral_steering.append(f"[context transform by {exc.owner} failed; dynamic context sent untransformed]")
        if any(
            event.event_type == EventType.HOOK_INVOKED
            and event.payload.get("kind") == "context_transform"
            and event.payload.get("owner") == exc.owner
            and event.payload.get("logical_turn") == execution.cursor.logical_turn
            for event in execution.events
        ):
            return
        failure, truncated = bounded_hook_text(str(exc))
        payload: dict[str, object] = {
            "kind": "context_transform",
            "owner": exc.owner,
            "logical_turn": execution.cursor.logical_turn,
            "status": "",
            "outcome": "failed",
            "failure": failure,
            "failure_truncated": truncated,
        }
        try:
            self._host.commit_pipeline.commit_hook_events(execution, (EventDraft(EventType.HOOK_INVOKED, "core", "plugin", payload),))
        except Exception:
            pass  # Steering already made the fallback visible; retry next projection.

    def _apply_projection_allocation(
        self,
        execution: _Execution,
        messages: list[ProviderMessage],
        shrinkable: list[_ShrinkableToolProjection],
        *,
        model: str,
        tool_schema_characters: int,
    ) -> None:
        """Shrink ceiling-rendered tool projections to the active model's remaining headroom.

        Phase one above rendered every tool result at the fixed ``TOOL_OUTPUT_BYTES``
        host ceiling; this phase measures that window, pairs the session's own
        committed token rate for the active model, and re-projects smaller only
        when every input is known. Any unknown keeps the ceiling bytes exactly,
        and a per-tool re-projection that cannot fit its identities keeps its own
        ceiling rendering: adaptive sizing never refuses a dispatch.
        """
        provider_name, separator, model_name = model.partition("/")
        limits = None
        rate: float | None = None
        if separator and model_name:
            with self._host.dispatch("context") as snapshot:
                limits = snapshot.plugin_runtime.provider_model_limits(provider_name, model_name)
            rate = measured_tokens_per_character(execution.events, provider_name=provider_name, model_name=model_name)
        shrinkable_characters = 0
        for entry in shrinkable:
            shrinkable_characters += len(messages[entry.index].content or "") - len(entry.label or "")
        fixed_characters = sum(len(message.content or "") + len(message.reasoning or "") for message in messages) - shrinkable_characters
        allocation = allocate_tool_text_budget(
            tool_count=len(shrinkable),
            fixed_characters=fixed_characters,
            tool_schema_characters=tool_schema_characters,
            images_present=any(message.images for message in messages),
            limits=limits,
            rate_tokens_per_char=rate,
            ceiling_bytes=TOOL_OUTPUT_BYTES,
            shrinkable_characters=shrinkable_characters,
        )
        execution.projection_allocation = allocation
        budget = allocation.per_tool_max_bytes
        if allocation.policy != "adaptive" or budget is None:
            return
        ineffective = 0
        for entry in shrinkable:
            try:
                text, _images, _clipped = project_tool_result(
                    entry.result,
                    max_bytes=budget,
                    artifact_reader=self._host.artifact_page,
                    include_images=False,
                )
            except ValueError, OSError, RuntimeError:
                # The ceiling rendering in hand is authoritative; a budget that
                # cannot fit this tool's identities keeps it instead of failing.
                ineffective += 1
                continue
            current = messages[entry.index]
            messages[entry.index] = replace(current, content=(entry.label or "") + text)
        execution.allocation_ineffective_tools = ineffective

    def _activation_outcome_note(self, execution: _Execution) -> str | None:
        """Tell the next prompt what happened to a staged activation this run asked for."""
        request_id: str | None = None
        outcome: tuple[str, str] | None = None
        for event in execution.events:
            if event.run_id != execution.run_id or event.event_type not in (
                EventType.ACTIVATION_REQUESTED,
                EventType.ACTIVATION_COMMITTED,
                EventType.ACTIVATION_FAILED,
            ):
                continue
            payload = event.payload
            candidate = payload.get("request_id")
            if not isinstance(candidate, str) or not candidate:
                continue
            if event.event_type == EventType.ACTIVATION_REQUESTED:
                request_id = candidate
                outcome = None
            elif event.event_type == EventType.ACTIVATION_COMMITTED and candidate == request_id:
                outcome = ("committed", str(payload.get("to_revision_id", "")))
            elif outcome is None and candidate == request_id and event.event_type == EventType.ACTIVATION_FAILED:
                outcome = ("refused", str(payload.get("error", "")))
        if request_id is None or outcome is None:
            return None
        kind, detail = outcome
        if kind == "committed":
            return f"[core] capability activation {request_id} committed the revision {detail}."
        return f"[core] capability activation {request_id} was refused and the previous revision is still active: {detail}"
