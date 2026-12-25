"""OpenAI Responses API provider behavior through the real SDK transport."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.fixtures.narrowing import as_mapping, as_sequence
from voidcode.capabilities.providers.dispatch import RegisteredProvider, build_registered_providers
from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.provider import (
    ProviderAbortSignal,
    ProviderCacheRetention,
    ProviderExecutionError,
    ProviderMessage,
    ProviderReasoningEffort,
    ProviderTurnRequest,
)
from voidcode.sdk.tools import ToolCall, ToolDefinition


class _ResponsesLoopback(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ResponsesHandler)
        self.requests: list[dict[str, object]] = []
        self.paths: list[str] = []
        self.replies: list[dict[str, object]] = []
        self.status = 200

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        super().serve_forever(poll_interval=poll_interval)


class _ResponsesHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = self.server
        assert isinstance(server, _ResponsesLoopback)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.requests.append(payload)
        server.paths.append(self.path)
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        reply = server.replies.pop(0)
        if payload.get("stream") is True:
            events = reply["events"]
            assert isinstance(events, list)
            body = b"".join(
                f"event: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()
                for event in events
                if isinstance(event, Mapping) and isinstance(event.get("type"), str)
            )
            content_type = "text/event-stream"
        else:
            body = json.dumps(reply).encode()
            content_type = "application/json"
        self.send_response(server.status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


@pytest.fixture
def server() -> Iterator[_ResponsesLoopback]:
    loopback = _ResponsesLoopback()
    thread = threading.Thread(target=loopback.serve_forever, daemon=True)
    thread.start()
    try:
        yield loopback
    finally:
        loopback.shutdown()
        loopback.server_close()
        thread.join(timeout=5)


@pytest.fixture
def provider(server: _ResponsesLoopback) -> Iterator[RegisteredProvider]:
    adapters = {
        adapter.name: adapter
        for adapter in build_registered_providers(
            {"providers": {"openai": {"api": "responses", "api_key": "responses-loopback-key", "base_url": server.base_url}}}
        )
    }
    adapter = adapters["openai"]
    try:
        yield adapter
    finally:
        adapter.close()


def _request(
    *messages: ProviderMessage,
    available_tools: tuple[ToolDefinition, ...] = (),
    raw_model: str | None = "openai/loopback-model",
    provider_name: str | None = "openai",
    model_name: str | None = "loopback-model",
    reasoning_effort: ProviderReasoningEffort | None = "medium",
    cache_retention: ProviderCacheRetention | None = None,
    attempt: int = 0,
    abort_signal: ProviderAbortSignal | None = None,
    metadata: Mapping[str, object] | None = None,
    max_output_tokens: int | None = None,
) -> ProviderTurnRequest:
    return ProviderTurnRequest(
        messages=messages,
        available_tools=available_tools,
        raw_model=raw_model,
        provider_name=provider_name,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
        cache_retention=cache_retention,
        attempt=attempt,
        abort_signal=abort_signal,
        metadata={} if metadata is None else metadata,
        max_output_tokens=max_output_tokens,
    )


def _tool() -> ToolDefinition:
    return ToolDefinition(
        name="read_file",
        description="Read one file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )


def _response(
    response_id: str,
    output: list[dict[str, object]],
    *,
    status: str = "completed",
    usage: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": 1,
        "completed_at": 2,
        "model": "loopback-model",
        "status": status,
        "output": output,
        "usage": usage,
    }


def _summary(text: str = '  compare both options\nchoose "b"  ') -> dict[str, object]:
    return {
        "id": "rs_reasoning",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": text}],
        "encrypted_content": "opaque-provider-reasoning",
    }


def _message(text: str) -> dict[str, object]:
    return {
        "id": "msg_answer",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _function_call(arguments: str = '{"path":"a.txt"}') -> dict[str, object]:
    return {
        "id": "fc_item_1",
        "type": "function_call",
        "status": "completed",
        "call_id": "call-1",
        "name": "read_file",
        "arguments": arguments,
    }


def test_non_streaming_response_preserves_reasoning_summary_and_usage(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    reasoning = _summary()
    answer = _message("The second choice is stronger.")
    server.replies.append(
        _response(
            "resp_summary",
            [reasoning, answer],
            usage={
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 5},
                "output_tokens": 20,
                "output_tokens_details": {"reasoning_tokens": 8},
                "total_tokens": 120,
            },
        )
    )

    result = provider.propose_turn(_request(ProviderMessage("system", "Be concise."), ProviderMessage("user", "Compare these.")))

    assert server.paths == ["/v1/responses"]
    wire_request = server.requests[0]
    assert wire_request["stream"] is False
    assert wire_request["store"] is True
    assert wire_request["instructions"] == "Be concise."
    assert wire_request["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert wire_request["include"] == ["reasoning.encrypted_content"]
    assert result.reasoning == '  compare both options\nchoose "b"  '
    assert result.output == "The second choice is stronger."
    assert result.done_reason == "completed"
    assert result.finish_reason_reported is True
    assert result.usage is not None
    assert (
        result.usage.input_tokens,
        result.usage.output_tokens,
        result.usage.cache_read_tokens,
        result.usage.uncached_input_tokens,
    ) == (100, 20, 5, 95)
    metadata = result.metadata
    assert metadata is not None
    state = as_mapping(metadata["openai_responses"], what="openai_responses")
    assert state["id"] == "resp_summary"
    saved_items = as_sequence(state["output"], what="output")
    saved_reasoning = as_mapping(saved_items[0], what="output[0]")
    assert saved_reasoning["encrypted_content"] == reasoning["encrypted_content"]
    assert isinstance(saved_reasoning["summary"], tuple)
    assert json_wire_value(saved_reasoning["summary"]) == reasoning["summary"]


def test_tool_call_continuation_uses_prior_response_id_and_keeps_opaque_items(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    reasoning = _summary("use the file tool")
    call = _function_call()
    server.replies.extend(
        [
            _response("resp_tool", [reasoning, call]),
            _response("resp_after_tool", [_message("The file says hello.")]),
        ]
    )
    first = provider.propose_turn(
        _request(ProviderMessage("system", "Follow the user's request."), ProviderMessage("user", "Read a.txt"), available_tools=(_tool(),))
    )

    assert first.done_reason == "tool_calls"
    assert first.tool_calls == (ToolCall("read_file", {"path": "a.txt"}, "call-1"),)
    first_metadata = first.metadata
    assert first_metadata is not None
    first_state = as_mapping(first_metadata["openai_responses"], what="openai_responses")
    first_items = as_sequence(first_state["output"], what="output")
    saved_reasoning = as_mapping(first_items[0], what="output[0]")
    assert saved_reasoning["encrypted_content"] == reasoning["encrypted_content"]

    next_turn = provider.propose_turn(
        _request(
            ProviderMessage("system", "Follow the user's request."),
            ProviderMessage("user", "Read a.txt"),
            ProviderMessage("assistant", first.output, tool_calls=first.tool_calls, reasoning=first.reasoning, metadata=first.metadata or {}),
            ProviderMessage("tool", "hello", tool_call_id="call-1", tool_name="read_file"),
            available_tools=(_tool(),),
        )
    )

    assert next_turn.output == "The file says hello."
    assert next_turn.done_reason == "completed"
    assert server.paths == ["/v1/responses", "/v1/responses"]
    first_request, followup_request = server.requests
    assert first_request["tools"] == [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read one file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]
    assert followup_request["previous_response_id"] == "resp_tool"
    assert followup_request["instructions"] == "Follow the user's request."
    assert followup_request["input"] == [{"type": "function_call_output", "call_id": "call-1", "output": "hello"}]


def test_incomplete_response_maps_the_native_terminal_reason(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    server.replies.append(
        _response("resp_partial", [_message("partial")], status="incomplete", usage={"input_tokens": 10, "output_tokens": 4})
        | {"incomplete_details": {"reason": "max_output_tokens"}}
    )

    result = provider.propose_turn(_request(ProviderMessage("user", "Continue.")))

    assert result.output == "partial"
    assert result.done_reason == "length"
    assert result.finish_reason_reported is True


def _stream_event(event_type: str, sequence: int, **fields: object) -> dict[str, object]:
    return {"type": event_type, "sequence_number": sequence, **fields}


def test_streaming_responses_emit_summary_tool_events_and_terminal_usage(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    summary = "streamed summary"
    function_call = _function_call()
    terminal = _response(
        "resp_stream",
        [_summary(summary), function_call, _message("Read completed.")],
        usage={"input_tokens": 41, "input_tokens_details": {"cached_tokens": 7}, "output_tokens": 22, "total_tokens": 63},
    )
    server.replies.append(
        {
            "events": [
                _stream_event("response.reasoning_summary_text.delta", 0, item_id="rs_reasoning", output_index=0, summary_index=0, delta=summary),
                _stream_event("response.output_text.delta", 1, item_id="msg_answer", output_index=2, content_index=0, delta="Read completed."),
                _stream_event("response.output_item.added", 2, output_index=1, item={**function_call, "arguments": "", "status": "in_progress"}),
                _stream_event("response.function_call_arguments.delta", 3, item_id="fc_item_1", output_index=1, delta='{"path":'),
                _stream_event("response.function_call_arguments.delta", 4, item_id="fc_item_1", output_index=1, delta='"a.txt"}'),
                _stream_event("response.function_call_arguments.done", 5, item_id="fc_item_1", output_index=1, arguments='{"path":"a.txt"}'),
                _stream_event("response.output_item.done", 6, output_index=1, item=function_call),
                _stream_event("response.completed", 7, response=terminal),
            ]
        }
    )

    events = list(provider.stream_turn(_request(ProviderMessage("user", "Read a.txt"), available_tools=(_tool(),))))

    assert server.paths == ["/v1/responses"]
    wire_request = server.requests[0]
    assert wire_request["stream"] is True
    assert "stream_options" not in wire_request
    assert [(event.kind, event.channel, event.text) for event in events if event.kind == "delta"] == [
        ("delta", "reasoning", summary),
        ("delta", "text", "Read completed."),
    ]
    assert [event.kind for event in events if event.kind.startswith("tool_call_")] == [
        "tool_call_start",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_end",
    ]
    done = events[-1]
    assert done.kind == "done"
    assert done.done_reason == "tool_calls"
    assert done.usage is not None
    assert (done.usage.input_tokens, done.usage.output_tokens, done.usage.cache_read_tokens, done.usage.uncached_input_tokens) == (41, 22, 7, 34)
    done_metadata = done.metadata
    assert done_metadata is not None
    state = as_mapping(done_metadata["openai_responses"], what="openai_responses")
    assert state["id"] == "resp_stream"


class _AbortSignal:
    def __init__(self) -> None:
        self.cancelled = False
        self.reason: str | None = None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self.cancelled = value
        self.reason = reason


def test_stream_cancellation_stops_after_the_observed_summary_delta(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    abort = _AbortSignal()
    terminal = _response("resp_cancel", [_summary("partial")])
    server.replies.append(
        {
            "events": [
                _stream_event("response.reasoning_summary_text.delta", 0, item_id="rs_reasoning", output_index=0, summary_index=0, delta="partial"),
                _stream_event("response.completed", 1, response=terminal),
            ]
        }
    )
    events = iter(provider.stream_turn(_request(ProviderMessage("user", "Think."), abort_signal=abort)))

    first = next(events)
    assert first.kind == "delta" and first.channel == "reasoning"
    abort.set_cancelled(True, reason="caller stopped")
    with pytest.raises(ProviderExecutionError) as error:
        next(events)
    assert error.value.kind == "cancelled" and error.value.retryable is False
    with pytest.raises(StopIteration):
        next(events)
    assert server.paths == ["/v1/responses"]


def _named_adapter(server: _ResponsesLoopback, name: str, entry: dict[str, object]) -> RegisteredProvider:
    adapters = {adapter.name: adapter for adapter in build_registered_providers({"providers": {name: entry}})}
    return adapters[name]


def test_endpoint_api_responses_selects_responses_wire(server: _ResponsesLoopback) -> None:
    adapter = _named_adapter(server, "endpoint", {"api_key": "loopback-key", "base_url": server.base_url, "api": "responses"})
    server.replies.append(_response("resp_endpoint", [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]))
    try:
        result = adapter.propose_turn(_request(ProviderMessage("user", "Hello."), raw_model="endpoint/loopback-model", provider_name="endpoint"))
    finally:
        adapter.close()
    assert result.output == "ok"
    assert server.paths == ["/v1/responses"]


def test_abliteration_row_pins_responses_wire(server: _ResponsesLoopback) -> None:
    adapter = _named_adapter(server, "abliteration", {"api_key": "loopback-key", "base_url": server.base_url})
    server.replies.append(_response("resp_abliteration", [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]))
    try:
        result = adapter.propose_turn(
            _request(ProviderMessage("user", "Hello."), raw_model="abliteration/loopback-model", provider_name="abliteration")
        )
    finally:
        adapter.close()
    assert result.output == "ok"
    assert server.paths == ["/v1/responses"]


def test_responses_http_errors_are_reported_without_chat_completions_fallback(provider: RegisteredProvider, server: _ResponsesLoopback) -> None:
    server.status = 400
    server.replies.append({"error": {"message": "unknown model", "type": "invalid_request_error", "code": "model_not_found"}})

    with pytest.raises(ProviderExecutionError):
        provider.propose_turn(_request(ProviderMessage("user", "Hello.")))

    assert server.paths == ["/v1/responses"]


def test_stateless_responses_replays_full_history_and_skips_unstored_anchors(server: _ResponsesLoopback) -> None:
    reasoning = _summary("plan statelessly")
    call = _function_call()
    stateless = _named_adapter(
        server,
        "openai",
        {"api": "responses", "store": False, "api_key": "responses-loopback-key", "base_url": server.base_url},
    )
    stateful = _named_adapter(
        server,
        "openai",
        {"api": "responses", "store": True, "api_key": "responses-loopback-key", "base_url": server.base_url},
    )
    server.replies.extend(
        [
            _response("resp_stateless_1", [reasoning, call]),
            _response("resp_stateless_2", [_message("Stateless ok.")]),
            _response("resp_stateful_3", [_message("Stateful after reload.")]),
        ]
    )
    try:
        first = stateless.propose_turn(
            _request(ProviderMessage("system", "Follow instructions."), ProviderMessage("user", "Read a.txt"), available_tools=(_tool(),))
        )
        assert first.metadata is not None
        first_state = as_mapping(first.metadata["openai_responses"], what="openai_responses")
        assert first_state["id"] == "resp_stateless_1"
        assert first_state["stored"] is False

        assistant_turn_1 = ProviderMessage("assistant", first.output, tool_calls=first.tool_calls, reasoning=first.reasoning, metadata=first.metadata)
        second = stateless.propose_turn(
            _request(
                ProviderMessage("system", "Follow instructions."),
                ProviderMessage("user", "Read a.txt"),
                assistant_turn_1,
                ProviderMessage("tool", "hello", tool_call_id="call-1", tool_name="read_file"),
                available_tools=(_tool(),),
            )
        )
        assert second.output == "Stateless ok."
        assert second.metadata is not None
        assert as_mapping(second.metadata["openai_responses"], what="openai_responses")["stored"] is False

        # Switching back to store=True mid-session must not anchor on unstored responses.
        third = stateful.propose_turn(
            _request(
                ProviderMessage("system", "Follow instructions."),
                ProviderMessage("user", "Read a.txt"),
                assistant_turn_1,
                ProviderMessage("tool", "hello", tool_call_id="call-1", tool_name="read_file"),
                ProviderMessage("assistant", second.output, metadata=second.metadata),
                ProviderMessage("user", "Follow up"),
                available_tools=(_tool(),),
            )
        )
        assert third.output == "Stateful after reload."
    finally:
        stateless.close()
        stateful.close()

    r1, r2, r3 = server.requests
    assert r1["store"] is False and "previous_response_id" not in r1
    assert r2["store"] is False and "previous_response_id" not in r2
    assert r2["input"] == [
        {"role": "user", "content": "Read a.txt"},
        reasoning,
        call,
        {"type": "function_call_output", "call_id": "call-1", "output": "hello"},
    ]
    assert r3["store"] is True and "previous_response_id" not in r3


def test_stream_only_propose_turn_streams_and_respects_cancellation(server: _ResponsesLoopback) -> None:
    adapter = _named_adapter(
        server,
        "openai",
        {"api": "responses", "store": False, "stream_only": True, "api_key": "responses-loopback-key", "base_url": server.base_url},
    )
    summary = "streamed for propose_turn"
    terminal = _response(
        "resp_stream_only",
        [_summary(summary), _message("Collected.")],
        usage={"input_tokens": 12, "output_tokens": 5, "total_tokens": 17},
    )
    server.replies.append(
        {
            "events": [
                _stream_event("response.reasoning_summary_text.delta", 0, item_id="rs_reasoning", output_index=0, summary_index=0, delta=summary),
                _stream_event("response.output_text.delta", 1, item_id="msg_answer", output_index=1, content_index=0, delta="Collected."),
                _stream_event("response.completed", 2, response=terminal),
            ]
        }
    )
    try:
        result = adapter.propose_turn(_request(ProviderMessage("user", "Summarize.")))
        assert server.requests[0]["stream"] is True
        assert server.requests[0]["store"] is False
        assert result.output == "Collected."
        assert result.reasoning == summary
        assert result.usage is not None and (result.usage.input_tokens, result.usage.output_tokens) == (12, 5)
        assert result.metadata is not None
        assert as_mapping(result.metadata["openai_responses"], what="openai_responses")["stored"] is False

        abort = _AbortSignal()
        abort.set_cancelled(True, reason="stopped before call")
        with pytest.raises(ProviderExecutionError) as caught:
            adapter.propose_turn(_request(ProviderMessage("user", "Cancelled."), abort_signal=abort))
        assert caught.value.kind == "cancelled"
        assert len(server.requests) == 1

        # Mid-stream abort via stream_only path raises ProviderExecutionError(kind="cancelled").
        class _MidAbortSignal:
            def __init__(self) -> None:
                self._checks = 0
                self.reason: str | None = "mid-stream cancel"

            @property
            def cancelled(self) -> bool:
                self._checks += 1
                return self._checks >= 2

        server.replies.append(
            {
                "events": [
                    _stream_event("response.output_text.delta", 0, item_id="msg_answer", output_index=0, content_index=0, delta="partial"),
                    _stream_event("response.completed", 1, response=terminal),
                ]
            }
        )
        with pytest.raises(ProviderExecutionError) as mid_caught:
            adapter.propose_turn(_request(ProviderMessage("user", "Mid cancel."), abort_signal=_MidAbortSignal()))
        assert mid_caught.value.kind == "cancelled"
    finally:
        adapter.close()
