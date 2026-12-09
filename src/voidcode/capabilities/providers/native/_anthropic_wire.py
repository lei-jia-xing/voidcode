"""Anthropic wire encoding, prompt caching, and SDK transport."""

from __future__ import annotations

import re
from collections.abc import Mapping
from threading import Lock
from typing import Any, ClassVar, cast

import httpx2
from anthropic import Anthropic
from anthropic import APIConnectionError as AnthropicAPIConnectionError
from anthropic import APIError as AnthropicAPIError
from anthropic import APITimeoutError as AnthropicAPITimeoutError
from anthropic import Omit as AnthropicAPIKeyOmit

from voidcode.sdk.provider import ProviderDoneReason, ProviderTokenUsage

from ..registry import PROVIDER_TABLE_BY_ID
from ._wire_common import (
    PLACEHOLDER_API_KEY,
    TransportError,
    build_usage,
    map_done_reason,
    strip_base_url,
    usage_int,
)

_DEFAULT_ANTHROPIC_BASE_URL = PROVIDER_TABLE_BY_ID["anthropic"].default_base_url
_DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
_UNCACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _mark_message_cache_breakpoint(message: dict[str, object], cache_control: dict[str, str]) -> bool:
    """Mark the last cache-eligible block in *message*, skipping thinking and empty text."""
    content = message.get("content")
    if not isinstance(content, list):
        return False
    for block in reversed(content):
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in _UNCACHEABLE_BLOCK_TYPES:
            continue
        if block_type == "text" and not block.get("text"):
            continue
        block["cache_control"] = dict(cache_control)
        return True
    return False


def _apply_cache_control(
    payload: dict[str, object],
    *,
    messages: list[dict[str, object]],
    tools: list[dict[str, object]],
    system: str | None,
    cache_control: dict[str, str],
) -> None:
    """Attach up to four prompt-cache breakpoints across tools, system, and multi-turn history."""
    if tools:
        tools[-1]["cache_control"] = dict(cache_control)
    if system:
        payload["system"] = [{"type": "text", "text": system, "cache_control": dict(cache_control)}]
    if len(messages) < 2:
        return
    tail_idx: int | None = None
    for idx in range(len(messages) - 1, -1, -1):
        if _mark_message_cache_breakpoint(messages[idx], cache_control):
            tail_idx = idx
            break
    if tail_idx is None or tail_idx == 0:
        return
    prior_start = min(tail_idx - 1, len(messages) - 3 if len(messages) >= 3 else len(messages) - 2)
    for idx in range(prior_start, -1, -1):
        if _mark_message_cache_breakpoint(messages[idx], cache_control):
            break


class AnthropicWireCodec:
    """Anthropic wire knowledge: usage fields, done tokens, base-URL rules."""

    DONE_REASONS: ClassVar[dict[str, ProviderDoneReason]] = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "stop": "stop",
        "tool_use": "tool_calls",
        "pause_turn": "pause_turn",
        "max_tokens": "length",
        "length": "length",
        "refusal": "content_filter",
        "error": "error",
        "model_context_window_exceeded": "error",
    }

    @staticmethod
    def normalize_base_url(base_url: str | None) -> str:
        value = strip_base_url(base_url, _DEFAULT_ANTHROPIC_BASE_URL)
        # The official SDK appends its own ``/v1`` path segment, so a configured
        # host must not carry one or the request path doubles the version.
        return re.sub(r"/v1$", "", value, flags=re.IGNORECASE) or _DEFAULT_ANTHROPIC_BASE_URL

    @staticmethod
    def usage(payload: Mapping[str, object]) -> ProviderTokenUsage | None:
        raw = payload.get("usage")
        if not isinstance(raw, Mapping):
            return None
        uncached_input = usage_int(raw.get("input_tokens"))
        output_tokens = usage_int(raw.get("output_tokens"))
        cache_read = usage_int(raw.get("cache_read_input_tokens"))
        cache_write = usage_int(raw.get("cache_creation_input_tokens"))
        # Anthropic's own ``input_tokens`` is uncached-only, so it is normalized here to
        # the inclusive prompt total every other wire already reports
        # (``ProviderTokenUsage.input_tokens``); ``cache_creation_input_tokens`` stays a
        # separate additive bucket.
        input_tokens = uncached_input + cache_read if uncached_input is not None and cache_read is not None else None
        return build_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            uncached_input_tokens=uncached_input,
        )

    @staticmethod
    def done_reason(value: object) -> ProviderDoneReason:
        return map_done_reason(value, AnthropicWireCodec.DONE_REASONS)


class AnthropicMessagesTransport:
    """HTTP transport for the Anthropic Messages API."""

    def __init__(
        self,
        *,
        base_url: str = _DEFAULT_ANTHROPIC_BASE_URL,
        api_key: str | None = None,
        version: str = _DEFAULT_ANTHROPIC_VERSION,
        beta_headers: tuple[str, ...] = (),
        auth_header: str | None = None,
        bearer_token: str | None = None,
        http_client: httpx2.Client | None = None,
    ) -> None:
        self.base_url = AnthropicWireCodec.normalize_base_url(base_url)
        self.api_key = api_key
        self.version = version.strip() or _DEFAULT_ANTHROPIC_VERSION
        self.beta_headers = tuple(dict.fromkeys(value.strip() for value in beta_headers if value.strip()))
        self.auth_header = auth_header
        self.bearer_token = bearer_token
        self.http_client = http_client
        self._client_lock = Lock()
        self._sdk_client: Anthropic | None = None

    def _default_headers(self) -> dict[str, str]:
        # ``Accept`` is deliberately left to the SDK (``application/json`` for
        # streaming too): the official client never sends
        # ``text/event-stream`` and the API selects SSE from the ``stream``
        # body field, so negotiation is body-driven.
        headers = {"anthropic-version": self.version}
        if self.beta_headers:
            headers["anthropic-beta"] = ",".join(self.beta_headers)
        # ``x-api-key`` carries the SDK's API-key header. It is dropped whenever
        # that header is not the credential this transport is configuring: for a
        # custom scheme because the configured header stays authoritative, and for
        # a keyless transport because the constructor placeholder must never reach
        # the wire. The SDK types this mapping as str -> str but honours its own
        # ``Omit`` sentinel, which both removes the header and satisfies its auth
        # check.
        omit_api_key = not self.api_key
        token = self.bearer_token or self.api_key
        if self.auth_header and token:
            headers[self.auth_header] = f"Bearer {token}" if self.auth_header.lower() == "authorization" else token
            # A ``x-api-key`` scheme is the SDK's own header, so the value written
            # above must survive instead of being dropped.
            omit_api_key = self.auth_header.lower() != "x-api-key"
        if omit_api_key:
            headers["x-api-key"] = cast(str, AnthropicAPIKeyOmit())
        return headers

    def close(self) -> None:
        with self._client_lock:
            client, self._sdk_client = self._sdk_client, None
        if client is not None and self.http_client is None:
            client.close()

    def _sdk(self) -> Anthropic:
        with self._client_lock:
            if self._sdk_client is None:
                # ``max_retries=0`` keeps retry policy owned by the runtime.
                self._sdk_client = Anthropic(
                    api_key=self.api_key or PLACEHOLDER_API_KEY,
                    base_url=self.base_url,
                    default_headers=self._default_headers(),
                    http_client=self.http_client,
                    max_retries=0,
                )
            return self._sdk_client

    @staticmethod
    def _api_error_payload(exc: AnthropicAPIError) -> dict[str, object]:
        payload: dict[str, object] = {}
        body = getattr(exc, "body", None)
        if isinstance(body, Mapping):
            payload.update(body)
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            payload["status_code"] = status_code
        headers = getattr(response, "headers", None)
        if isinstance(headers, Mapping):
            payload.setdefault("headers", dict(headers))
        if isinstance(exc, (AnthropicAPITimeoutError, AnthropicAPIConnectionError)):
            payload["network_failure"] = True
            payload["exception_type"] = type(exc).__name__
        payload.setdefault("message", str(exc))
        return payload

    def request(self, payload: dict[str, object], *, timeout_seconds: float) -> object:
        try:
            result = self._sdk().messages.create(**cast(Any, payload), timeout=timeout_seconds)
        except AnthropicAPIError as exc:
            raise TransportError(self._api_error_payload(exc)) from exc
        return result


__all__ = ["AnthropicMessagesTransport", "AnthropicWireCodec"]
