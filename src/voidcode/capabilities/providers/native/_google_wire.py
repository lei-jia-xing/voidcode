"""Google wire usage, finish reasons, and provider trace payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from voidcode.sdk.provider import ProviderDoneReason, ProviderTokenUsage, ProviderTurnRequest

from ._wire_common import build_usage, map_done_reason, usage_int


class GoogleWireCodec:
    """Google wire knowledge: usage attributes, finish tokens, reported checks."""

    DONE_REASONS: ClassVar[dict[str, ProviderDoneReason]] = {
        "stop": "stop",
        "end_turn": "stop",
        "max_tokens": "length",
        "length": "length",
        "safety": "content_filter",
        "recitation": "content_filter",
        "blocklist": "content_filter",
        "prohibited_content": "content_filter",
        "spii": "content_filter",
        "other": "content_filter",
        "malformed_function_call": "error",
        "unexpected_tool_call": "error",
        "no_image": "error",
    }

    @staticmethod
    def usage(response: object) -> ProviderTokenUsage | None:
        usage = getattr(response, "usage_metadata", None)
        if usage is None:
            return None
        input_tokens = usage_int(getattr(usage, "prompt_token_count", None))
        candidates = usage_int(getattr(usage, "candidates_token_count", None))
        thoughts = usage_int(getattr(usage, "thoughts_token_count", None))
        # Google reports thinking separately; an incomplete output total stays unknown.
        output_tokens = candidates + thoughts if candidates is not None and thoughts is not None else None
        cache_read = usage_int(getattr(usage, "cached_content_token_count", None))
        # ``prompt_token_count`` is the inclusive prompt total (``cached_content_token_count``
        # is a component of it), so it is stored as-is and the uncached bucket is the
        # remainder: without it every Google turn would price its input at zero (the
        # provider reports no separate uncached count).
        uncached = input_tokens - cache_read if input_tokens is not None and cache_read is not None and cache_read <= input_tokens else None
        return build_usage(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=cache_read, uncached_input_tokens=uncached)

    @staticmethod
    def done_reason(value: object) -> ProviderDoneReason:
        return map_done_reason(str(getattr(value, "name", value)).split(".")[-1], GoogleWireCodec.DONE_REASONS)

    @staticmethod
    def finish_reason_reported(value: object) -> bool:
        raw = getattr(value, "name", value)
        token = str(raw).split(".")[-1].strip().upper()
        return value is not None and bool(token) and token not in {"0", "FINISH_REASON_UNSPECIFIED"}


def _google_trace_json(value: object) -> object:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json", exclude_none=True)
    if isinstance(value, list):
        return [_google_trace_json(item) for item in value]
    if isinstance(value, tuple):
        return [_google_trace_json(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _google_trace_json(v) for k, v in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _google_trace_request(
    *,
    model_name: str,
    system: str | None,
    contents: list[dict[str, object]],
    config: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": model_name,
        "contents": _google_trace_json(contents),
    }
    if system is not None:
        payload["system_instruction"] = system
    payload["config"] = _google_trace_json(config)
    return payload


def _google_trace_response(response: object) -> object:
    dump = getattr(response, "model_dump", None)
    if callable(dump):
        return dump(mode="json", exclude_none=True)
    return {"native_response": True}


def _google_trace_metadata(*, request: ProviderTurnRequest, provider_name: str, stream: bool) -> dict[str, object]:
    raw_sid = request.metadata.get("session_id")
    return {
        "session_id": raw_sid if isinstance(raw_sid, str) and raw_sid else None,
        "provider": provider_name,
        "model": request.model_name,
        "attempt": request.attempt,
        "stream": stream,
        "transport": "google_genai",
    }


__all__ = ["GoogleWireCodec"]
