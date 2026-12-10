"""Unit tests for the web plugin's ``web_search`` tool."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from voidcode.plugins.web import create_plugin
from voidcode.plugins.web.web_search import (
    MAX_SEARCH_RESPONSE_BYTES,
    WebSearchItem,
    WebSearchResultBody,
    WebSearchTool,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ConfirmedStop, TextOutput, ToolCall, ToolFailure, ToolResult, ToolSuccess


class _DummyServices:
    """Core service bag stand-in: web_search never touches core services."""


class _AbortSignal:
    def __init__(self, *, cancelled: bool = False) -> None:
        self.cancelled = cancelled
        self.reason: str | None = None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self.cancelled = value
        self.reason = reason if value else None


_SERVICES = cast(Any, _DummyServices())

_SEARCH_ENV_VARS = (
    "EXA_API_KEY",
    "TAVILY_API_KEY",
    "BRAVE_API_KEY",
    "DEEPSEEK_API_KEY",
    "TINYFISH_API_KEY",
    "JINA_API_KEY",
    "KAGI_API_KEY",
    "FIRECRAWL_API_KEY",
    "FIRECRAWL_BASE_URL",
    "FIRECRAWL_API_URL",
    "SEARXNG_ENDPOINT",
    "SEARXNG_TOKEN",
    "SEARXNG_BASIC_USERNAME",
    "SEARXNG_BASIC_PASSWORD",
)


@pytest.fixture(autouse=True)
def _isolate_search_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _SEARCH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def tool_context(tmp_path: Path) -> ToolContext:
    return ToolContext(
        workspace=tmp_path,
        session_id="s",
        run_id="r",
        invocation_id="i",
        revision_id="rev",
        actor="model",
    )


def _web_search_tool() -> WebSearchTool:
    return cast(WebSearchTool, {tool.definition.name: tool for tool in create_plugin({}).tools}["web_search"])


def _mock_transport(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    client_type = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "voidcode.plugins.web.web_search.httpx.Client",
        lambda *args, **kwargs: client_type(*args, transport=transport, **kwargs),
    )


def _json_response(payload: Mapping[str, object], request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=payload, request=request)


def _run_search(context: ToolContext, arguments: dict[str, object]) -> ToolResult:
    return _web_search_tool().invoke(
        ToolCall(tool_name="web_search", arguments=arguments),
        context=context,
        services=_SERVICES,
    )


def _text(result: ToolResult) -> str:
    output = result.output
    assert isinstance(output, TextOutput), output
    return output.text


def _assert_single_result(result: ToolResult, source: str, item: WebSearchItem) -> None:
    assert result.status == "ok"
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.source == source
    assert result.body.results == (item,)
    assert result.output.bounds.source == source
    assert f"1. {item.title}" in _text(result) and item.url in _text(result)


def test_websearch_tool_rejects_empty_query(tool_context: ToolContext) -> None:
    result = _run_search(tool_context, {"query": "   "})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": 42},
        {"query": "test", "unknown": True},
        *({"query": "test", "numResults": value} for value in (0, -1, 21, True, "5", 5.0, None)),
    ],
)
def test_websearch_rejects_invalid_arguments_before_http(tool_context: ToolContext, arguments: dict[str, object]) -> None:
    result = _run_search(tool_context, arguments)
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"


def test_web_tool_descriptions_label_untrusted_content() -> None:
    tools = {tool.definition.name: tool for tool in create_plugin({}).tools}
    assert "untrusted" in tools["web_search"].definition.description
    assert "untrusted" in tools["web_fetch"].definition.description


@pytest.mark.parametrize(
    ("arguments", "expected_num_results"),
    [({"query": "test", "numResults": 5}, 5), ({"query": "test"}, 8)],
)
def test_websearch_tool_returns_structured_exa_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, object],
    expected_num_results: int,
) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    snippet = "selected-highlight-" * 20

    def handle(request: httpx.Request) -> httpx.Response:
        request_body = json.loads(request.content) if request.content else {}
        if (
            request.method == "POST"
            and request_body.get("query") == "test"
            and request_body.get("numResults") == expected_num_results
            and request_body.get("type") == "auto"
            and request_body.get("contents") == {"highlights": True}
        ):
            return _json_response(
                {"results": [{"title": "Example", "url": "https://example.com", "highlights": [snippet]}]},
                request,
            )
        return httpx.Response(400 if request.method == "POST" else 503, request=request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, arguments)

    assert result.status == "ok"
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.num_results == 1
    assert result.body.source == "exa"
    assert result.body.effective_query == "test"
    assert result.body.query_truncated is False
    assert result.body.results == (WebSearchItem(1, "Example", "https://example.com", snippet),)
    assert result.output.bounds.source == "exa"


def test_websearch_tool_returns_structured_tavily_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.headers.get("Authorization") == "Bearer test-tavily-key"
        body = json.loads(request.content)
        assert body["query"] == "python async"
        assert body["max_results"] == 8
        return _json_response(
            {
                "results": [
                    {
                        "title": "Python Async Guide",
                        "url": "https://example.com/python-async",
                        "content": "A comprehensive guide to asyncio in Python.",
                    }
                ]
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "python async"}),
        "tavily",
        WebSearchItem(1, "Python Async Guide", "https://example.com/python-async", "A comprehensive guide to asyncio in Python."),
    )


def test_websearch_tool_returns_structured_brave_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/res/v1/web/search"
        assert request.headers.get("X-Subscription-Token") == "test-brave-key"
        assert request.url.params["q"] == "brave search"
        assert request.url.params["count"] == "5"
        return _json_response(
            {
                "web": {
                    "results": [
                        {
                            "title": "Brave Search Engine",
                            "url": "https://search.brave.com",
                            "description": "Private, independent search engine.",
                        }
                    ]
                }
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "brave search", "numResults": 5}),
        "brave",
        WebSearchItem(1, "Brave Search Engine", "https://search.brave.com", "Private, independent search engine."),
    )


def test_websearch_tool_returns_structured_deepseek_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.deepseek.com/v1/tools/search"
        assert request.headers.get("Authorization") == "Bearer test-deepseek-key"
        body = json.loads(request.content)
        assert body["query"] == "deepseek v4"
        assert body["count"] == 8
        return _json_response(
            {
                "results": [
                    {
                        "title": "DeepSeek V4 model released",
                        "url": "https://example.com/deepseek-v4",
                        "snippet": "DeepSeek V4 is now available.",
                    }
                ]
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "deepseek v4"}),
        "deepseek",
        WebSearchItem(1, "DeepSeek V4 model released", "https://example.com/deepseek-v4", "DeepSeek V4 is now available."),
    )


def test_websearch_tool_discloses_deepseek_query_truncation(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    seen: dict[str, object] = {}
    long_query = "x" * 200

    def handle(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return _json_response({"results": []}, request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": long_query})

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, WebSearchResultBody)
    assert seen["query"] == "x" * 128
    assert result.body.query == long_query
    assert result.body.effective_query == "x" * 128
    assert result.body.query_truncated is True
    assert _text(result).startswith("Note: the DeepSeek backend accepts at most 128 characters;")
    assert '"' + "x" * 128 + '"' in _text(result)


def test_websearch_tool_returns_structured_tinyfish_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "test-tinyfish-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.search.tinyfish.ai"
        assert request.headers.get("X-API-Key") == "test-tinyfish-key"
        assert request.url.params["query"] == "tinyfish search"
        assert "num_results" not in request.url.params
        return _json_response(
            {
                "results": [
                    {
                        "title": "TinyFish Result",
                        "url": "https://example.com/tinyfish",
                        "snippet": "TinyFish search snippet.",
                    }
                ]
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "tinyfish search", "numResults": 5}),
        "tinyfish",
        WebSearchItem(1, "TinyFish Result", "https://example.com/tinyfish", "TinyFish search snippet."),
    )


def test_websearch_tool_returns_structured_jina_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JINA_API_KEY", "test-jina-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "s.jina.ai"
        assert request.headers.get("Authorization") == "Bearer test-jina-key"
        assert request.headers.get("X-Respond-With") == "no-content"
        assert request.url.params["count"] == "5"
        return _json_response(
            {
                "code": 200,
                "data": [
                    {
                        "title": "Jina Result",
                        "url": "https://example.com/jina",
                        "description": "Jina reader search snippet.",
                    }
                ],
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "jina search", "numResults": 5}),
        "jina",
        WebSearchItem(1, "Jina Result", "https://example.com/jina", "Jina reader search snippet."),
    )


def test_websearch_tool_returns_structured_kagi_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KAGI_API_KEY", "test-kagi-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://kagi.com/api/v1/search"
        assert request.headers.get("Authorization") == "Bearer test-kagi-key"
        body = json.loads(request.content)
        assert body["query"] == "kagi search"
        assert body["limit"] == 5
        assert body["workflow"] == "search"
        return _json_response(
            {
                "data": {
                    "search": [
                        {
                            "title": "Kagi Result",
                            "url": "https://example.com/kagi",
                            "snippet": "Kagi search snippet.",
                        }
                    ],
                    "news": [
                        {
                            "title": "Kagi News",
                            "url": "https://example.com/kagi-news",
                            "snippet": "Kagi news snippet.",
                        }
                    ],
                }
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "kagi search", "numResults": 5})

    assert result.status == "ok"
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.source == "kagi"
    assert result.body.results == (
        WebSearchItem(1, "Kagi Result", "https://example.com/kagi", "Kagi search snippet."),
        WebSearchItem(2, "Kagi News", "https://example.com/kagi-news", "Kagi news snippet."),
    )


def test_websearch_tool_returns_structured_firecrawl_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.firecrawl.dev/v2/search"
        assert request.headers.get("Authorization") == "Bearer test-firecrawl-key"
        body = json.loads(request.content)
        assert body["query"] == "firecrawl search"
        assert body["limit"] == 5
        assert body["sources"] == [{"type": "web"}]
        return _json_response(
            {
                "success": True,
                "data": [
                    {
                        "title": "Firecrawl Result",
                        "url": "https://example.com/firecrawl",
                        "description": "Firecrawl search snippet.",
                    }
                ],
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "firecrawl search", "numResults": 5}),
        "firecrawl",
        WebSearchItem(1, "Firecrawl Result", "https://example.com/firecrawl", "Firecrawl search snippet."),
    )


def test_websearch_tool_returns_structured_searxng_results(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARXNG_ENDPOINT", "https://searxng.local")
    monkeypatch.setenv("SEARXNG_TOKEN", "test-searxng-token")

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "searxng.local"
        assert request.url.path == "/search"
        assert request.headers.get("Authorization") == "Bearer test-searxng-token"
        assert request.url.params["q"] == "searxng search"
        assert request.url.params["format"] == "json"
        return _json_response(
            {
                "results": [
                    {
                        "title": "SearXNG Result",
                        "url": "https://example.com/searxng",
                        "content": "SearXNG content snippet.",
                    }
                ]
            },
            request,
        )

    _mock_transport(monkeypatch, handle)
    _assert_single_result(
        _run_search(tool_context, {"query": "searxng search"}),
        "searxng",
        WebSearchItem(1, "SearXNG Result", "https://example.com/searxng", "SearXNG content snippet."),
    )


def test_websearch_tool_prefers_first_available_provider(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.tavily.com/search"
        return _json_response({"results": []}, request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.source == "tavily"


def test_websearch_tool_uses_keyless_jina_without_any_credential(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "s.jina.ai"
        assert "Authorization" not in request.headers
        return _json_response(
            {"code": 200, "data": [{"title": "Keyless Jina", "url": "https://example.com/keyless", "description": "No key needed."}]},
            request,
        )

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test"})

    _assert_single_result(
        result,
        "jina (keyless)",
        WebSearchItem(1, "Keyless Jina", "https://example.com/keyless", "No key needed."),
    )
    assert "Search source: jina (keyless)" in _text(result)


def test_websearch_tool_reports_keyless_jina_refusal_without_fallback(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "s.jina.ai"
        return httpx.Response(429, request=request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.source == "jina (keyless)"
    assert "Search source: jina (keyless)" in _text(result)


def test_websearch_tool_winner_failure_is_final(
    tool_context: ToolContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")

    def handle(request: httpx.Request) -> httpx.Response:
        assert "api.exa.ai" in str(request.url)
        return httpx.Response(503, request=request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.source == "exa"
    assert result.timeout_seconds is None


def test_websearch_tool_bounds_error_messages(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("internal-socket-detail")

    _mock_transport(monkeypatch, fail)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "internal-socket-detail" not in result.error
    assert result.timeout_seconds is None


def test_websearch_tool_sets_timeout_metadata_only_for_timeouts(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    _mock_transport(monkeypatch, fail)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert result.timeout_seconds == 30


def test_websearch_tool_bounds_oversized_response(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _json_response({"results": [], "padding": "x" * (MAX_SEARCH_RESPONSE_BYTES + 1024)}, request)

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "byte limit" in result.error
    assert calls == ["https://api.exa.ai/search"]


def test_websearch_tool_bounds_malformed_configured_endpoint(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARXNG_ENDPOINT", "http://[::1")

    def unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a malformed endpoint must not reach the transport")

    _mock_transport(monkeypatch, unexpected)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "endpoint is not a valid URL" in result.error


def test_websearch_tool_cancelled_before_provider_call(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _json_response({"results": []}, request)

    _mock_transport(monkeypatch, handle)
    context = ToolContext(
        workspace=tool_context.workspace,
        session_id="s",
        run_id="r",
        invocation_id="i",
        revision_id="rev",
        actor="model",
        abort_signal=cast(Any, _AbortSignal(cancelled=True)),
    )
    result = _run_search(context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "cancelled" in result.error
    assert isinstance(result.execution, ConfirmedStop)
    assert result.execution.cancellation_signalled is True
    assert calls == []


def test_websearch_tool_cancelled_after_provider_call_discards_results(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    signal = _AbortSignal()

    def handle(request: httpx.Request) -> httpx.Response:
        signal.set_cancelled(True)
        return _json_response({"results": [{"title": "Example", "url": "https://example.com", "highlights": []}]}, request)

    _mock_transport(monkeypatch, handle)
    context = ToolContext(
        workspace=tool_context.workspace,
        session_id="s",
        run_id="r",
        invocation_id="i",
        revision_id="rev",
        actor="model",
        abort_signal=cast(Any, signal),
    )
    result = _run_search(context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "cancelled" in result.error
    assert isinstance(result.execution, ConfirmedStop)
    assert result.execution.cancellation_signalled is True


class _CancelAfterFirstChunk(httpx.SyncByteStream):
    def __init__(self, signal: _AbortSignal) -> None:
        self._signal = signal

    def __iter__(self):
        yield b'{"results": ['
        self._signal.set_cancelled(True)
        yield b'{"title": "late", "url": "https://late.example"}]}'


def test_websearch_tool_cancelled_between_stream_chunks(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    signal = _AbortSignal()

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_CancelAfterFirstChunk(signal), request=request)

    _mock_transport(monkeypatch, handle)
    context = ToolContext(
        workspace=tool_context.workspace,
        session_id="s",
        run_id="r",
        invocation_id="i",
        revision_id="rev",
        actor="model",
        abort_signal=cast(Any, signal),
    )
    result = _run_search(context, {"query": "test"})

    assert isinstance(result, ToolFailure)
    assert "cancelled" in result.error
    assert isinstance(result.execution, ConfirmedStop)
    assert result.execution.cancellation_signalled is True


def test_websearch_disables_proxy_environment(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    seen: dict[str, object] = {}
    original = httpx.Client
    transport = httpx.MockTransport(lambda request: _json_response({"results": []}, request))

    def factory(*, timeout: float | httpx.Timeout | None, trust_env: bool) -> httpx.Client:
        seen["trust_env"] = trust_env
        return original(timeout=timeout, transport=transport, trust_env=trust_env)

    monkeypatch.setattr("voidcode.plugins.web.web_search.httpx.Client", factory)
    result = _run_search(tool_context, {"query": "test"})

    assert isinstance(result, ToolSuccess)
    assert seen["trust_env"] is False


def test_websearch_tool_filters_until_requested_valid_results(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")

    def handle(request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"results": [{"title": "missing-url"}, {"title": "Valid", "url": "https://valid.example"}]},
            request,
        )

    _mock_transport(monkeypatch, handle)
    result = _run_search(tool_context, {"query": "test", "numResults": 1})

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.num_results == 1
    assert result.body.results == (WebSearchItem(1, "Valid", "https://valid.example", ""),)


def test_websearch_tool_reports_empty_results(tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "test-key")
    _mock_transport(monkeypatch, lambda request: _json_response({"results": []}, request))

    result = _run_search(tool_context, {"query": "missing"})

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, WebSearchResultBody)
    assert result.body.num_results == 0
    assert result.body.effective_query == "missing"
    assert result.body.query_truncated is False
    assert result.body.results == ()
