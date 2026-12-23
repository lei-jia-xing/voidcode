"""Streaming event loop for OpenAI's Responses API."""

from __future__ import annotations

import json
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass, field

from voidcode.sdk.provider import ProviderExecutionError, ProviderStreamEvent, ProviderTurnRequest, ProviderTurnResult

from ._wire_common import (
    DEFAULT_STREAM_FIRST_EVENT_TIMEOUT_SECONDS,
    Transport,
    TransportError,
    abort_signal_cancelled,
    cancelled_events,
    iter_stream_with_timeout,
    open_event_stream,
    tool_name_maps,
)
from .openai_responses import decode_responses_payload, parse_responses_response
from .openai_wire import stream_chunk_payload
from .trace import write_provider_trace


@dataclass(slots=True)
class _FunctionCall:
    output_index: int
    item_id: str
    call_id: str
    name: str
    fragments: list[str] = field(default_factory=list)
    ended: bool = False

    @property
    def arguments(self) -> str:
        return "".join(self.fragments)


def _stream_error(message: str, *, provider_name: str, model_name: str, reason: str, retryable: bool = False) -> ProviderExecutionError:
    return ProviderExecutionError(
        kind="provider_error",
        provider_name=provider_name,
        model_name=model_name,
        message=message,
        retryable=retryable,
        details={"source": "stream", "reason": reason},
    )


def _output_index(value: object, *, provider_name: str, model_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _stream_error(
            "provider stream output index was malformed",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_output_index",
        )
    return value


def _call_from_item(
    item: Mapping[str, object],
    output_index: int,
    *,
    provider_name: str,
    model_name: str,
) -> _FunctionCall:
    item_id, call_id, name = item.get("id"), item.get("call_id"), item.get("name")
    if not isinstance(item_id, str) or not item_id or not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        raise _stream_error(
            "provider stream function call was malformed",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_tool_call",
        )
    arguments = item.get("arguments", "")
    if not isinstance(arguments, str):
        raise _stream_error(
            "provider stream function call arguments were malformed",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_tool_call_arguments",
        )
    call = _FunctionCall(output_index=output_index, item_id=item_id, call_id=call_id, name=name)
    if arguments:
        call.fragments.append(arguments)
    return call


def _start_event(call: _FunctionCall, reverse: Mapping[str, str]) -> ProviderStreamEvent:
    return ProviderStreamEvent(
        kind="tool_call_start",
        channel="tool",
        tool_call_id=call.call_id,
        tool_name=reverse.get(call.name, call.name),
        tool_call_ordinal=call.output_index,
    )


def _delta_event(call: _FunctionCall, fragment: str) -> ProviderStreamEvent:
    ordinal = len(call.fragments)
    call.fragments.append(fragment)
    return ProviderStreamEvent(
        kind="tool_call_delta",
        channel="tool",
        tool_call_id=call.call_id,
        arguments_delta=fragment,
        tool_call_ordinal=call.output_index,
        fragment_ordinal=ordinal,
    )


def _finish_call(
    raw_item: Mapping[str, object],
    output_index: int,
    calls: dict[int, _FunctionCall],
    reverse: Mapping[str, str],
    *,
    provider_name: str,
    model_name: str,
) -> tuple[ProviderStreamEvent, ...]:
    if raw_item.get("type") != "function_call":
        return ()
    call = calls.get(output_index)
    arguments = raw_item.get("arguments")
    if call is not None and call.ended:
        if (
            raw_item.get("id") != call.item_id
            or raw_item.get("call_id") != call.call_id
            or raw_item.get("name") != call.name
            or arguments != call.arguments
        ):
            raise _stream_error(
                "provider stream changed a completed function call",
                provider_name=provider_name,
                model_name=model_name,
                reason="conflicting_tool_call",
            )
        return ()
    if call is None:
        call = _call_from_item(raw_item, output_index, provider_name=provider_name, model_name=model_name)
        initial_arguments = call.arguments
        call.fragments.clear()
        calls[output_index] = call
        events = [_start_event(call, reverse)]
        if initial_arguments:
            events.append(_delta_event(call, initial_arguments))
    else:
        events = []
        item_id, call_id, name = raw_item.get("id"), raw_item.get("call_id"), raw_item.get("name")
        if item_id != call.item_id or call_id != call.call_id or name != call.name:
            raise _stream_error(
                "provider stream changed a function call",
                provider_name=provider_name,
                model_name=model_name,
                reason="conflicting_tool_call",
            )

    arguments = raw_item.get("arguments")
    if not isinstance(arguments, str):
        raise _stream_error(
            "provider stream function call arguments were malformed",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_tool_call_arguments",
        )
    accumulated = call.arguments
    if arguments != accumulated:
        if accumulated and not arguments.startswith(accumulated):
            raise _stream_error(
                "provider stream function call arguments did not match its deltas",
                provider_name=provider_name,
                model_name=model_name,
                reason="conflicting_tool_call_arguments",
            )
        suffix = arguments[len(accumulated) :]
        if suffix:
            events.append(_delta_event(call, suffix))
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as exc:
        raise _stream_error(
            "provider stream ended with malformed function call arguments",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_tool_call_arguments",
        ) from exc
    if not isinstance(parsed, dict):
        raise _stream_error(
            "provider stream function call arguments were not an object",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_tool_call_arguments",
        )
    call.ended = True
    events.append(
        ProviderStreamEvent(
            kind="tool_call_end",
            channel="tool",
            tool_call_id=call.call_id,
            tool_name=reverse.get(call.name, call.name),
            tool_call_ordinal=call.output_index,
            parsed_arguments=parsed,
        )
    )
    return tuple(events)


def _drive_responses_stream(
    request: ProviderTurnRequest,
    *,
    default_provider_name: str,
    transport: Transport,
    payload: dict[str, object],
    timeout_seconds: float,
    store: bool = True,
) -> Generator[ProviderStreamEvent, None, ProviderTurnResult | None]:
    provider_name = request.provider_name or default_provider_name
    model_name = request.model_name or "unknown"
    stream = open_event_stream(transport, payload, timeout_seconds=timeout_seconds)
    reverse = tool_name_maps(request)[1]
    calls: dict[int, _FunctionCall] = {}
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    emitted_output = False
    terminal_result: ProviderTurnResult | None = None

    for raw_event in iter_stream_with_timeout(
        stream,
        timeout_seconds=timeout_seconds,
        provider_name=provider_name,
        model_name=model_name,
        first_event_timeout_seconds=DEFAULT_STREAM_FIRST_EVENT_TIMEOUT_SECONDS,
        aborted=lambda: abort_signal_cancelled(request),
    ):
        if abort_signal_cancelled(request):
            yield from cancelled_events()
            return None
        try:
            event = decode_responses_payload(raw_event)
        except ValueError:
            event = stream_chunk_payload(raw_event)
        event_type = event.get("type")
        if event_type == "error":
            nested_error = event.get("error")
            nested_mapping = nested_error if isinstance(nested_error, Mapping) else None
            direct_message = event.get("message")
            nested_message = nested_mapping.get("message") if nested_mapping is not None else None
            if isinstance(direct_message, str) and direct_message.strip():
                message = direct_message
            elif isinstance(nested_message, str) and nested_message.strip():
                message = nested_message
            else:
                message = "provider stream failed"
            error_payload: dict[str, object] = {"message": message, "error": nested_mapping if nested_mapping is not None else event}
            raw_status = event.get("status_code")
            if raw_status is None and nested_mapping is not None:
                raw_status = nested_mapping.get("status_code")
            if raw_status is None:
                raw_status = event.get("status")
            if raw_status is None and nested_mapping is not None:
                raw_status = nested_mapping.get("status")
            if type(raw_status) is int:
                error_payload["status_code"] = raw_status
            elif isinstance(raw_status, str) and raw_status.isdigit():
                error_payload["status_code"] = int(raw_status)
            raw_code = event.get("code")
            if not (isinstance(raw_code, str) and raw_code.strip()) and nested_mapping is not None:
                raw_code = nested_mapping.get("code")
            if isinstance(raw_code, str) and raw_code.strip():
                error_payload["code"] = raw_code
            headers = event.get("headers")
            if isinstance(headers, Mapping):
                error_payload["headers"] = dict(headers)
            raise TransportError(error_payload)
        if event_type == "response.failed":
            response = event.get("response")
            if not isinstance(response, Mapping):
                raise _stream_error(
                    "provider failure event was malformed",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_response",
                )
            failed_payload = dict(response)
            if failed_payload.get("status_code") is None:
                event_status = event.get("status_code")
                if type(event_status) is int:
                    failed_payload["status_code"] = event_status
                elif isinstance(event_status, str) and event_status.isdigit():
                    failed_payload["status_code"] = int(event_status)
            parse_responses_response(failed_payload, request, provider_name=provider_name, model_name=model_name)
            raise _stream_error("provider response failed", provider_name=provider_name, model_name=model_name, reason="provider_error")
        if event_type == "response.reasoning_summary_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise _stream_error(
                    "provider reasoning summary delta was malformed",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_reasoning_summary",
                )
            if delta:
                emitted_output = True
                reasoning_parts.append(delta)
                yield ProviderStreamEvent(kind="delta", channel="reasoning", text=delta, metadata={"source": "response.reasoning_summary_text.delta"})
            continue
        if event_type in {"response.output_text.delta", "response.refusal.delta"}:
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise _stream_error(
                    "provider text delta was malformed",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_text_delta",
                )
            if delta:
                emitted_output = True
                text_parts.append(delta)
                yield ProviderStreamEvent(kind="delta", channel="text", text=delta)
            continue
        if event_type == "response.output_item.added":
            item = event.get("item")
            if not isinstance(item, Mapping) or item.get("type") != "function_call":
                continue
            index = _output_index(event.get("output_index"), provider_name=provider_name, model_name=model_name)
            if index in calls:
                raise _stream_error(
                    "provider stream repeated a function call",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="duplicate_tool_call",
                )
            call = _call_from_item(item, index, provider_name=provider_name, model_name=model_name)
            calls[index] = call
            yield _start_event(call, reverse)
            if call.fragments:
                initial = call.fragments.pop()
                emitted_output = True
                yield _delta_event(call, initial)
            continue
        if event_type == "response.function_call_arguments.delta":
            index = _output_index(event.get("output_index"), provider_name=provider_name, model_name=model_name)
            call = calls.get(index)
            delta = event.get("delta")
            if call is None or call.ended or event.get("item_id") != call.item_id or not isinstance(delta, str):
                raise _stream_error(
                    "provider function call delta did not match an active call",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_tool_call_delta",
                )
            if delta:
                emitted_output = True
                yield _delta_event(call, delta)
            continue
        if event_type == "response.function_call_arguments.done":
            index = _output_index(event.get("output_index"), provider_name=provider_name, model_name=model_name)
            call = calls.get(index)
            arguments = event.get("arguments")
            if call is None or call.ended or event.get("item_id") != call.item_id or not isinstance(arguments, str):
                raise _stream_error(
                    "provider function call completion did not match an active call",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_tool_call_completion",
                )
            complete_item = {"type": "function_call", "id": call.item_id, "call_id": call.call_id, "name": call.name, "arguments": arguments}
            for call_event in _finish_call(complete_item, index, calls, reverse, provider_name=provider_name, model_name=model_name):
                if (call_event.kind == "tool_call_delta" and bool(call_event.arguments_delta)) or call_event.kind == "tool_call_end":
                    emitted_output = True
                yield call_event
            continue
        if event_type == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                index = _output_index(event.get("output_index"), provider_name=provider_name, model_name=model_name)
                for call_event in _finish_call(item, index, calls, reverse, provider_name=provider_name, model_name=model_name):
                    if (call_event.kind == "tool_call_delta" and bool(call_event.arguments_delta)) or call_event.kind == "tool_call_end":
                        emitted_output = True
                    yield call_event
            continue
        if event_type in {"response.completed", "response.incomplete"}:
            response = event.get("response")
            if not isinstance(response, Mapping):
                raise _stream_error(
                    "provider terminal event was malformed",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_response",
                )
            result = parse_responses_response(response, request, provider_name=provider_name, model_name=model_name, stored=store)
            output_items = response.get("output")
            if not isinstance(output_items, list):
                raise _stream_error(
                    "provider terminal output was malformed",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="malformed_response",
                )
            for index, item in enumerate(output_items):
                if isinstance(item, Mapping) and item.get("type") == "function_call":
                    for call_event in _finish_call(item, index, calls, reverse, provider_name=provider_name, model_name=model_name):
                        if (call_event.kind == "tool_call_delta" and bool(call_event.arguments_delta)) or call_event.kind == "tool_call_end":
                            emitted_output = True
                        yield call_event
            if "".join(text_parts) != (result.output or ""):
                raise _stream_error(
                    "provider stream text did not match its terminal response",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="terminal_text_mismatch",
                )
            if "".join(reasoning_parts) != (result.reasoning or ""):
                raise _stream_error(
                    "provider reasoning summary did not match its terminal response",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="terminal_reasoning_mismatch",
                )
            terminal_result = result

    if terminal_result is None:
        raise _stream_error(
            "provider stream ended without a terminal response",
            provider_name=provider_name,
            model_name=model_name,
            reason="missing_terminal_event",
            retryable=not emitted_output,
        )
    metadata = dict(terminal_result.metadata or {})
    metadata["finish_reason_reported"] = terminal_result.finish_reason_reported
    yield ProviderStreamEvent(
        kind="done",
        done_reason=terminal_result.done_reason,
        usage=terminal_result.usage,
        metadata=metadata,
    )
    write_provider_trace(
        request=payload,
        response={"native_stream": True},
        metadata={
            "session_id": request.metadata.get("session_id"),
            "provider": provider_name,
            "model": request.model_name,
            "attempt": request.attempt,
            "stream": True,
            "transport": "openai_responses",
        },
    )
    return terminal_result


def stream_responses_events(
    request: ProviderTurnRequest,
    *,
    default_provider_name: str,
    transport: Transport,
    payload: dict[str, object],
    timeout_seconds: float,
    store: bool = True,
) -> Iterator[ProviderStreamEvent]:
    yield from _drive_responses_stream(
        request,
        default_provider_name=default_provider_name,
        transport=transport,
        payload=payload,
        timeout_seconds=timeout_seconds,
        store=store,
    )


def collect_responses_stream(
    request: ProviderTurnRequest,
    *,
    default_provider_name: str,
    transport: Transport,
    payload: dict[str, object],
    timeout_seconds: float,
    store: bool = True,
) -> ProviderTurnResult:
    """Run one streaming Responses turn and return its validated terminal result."""
    provider_name = request.provider_name or default_provider_name
    model_name = request.model_name or "unknown"
    if abort_signal_cancelled(request):
        raise ProviderExecutionError(
            kind="cancelled",
            provider_name=provider_name,
            model_name=model_name,
            message="provider turn cancelled",
            retryable=False,
        )
    stream = _drive_responses_stream(
        request,
        default_provider_name=default_provider_name,
        transport=transport,
        payload=payload,
        timeout_seconds=timeout_seconds,
        store=store,
    )
    try:
        while True:
            try:
                event = next(stream)
            except StopIteration as stop:
                if isinstance(stop.value, ProviderTurnResult):
                    return stop.value
                raise _stream_error(
                    "provider stream ended without a terminal response",
                    provider_name=provider_name,
                    model_name=model_name,
                    reason="missing_terminal_event",
                ) from None
            if event.kind == "error":
                raise ProviderExecutionError(
                    kind=event.error_kind or "provider_error",
                    provider_name=provider_name,
                    model_name=model_name,
                    message=event.error or "provider stream failed",
                    retryable=bool(event.retryable),
                )
    finally:
        stream.close()


__all__ = ["collect_responses_stream", "stream_responses_events"]
