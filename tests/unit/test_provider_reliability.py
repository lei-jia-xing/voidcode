"""Regression tests for provider retry, stream EOF, overflow stop reasons, and transient error classification."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import ClassVar

import pytest
from google.genai import types

from voidcode.capabilities.providers import retry as retry_mod
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.capabilities.providers.native.errors import parse_provider_error
from voidcode.capabilities.providers.native.google_native import GoogleGenAIProvider
from voidcode.capabilities.providers.native.openai_responses_stream import stream_responses_events
from voidcode.capabilities.providers.native.openai_stream import stream_turn_events
from voidcode.capabilities.providers.retry import RetryingTurnProvider, _retry_delay_seconds, stream_with_retry
from voidcode.sdk.provider import (
    ProviderConfigurationMode,
    ProviderDone,
    ProviderExecutionError,
    ProviderMessage,
    ProviderStreamEvent,
    ProviderTurnRequest,
    ProviderTurnResult,
    StreamableTurnProvider,
)


def _request(provider: str, model: str = "test-model") -> ProviderTurnRequest:
    return ProviderTurnRequest(
        messages=(ProviderMessage(role="user", content="hello"),),
        provider_name=provider,
        model_name=model,
    )


class _ScriptedTransport:
    def __init__(self, scripts: list[object]) -> None:
        self._scripts = list(scripts)
        self.calls = 0

    def request(self, payload: dict[str, object], *, timeout_seconds: float) -> object:
        del payload, timeout_seconds
        index = self.calls
        self.calls += 1
        item = self._scripts[index]
        return iter(item) if isinstance(item, list) else item


class _FnStreamProvider(StreamableTurnProvider):
    configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"

    def __init__(self, name: str, fn) -> None:
        self._name = name
        self._fn = fn

    @property
    def name(self) -> str:
        return self._name

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        raise AssertionError("streaming path expected")

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
        return self._fn(request)


def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(retry_mod.time, "sleep", sleeps.append)
    return sleeps


def test_openai_stream_retries_pre_first_byte_eof_and_refuses_post_first_byte_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    transport_ok = _ScriptedTransport(
        [
            # Role-only chunk with no text/tool output, then clean EOF without finish_reason.
            [{"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}],
            [
                {"id": "c2", "model": "m", "choices": [{"index": 0, "delta": {"content": "recovered"}, "finish_reason": None}]},
                {"id": "c2", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ],
        ]
    )
    provider = RetryingTurnProvider(
        _FnStreamProvider(
            "openai",
            lambda req: stream_turn_events(req, default_provider_name="openai", transport=transport_ok, payload={}, timeout_seconds=5.0),
        )
    )
    events = list(provider.stream_turn(_request("openai")))
    assert transport_ok.calls == 2
    assert len(sleeps) == 1
    assert any(ev.kind == "delta" and ev.text == "recovered" for ev in events)
    assert events[-1].kind == "done" and events[-1].done_reason == "stop"

    # Post-first-byte EOF must NOT retry.
    transport_partial = _ScriptedTransport(
        [
            [{"id": "c3", "model": "m", "choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}]}],
            [{"id": "c4", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}],
        ]
    )
    provider_partial = RetryingTurnProvider(
        _FnStreamProvider(
            "openai",
            lambda req: stream_turn_events(req, default_provider_name="openai", transport=transport_partial, payload={}, timeout_seconds=5.0),
        )
    )
    seen: list[ProviderStreamEvent] = []
    with pytest.raises(ProviderExecutionError) as exc_info:
        for ev in provider_partial.stream_turn(_request("openai")):
            seen.append(ev)
    assert transport_partial.calls == 1
    assert exc_info.value.retryable is False
    assert exc_info.value.details == {"source": "stream", "reason": "missing_terminal_event"}
    assert [ev.text for ev in seen] == ["partial"]


def test_openai_responses_stream_retries_pre_first_byte_eof_and_refuses_post_first_byte_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    completed = {
        "id": "resp_ok",
        "model": "m",
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}],
    }
    transport_ok = _ScriptedTransport(
        [
            [{"type": "response.in_progress"}],
            [
                {"type": "response.output_text.delta", "delta": "ok"},
                {"type": "response.completed", "response": completed},
            ],
        ]
    )
    provider = RetryingTurnProvider(
        _FnStreamProvider(
            "openai",
            lambda req: stream_responses_events(req, default_provider_name="openai", transport=transport_ok, payload={}, timeout_seconds=5.0),
        )
    )
    events = list(provider.stream_turn(_request("openai")))
    assert transport_ok.calls == 2
    assert len(sleeps) == 1
    assert events[-1].kind == "done" and events[-1].done_reason == "completed"

    transport_partial = _ScriptedTransport(
        [
            [{"type": "response.output_text.delta", "delta": "half"}],
            [{"type": "response.completed", "response": completed}],
        ]
    )
    provider_partial = RetryingTurnProvider(
        _FnStreamProvider(
            "openai",
            lambda req: stream_responses_events(req, default_provider_name="openai", transport=transport_partial, payload={}, timeout_seconds=5.0),
        )
    )
    seen: list[ProviderStreamEvent] = []
    with pytest.raises(ProviderExecutionError) as exc_info:
        for ev in provider_partial.stream_turn(_request("openai")):
            seen.append(ev)
    assert transport_partial.calls == 1
    assert exc_info.value.retryable is False
    assert exc_info.value.details == {"source": "stream", "reason": "missing_terminal_event"}
    assert [ev.text for ev in seen] == ["half"]


def test_openai_responses_stream_preserves_error_status_code_and_response_failed() -> None:
    from voidcode.capabilities.providers.native._wire_common import TransportError
    from voidcode.capabilities.providers.native.openai_wire import map_openai_exception

    transport_err = _ScriptedTransport(
        [
            [
                {
                    "type": "error",
                    "status_code": 503,
                    "headers": {"x-should-retry": "true"},
                    "error": {"type": "server_error", "code": "server_error", "message": "upstream overloaded"},
                }
            ]
        ]
    )
    with pytest.raises(TransportError) as raw_exc:
        list(stream_responses_events(_request("openai"), default_provider_name="openai", transport=transport_err, payload={}, timeout_seconds=5.0))
    mapped = map_openai_exception(raw_exc.value, provider_name="openai", model_name="test-model", source="stream")
    assert mapped.retryable is True
    assert mapped.message == "upstream overloaded"
    assert (mapped.details or {}).get("status_code") == 503
    assert (mapped.details or {}).get("error_code") == "server_error"
    assert (mapped.details or {}).get("x_should_retry") is True

    # response.failed propagates event-level status_code cleanly.
    transport_failed = _ScriptedTransport(
        [
            [
                {
                    "type": "response.failed",
                    "status_code": 502,
                    "response": {"status": "failed", "error": {"code": "server_error", "message": "gateway bad"}},
                }
            ]
        ]
    )
    with pytest.raises(TransportError) as failed_exc:
        list(stream_responses_events(_request("openai"), default_provider_name="openai", transport=transport_failed, payload={}, timeout_seconds=5.0))
    mapped_failed = map_openai_exception(failed_exc.value, provider_name="openai", model_name="test-model", source="stream")
    assert mapped_failed.retryable is True
    assert mapped_failed.message == "gateway bad"
    assert (mapped_failed.details or {}).get("status_code") == 502
    assert (mapped_failed.details or {}).get("error_code") == "server_error"


def test_anthropic_stream_retries_pre_first_byte_eof_and_refuses_post_first_byte_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    transport_ok = _ScriptedTransport(
        [
            [{"type": "message_start", "message": {"id": "msg_1", "model": "claude-sonnet-4"}}],
            [
                {"type": "message_start", "message": {"id": "msg_2", "model": "claude-sonnet-4"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
            ],
        ]
    )
    provider = RetryingTurnProvider(AnthropicMessagesProvider(transport=transport_ok))
    events = list(provider.stream_turn(_request("anthropic", "claude-sonnet-4")))
    assert transport_ok.calls == 2
    assert len(sleeps) == 1
    assert any(ev.kind == "delta" and ev.text == "hello" for ev in events)
    assert events[-1].kind == "done" and events[-1].done_reason == "stop"

    transport_partial = _ScriptedTransport(
        [
            [
                {"type": "message_start", "message": {"id": "msg_3", "model": "claude-sonnet-4"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial"}},
            ],
            [{"type": "message_stop"}],
        ]
    )
    provider_partial = RetryingTurnProvider(AnthropicMessagesProvider(transport=transport_partial))
    seen: list[ProviderStreamEvent] = []
    with pytest.raises(ProviderExecutionError) as exc_info:
        for ev in provider_partial.stream_turn(_request("anthropic", "claude-sonnet-4")):
            seen.append(ev)
    assert transport_partial.calls == 1
    assert exc_info.value.retryable is False
    assert exc_info.value.details == {"source": "stream", "reason": "missing_terminal_event"}
    assert [ev.text for ev in seen] == ["partial"]


def test_google_stream_retries_pre_first_byte_eof_and_preserves_malformed_empty_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    # Case 1: completely empty stream (0 chunks), then succeeds on attempt 2.
    calls = 0

    def _empty_then_ok(**kwargs):
        del kwargs
        nonlocal calls
        calls += 1
        if calls == 1:
            return iter([])
        return iter(
            [
                types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[types.Part(text="ok")]))]),
                types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="STOP")]),
            ]
        )

    google_empty = RetryingTurnProvider(GoogleGenAIProvider(client=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_empty_then_ok))))
    events = list(google_empty.stream_turn(_request("google", "gemini-2.5-flash")))
    assert calls == 2
    assert len(sleeps) == 1
    assert events[-1].kind == "done" and events[-1].done_reason == "stop"

    # Case 2: candidate chunk with no output/finish_reason, then EOF -> retries cleanly.
    cand_calls = 0

    def _candidate_no_output_then_ok(**kwargs):
        del kwargs
        nonlocal cand_calls
        cand_calls += 1
        if cand_calls == 1:
            return iter([types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[]))])])
        return iter([types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="STOP")])])

    google_cand = RetryingTurnProvider(
        GoogleGenAIProvider(client=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_candidate_no_output_then_ok)))
    )
    events2 = list(google_cand.stream_turn(_request("google", "gemini-2.5-flash")))
    assert cand_calls == 2
    assert events2[-1].kind == "done" and events2[-1].done_reason == "stop"

    # Case 3: post-first-byte EOF must NOT retry.
    partial_calls = 0

    def _partial(**kwargs):
        del kwargs
        nonlocal partial_calls
        partial_calls += 1
        return iter([types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[types.Part(text="partial")]))])])

    google_partial = RetryingTurnProvider(GoogleGenAIProvider(client=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_partial))))
    with pytest.raises(ProviderExecutionError) as exc_partial:
        list(google_partial.stream_turn(_request("google", "gemini-2.5-flash")))
    assert partial_calls == 1
    assert exc_partial.value.retryable is False
    assert exc_partial.value.details == {"source": "stream", "reason": "missing_terminal_event"}

    # Case 4: chunk present with empty candidates list stays malformed_response and non-retryable.
    malformed_calls = 0

    def _no_candidates(**kwargs):
        del kwargs
        nonlocal malformed_calls
        malformed_calls += 1
        return iter([types.GenerateContentResponse(candidates=[])])

    google_malformed = RetryingTurnProvider(
        GoogleGenAIProvider(client=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_no_candidates)))
    )
    with pytest.raises(ProviderExecutionError) as exc_malformed:
        list(google_malformed.stream_turn(_request("google", "gemini-2.5-flash")))
    assert malformed_calls == 1
    assert exc_malformed.value.retryable is False
    assert exc_malformed.value.details == {"source": "stream", "reason": "malformed_response"}


def test_anthropic_model_context_window_exceeded_maps_to_context_limit() -> None:
    # Non-streaming path
    unary_transport = _ScriptedTransport(
        [
            {
                "id": "msg_ovf",
                "model": "claude-sonnet-4",
                "stop_reason": "model_context_window_exceeded",
                "content": [{"type": "text", "text": "truncated"}],
            }
        ]
    )
    provider = AnthropicMessagesProvider(transport=unary_transport)
    with pytest.raises(ProviderExecutionError) as unary_exc:
        provider.propose_turn(_request("anthropic", "claude-sonnet-4"))
    assert unary_exc.value.kind == "context_limit"
    assert unary_exc.value.provider_name == "anthropic"
    assert unary_exc.value.model_name == "claude-sonnet-4"
    assert unary_exc.value.retryable is False

    # Streaming path (with message_stop)
    stream_transport = _ScriptedTransport(
        [
            [
                {"type": "message_start", "message": {"id": "msg_ovf_s", "model": "claude-sonnet-4"}},
                {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"}},
                {"type": "message_stop"},
            ]
        ]
    )
    stream_provider = AnthropicMessagesProvider(transport=stream_transport)
    with pytest.raises(ProviderExecutionError) as stream_exc:
        list(stream_provider.stream_turn(_request("anthropic", "claude-sonnet-4")))
    assert stream_exc.value.kind == "context_limit"
    assert stream_exc.value.provider_name == "anthropic"
    assert stream_exc.value.model_name == "claude-sonnet-4"
    assert stream_exc.value.retryable is False

    # Streaming path even if message_stop was dropped after stop_reason=model_context_window_exceeded
    trunc_transport = _ScriptedTransport(
        [
            [
                {"type": "message_start", "message": {"id": "msg_ovf_t", "model": "claude-sonnet-4"}},
                {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"}},
            ]
        ]
    )
    trunc_provider = RetryingTurnProvider(AnthropicMessagesProvider(transport=trunc_transport))
    with pytest.raises(ProviderExecutionError) as trunc_exc:
        list(trunc_provider.stream_turn(_request("anthropic", "claude-sonnet-4")))
    assert trunc_exc.value.kind == "context_limit"
    assert trunc_exc.value.retryable is False
    assert trunc_transport.calls == 1


def test_retry_delay_uses_equal_jitter_floor_without_retry_after() -> None:
    err = ProviderExecutionError(kind="rate_limit", provider_name="openai", model_name="m", message="429", retryable=True)
    for _ in range(50):
        assert 0.5 <= _retry_delay_seconds(err, 1) <= 1.0
        assert 1.0 <= _retry_delay_seconds(err, 2) <= 2.0
        assert 2.0 <= _retry_delay_seconds(err, 3) <= 4.0
        assert 15.0 <= _retry_delay_seconds(err, 10) <= 30.0
    explicit_zero = ProviderExecutionError(kind="rate_limit", provider_name="openai", model_name="m", message="429", retryable=True, retry_after=0.0)
    assert _retry_delay_seconds(explicit_zero, 1) == 0.0


@pytest.mark.parametrize(
    ("payload", "expected_retryable"),
    [
        ({"error": {"type": "overloaded_error", "message": "Overloaded"}}, True),
        ({"message": "overloaded_error: please try later"}, True),
        ({"code": "server_error", "message": "internal issue"}, True),
        ({"message": "stream interrupted by upstream"}, True),
        ({"message": "stream was interrupted"}, True),
        ({"message": "connection reset by peer"}, True),
        ({"status_code": 400, "message": "connection reset"}, False),
        ({"status_code": 401, "message": "invalid api key"}, False),
        ({"status_code": 403, "message": "server_error"}, False),
        ({"code": "model_not_found", "message": "server_error"}, False),
        # context_limit without status_code stays undecided (None), never relabeled True.
        ({"message": "prompt is too long; stream interrupted"}, None),
        ({"status_code": 400, "message": "prompt is too long; stream interrupted"}, False),
        ({"message": "overloaded_error", "headers": {"x-should-retry": "false"}}, False),
    ],
)
def test_errors_classifies_in_band_transient_stream_errors_conservatively(payload: dict[str, object], expected_retryable: bool | None) -> None:
    parsed = parse_provider_error(payload, source="stream")
    assert parsed.retryable is expected_retryable
    if expected_retryable is None:
        assert (
            retry_mod.should_retry(
                ProviderExecutionError(
                    kind=parsed.kind,
                    provider_name="openai",
                    model_name="m",
                    message=parsed.message,
                    retryable=parsed.retryable,
                    details=parsed.details,
                )
            )
            is False
        )


def test_stream_with_retry_retries_clean_empty_stream_return(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    attempts = 0

    def _attempt(attempt: int) -> Iterator[ProviderStreamEvent]:
        nonlocal attempts
        attempts = attempt
        if attempt == 1:
            return iter(())
        return iter((ProviderDone(done_reason="stop"),))

    events = list(stream_with_retry(_attempt, _request("openai"), provider="openai"))
    assert attempts == 2
    assert len(sleeps) == 1
    assert events[-1].kind == "done" and events[-1].done_reason == "stop"


def test_stream_with_retry_never_restarts_an_empty_reported_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    attempts: list[int] = []

    def _attempt(attempt: int) -> Iterator[ProviderStreamEvent]:
        attempts.append(attempt)
        yield ProviderDone(done_reason="stop")
        raise ProviderExecutionError(kind="rate_limit", provider_name="openai", model_name="test-model", message="late failure", retryable=True)

    events = stream_with_retry(_attempt, _request("openai"), provider="openai")
    assert next(events) == ProviderDone(done_reason="stop")
    with pytest.raises(ProviderExecutionError, match="late failure"):
        next(events)
    assert attempts == [1]
    assert sleeps == []
