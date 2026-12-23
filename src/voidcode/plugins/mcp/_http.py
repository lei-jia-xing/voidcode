"""Remote HTTP MCP client wrapper with bounded initial HTTP 429 Retry-After backoff."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx2

if TYPE_CHECKING:
    from voidcode.sdk.provider import ProviderAbortSignal

_DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
_DEFAULT_SSE_READ_TIMEOUT_SECONDS = 300.0
_MAX_INITIAL_429_ATTEMPTS = 3
_MAX_INITIAL_429_TOTAL_WAIT_SECONDS = 30.0
_INITIAL_429_BASE_BACKOFF_SECONDS = 1.0
_ABORT_SLEEP_SLICE_SECONDS = 0.05
_JSONRPC_INTERNAL_ERROR = -32603

type _AsyncSleep = Callable[[float], Awaitable[None]]


def _parse_retry_after_seconds(raw: str | None) -> float | None:
    """Parse numeric delta-seconds Retry-After values; ignore missing or non-numeric headers."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        seconds = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _initialize_request_id(request: httpx2.Request) -> tuple[bool, str | int | None]:
    """Identify an initial JSON-RPC ``initialize`` POST before any MCP session exists."""
    if request.method != "POST" or "mcp-session-id" in request.headers:
        return False, None
    try:
        payload = json.loads(request.content)
    except ValueError, UnicodeDecodeError:
        return False, None
    if not isinstance(payload, dict) or payload.get("method") != "initialize":
        return False, None
    raw_id = payload.get("id")
    request_id = raw_id if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else None
    return True, request_id


def _rate_limit_error_response(request: httpx2.Request, request_id: str | int | None, message: str) -> httpx2.Response:
    """Return a JSON-RPC error response so StreamableHTTP surfaces the exact 429 failure."""
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": _JSONRPC_INTERNAL_ERROR, "message": message},
    }
    return httpx2.Response(
        status_code=429,
        headers={"content-type": "application/json"},
        content=json.dumps(payload).encode("utf-8"),
        request=request,
    )


async def _wait_backoff(delay: float, *, sleep: _AsyncSleep, abort_signal: ProviderAbortSignal | None) -> bool:
    """Sleep for ``delay`` seconds in cancel-aware slices when an abort signal is present."""
    if delay <= 0:
        return abort_signal is not None and abort_signal.cancelled
    if abort_signal is None:
        await sleep(delay)
        return False
    remaining = delay
    while remaining > 0:
        if abort_signal.cancelled:
            return True
        step = min(remaining, _ABORT_SLEEP_SLICE_SECONDS)
        await sleep(step)
        remaining -= step
    return abort_signal.cancelled


class _Initial429RetryClient(httpx2.AsyncClient):
    """``httpx2.AsyncClient`` that retries initial ``initialize`` POSTs on HTTP 429."""

    def __init__(
        self,
        *,
        server_name: str,
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        max_attempts: int = _MAX_INITIAL_429_ATTEMPTS,
        max_total_wait_seconds: float = _MAX_INITIAL_429_TOTAL_WAIT_SECONDS,
        base_backoff_seconds: float = _INITIAL_429_BASE_BACKOFF_SECONDS,
        abort_signal: ProviderAbortSignal | None = None,
        sleep: _AsyncSleep = asyncio.sleep,
    ) -> None:
        client_timeout = httpx2.Timeout(_DEFAULT_HTTP_TIMEOUT_SECONDS, read=_DEFAULT_SSE_READ_TIMEOUT_SECONDS) if timeout is None else timeout
        kwargs: dict[str, Any] = {"timeout": client_timeout}
        if headers is not None:
            kwargs["headers"] = headers
        if transport is not None:
            kwargs["transport"] = transport
        super().__init__(**kwargs)
        self._server_name = server_name
        self._max_attempts = max(1, max_attempts)
        self._max_total_wait_seconds = max_total_wait_seconds
        self._base_backoff_seconds = base_backoff_seconds
        self._abort_signal = abort_signal
        self._sleep = sleep

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        is_init, request_id = _initialize_request_id(request)
        if not is_init:
            return await super().send(request, **kwargs)
        total_wait = 0.0
        for attempt in range(1, self._max_attempts + 1):
            response = await super().send(request, **kwargs)
            if response.status_code != 429:
                return response
            raw_retry_after = response.headers.get("retry-after")
            await response.aclose()
            if attempt >= self._max_attempts:
                return _rate_limit_error_response(
                    request,
                    request_id,
                    f"MCP[{self._server_name}]: remote HTTP server returned 429 Too Many Requests after {attempt} attempts",
                )
            parsed = _parse_retry_after_seconds(raw_retry_after)
            delay = parsed if parsed is not None else self._base_backoff_seconds * (2 ** (attempt - 1))
            if delay > self._max_total_wait_seconds or total_wait + delay > self._max_total_wait_seconds:
                detail = (
                    f"Retry-After {delay:g}s exceeds {self._max_total_wait_seconds:g}s cap"
                    if total_wait == 0.0
                    else f"cumulative Retry-After {total_wait + delay:g}s exceeds {self._max_total_wait_seconds:g}s cap"
                )
                return _rate_limit_error_response(
                    request,
                    request_id,
                    f"MCP[{self._server_name}]: remote HTTP server returned 429 Too Many Requests ({detail})",
                )
            total_wait += delay
            if await _wait_backoff(delay, sleep=self._sleep, abort_signal=self._abort_signal):
                return _rate_limit_error_response(
                    request,
                    request_id,
                    f"MCP[{self._server_name}]: cancelled while waiting to retry HTTP 429",
                )
        raise AssertionError("unreachable")
