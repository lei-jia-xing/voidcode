"""Behavior tests for the providers plugin dispatch, pricing and reasoning rules.

The plugin owns provider policy; these tests drive it over a real loopback HTTP
server so the asserted facts are wire facts, not internal calls.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping

import pytest

from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.capabilities.providers.dispatch import RegisteredProvider, build_registered_providers
from voidcode.sdk.provider import (
    ProviderAbortSignal,
    ProviderCacheRetention,
    ProviderExecutionError,
    ProviderMessage,
    ProviderReasoningEffort,
    ProviderTurnRequest,
)
from voidcode.sdk.tools import ToolCall, ToolDefinition


@pytest.fixture
def loopback_server() -> Iterator[OpenAILoopbackServer]:
    server = OpenAILoopbackServer([])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _provider(entries: dict[str, object], *, name: str = "deepseek") -> RegisteredProvider:
    providers = {provider.name: provider for provider in build_registered_providers({"providers": entries})}
    assert name in providers
    return providers[name]


def _base_url(server: OpenAILoopbackServer) -> str:
    return f"http://127.0.0.1:{server.server_port}/v1"


def _tool() -> ToolDefinition:
    return ToolDefinition(name="read", description="Read a file", input_schema={"type": "object", "properties": {"path": {"type": "string"}}})


def _request(
    *messages: ProviderMessage,
    available_tools: tuple[ToolDefinition, ...] = (),
    raw_model: str | None = "deepseek/deepseek-chat",
    provider_name: str | None = "deepseek",
    model_name: str | None = "deepseek-chat",
    reasoning_effort: ProviderReasoningEffort | None = None,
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


def test_unconfigured_provider_is_refused_without_a_request(loopback_server: OpenAILoopbackServer) -> None:
    provider = _provider({"deepseek": {"api_key": "key", "base_url": _base_url(loopback_server)}})

    with pytest.raises(ProviderExecutionError) as excinfo:
        provider.propose_turn(_request(ProviderMessage("user", "hi"), provider_name="ghost"))

    assert excinfo.value.kind == "not_configured"
    assert loopback_server.requests == []


def test_missing_provider_name_is_refused(loopback_server: OpenAILoopbackServer) -> None:
    provider = _provider({"deepseek": {"api_key": "key", "base_url": _base_url(loopback_server)}})

    with pytest.raises(ProviderExecutionError) as excinfo:
        provider.propose_turn(_request(ProviderMessage("user", "hi"), provider_name=None))

    assert excinfo.value.kind == "not_configured"
    assert loopback_server.requests == []


def test_opaque_metadata_does_not_select_a_different_tool_protocol(loopback_server):
    loopback_server.replies.append(openai_response(message={"content": "done"}, finish="stop"))
    provider = _provider({"endpoint": {"api_key": "loopback-key", "base_url": _base_url(loopback_server)}}, name="endpoint")
    request = _request(
        ProviderMessage("user", "request"),
        ProviderMessage("assistant", tool_calls=(ToolCall("read", {"path": "a"}, tool_call_id="call-1"),)),
        ProviderMessage("tool", "body", tool_name="read", tool_call_id="call-1"),
        provider_name="endpoint",
        model_name="model",
        raw_model="endpoint/model",
        available_tools=(_tool(),),
        metadata={"tool_feedback_mode": "synthetic_user_message"},
    )
    try:
        provider.propose_turn(request)
        assert [message["role"] for message in loopback_server.requests[0]["messages"]] == ["user", "assistant", "tool"]
    finally:
        provider.close()
