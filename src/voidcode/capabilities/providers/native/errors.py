from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any

from voidcode.sdk.provider import ProviderErrorKind, ProviderExecutionError

from ._wire_common import ProviderErrorSource

# Class-path wrapper emitted by higher-level SDK shims, e.g. `openai.AuthenticationError: ...`.
_CLASS_PATH_WRAPPER_PREFIX = re.compile(
    r"^(?:openai|anthropic)(?:\.[A-Za-z0-9_]+)*(?:Error)?\s*:\s*",
    re.IGNORECASE,
)
# Wrapper the official SDKs build for non-2xx responses: `Error code: <status> - <body>`
# (see openai/anthropic `_base_client.py`). The body is the parsed response payload.
_SDK_ERROR_WRAPPER_PREFIX = re.compile(r"^Error code:\s*\d+", re.IGNORECASE)


def _message_from_container(value: object) -> str | None:
    """Provider message text nested in a decoded error payload (`message` or `error.message`)."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        mapping = value
        direct = mapping.get("message")
        if isinstance(direct, str) and direct.strip():
            return direct
        return _message_from_container(mapping.get("error"))
    return None


def _sdk_error_wrapper_body(value: str) -> str | None:
    """Provider text inside an SDK `Error code: <status> - <body>` wrapper, without the wrapper."""
    text = value.strip()
    match = _SDK_ERROR_WRAPPER_PREFIX.match(text)
    if match is None:
        return None
    remainder = text[match.end() :].strip()
    if not remainder.startswith("-"):
        return None
    body = remainder[1:].strip()
    if not body:
        return None
    try:
        decoded = json.loads(body)
    except ValueError:
        return body
    return _message_from_container(decoded) or body


def _nested_error_message(payload: dict[str, Any]) -> str | None:
    return _message_from_container(payload.get("error"))


def _strip_provider_error_wrapper(value: str) -> str:
    stripped = _CLASS_PATH_WRAPPER_PREFIX.sub("", value.strip())
    unwrapped = _sdk_error_wrapper_body(stripped)
    return stripped if unwrapped is None else unwrapped


@dataclass(frozen=True, slots=True)
class ParsedProviderError:
    kind: ProviderErrorKind
    message: str
    details: dict[str, object]
    #: ``None`` means the kind does not decide it: ``rate_limit`` is a usage/limit
    #: answer whose lane the runtime's own policy owns.
    retryable: bool | None
    retry_after: float | None
    guidance: str


_CONTEXT_OVERFLOW_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_window_exceeded",
        "model_context_window_exceeded",
        "context_overflow",
    }
)

_CONTEXT_OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"prompt is too long", re.IGNORECASE),
    re.compile(r"input is too long for requested model", re.IGNORECASE),
    re.compile(r"exceeds the context window", re.IGNORECASE),
    re.compile(r"input token count.*exceeds the maximum", re.IGNORECASE),
    re.compile(r"maximum prompt length is \d+", re.IGNORECASE),
    re.compile(r"reduce the length of the messages", re.IGNORECASE),
    re.compile(r"maximum context length is \d+ tokens", re.IGNORECASE),
    re.compile(r"exceeds the available context size", re.IGNORECASE),
    re.compile(r"requested tokens?.*exceed.*context (?:window|length|size)", re.IGNORECASE),
    re.compile(r"context (?:window|length|size).*(?:exceeded|overflow|too small)", re.IGNORECASE),
    re.compile(r"(?:prompt|input).*(?:too long|too large).*(?:context|n_ctx)", re.IGNORECASE),
    re.compile(r"requested tokens?.*(?:exceeds?|greater than).*(?:n_ctx|context)", re.IGNORECASE),
    re.compile(r"greater than the context length", re.IGNORECASE),
    re.compile(r"context window exceeds limit", re.IGNORECASE),
    re.compile(r"exceeded model token limit", re.IGNORECASE),
    re.compile(r"context[_ ]length[_ ]exceeded", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"token limit exceeded", re.IGNORECASE),
    re.compile(r"request_too_large[^\n]*\btokens?\b|\btokens?\b[^\n]*request_too_large", re.IGNORECASE),
    re.compile(r"model_context_window_exceeded", re.IGNORECASE),
    re.compile(r"prompt filled the context window", re.IGNORECASE),
    re.compile(r"exceeds the limit of \d+ tokens?\b", re.IGNORECASE),
    re.compile(r"chat history exceeds the \d+-message limit", re.IGNORECASE),
)

_PAYLOAD_REJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b413\s*(?:status code\s*)?\(no body\)", re.IGNORECASE),
    re.compile(r"\b413\b[^.\n]{0,120}\b(?:request|payload|entity|body)\b[^.\n]{0,60}\b(?:exceed|too large|limit)", re.IGNORECASE),
    re.compile(r"request_too_large", re.IGNORECASE),
    re.compile(r"(?:payload|entity) too large", re.IGNORECASE),
    re.compile(r"request exceeds the maximum (?:size|number of bytes)", re.IGNORECASE),
    re.compile(r"\bmessage size \(\d+ bytes\) exceeds [\d.]+\s*MB limit", re.IGNORECASE),
)

_CACHE_CONTROL_FIELD = re.compile(r"\bcache_control\b", re.IGNORECASE)
_CACHE_CONTROL_EMPTY_TEXT = re.compile(
    r"empty text block|text content block.*non-(?:empty|whitespace)|text.{0,40}must (?:be non-empty|not be empty)",
    re.IGNORECASE,
)
_CACHE_CONTROL_REJECTION = re.compile(
    r"\bunexpected\b|\bunrecognized\b|\bnot permitted\b|\bnot allowed\b|\bnot recognized\b"
    r"|\bnot supported\b|\bunsupported\b|\binvalid[_ ]field\b|\bextra (?:inputs?|fields?)\b"
    r"|\b(?:un(?:known|permitted|supported|recognized|expected)|invalid|bad|"
    r"not (?:an? )?(?:known|valid|accepted|supported|permitted|allowed|recognized))[_ -]"
    r"(?:field|name|param(?:eter)?|argument|key|propert(?:y|ies)|attribute|member|option|input)s?\b",
    re.IGNORECASE,
)
_EMPTY_OUTPUT_PATTERN = re.compile(r"\bthought-only response without final output\b", re.IGNORECASE)
_THINKING_LOOP_PATTERN = re.compile(r"\bthinking[-_ ]loop\b", re.IGNORECASE)
_TRANSIENT_ERROR_CODES = frozenset({"overloaded_error", "server_error"})
_TRANSIENT_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\boverloaded_error\b", re.IGNORECASE),
    re.compile(r"\bstream\s+(?:was\s+)?interrupted\b", re.IGNORECASE),
    re.compile(r"\bconnection\s+reset\b", re.IGNORECASE),
    re.compile(r"\bserver_error\b", re.IGNORECASE),
)


def _retryable_for_kind(kind: ProviderErrorKind) -> bool | None:
    if kind == "context_limit":
        # Classification alone does not decide context recovery.
        return None
    if kind in {
        "missing_auth",
        "invalid_model",
        "not_configured",
        "provider_error",
        "unsupported_feature",
        "stream_tool_feedback_shape",
        "payload_rejected",
        "cache_control_unsupported",
        "cancelled",
    }:
        return False
    if kind == "rate_limit":
        # Rate-limit classification alone does not authorize an immediate retry.
        return None
    return True


def guidance_for_provider_error_kind(kind: ProviderErrorKind) -> str:
    """Guidance for a provider-error kind token, generic for one nothing recognizes."""
    if kind == "missing_auth":
        return "Configure the provider API key or auth method, then retry."
    if kind == "invalid_model":
        return "Check the configured provider/model name and model access permissions."
    if kind == "not_configured":
        return "Set providers.<name>.base_url (and the provider API key) before using this provider."
    if kind == "rate_limit":
        return "Retry later or reduce request volume."
    if kind == "context_limit":
        return "Reduce prompt/tool-result context or switch to a model with a larger context window."
    if kind == "payload_rejected":
        return "Reduce raw attachment/media byte size; token compaction alone cannot shrink byte-capped payloads."
    if kind == "cache_control_unsupported":
        return "Disable prompt caching (`cache_retention = 'none'`) for endpoints that reject `cache_control`."
    if kind == "thinking_loop":
        return "Retry the turn or reduce reasoning effort to avoid repetitive reasoning output."
    if kind == "empty_output":
        return "Retry the turn or raise output token budget so the model can finish after reasoning."
    if kind == "provider_error":
        return "Inspect the structured provider error details or adjust the configured provider/model."
    if kind == "unsupported_feature":
        return "Disable the unsupported provider feature or choose a model/provider that supports it."
    if kind == "stream_tool_feedback_shape":
        return "Report this provider stream/tool-call shape; VoidCode could not normalize it safely."
    if kind == "cancelled":
        return "The request was cancelled; rerun when ready."
    return "Inspect the provider error details."


def _classify_api_error_kind(*, status_code: int | None, code: str | None, message: str = "") -> ProviderErrorKind:
    normalized_code = None if code is None else code.lower()
    if normalized_code in _CONTEXT_OVERFLOW_CODES or any(p.search(message) for p in _CONTEXT_OVERFLOW_PATTERNS):
        return "context_limit"
    if status_code == 413 or any(p.search(message) for p in _PAYLOAD_REJECTION_PATTERNS):
        return "payload_rejected"
    if (
        (status_code in {None, 400})
        and _CACHE_CONTROL_FIELD.search(message)
        and not _CACHE_CONTROL_EMPTY_TEXT.search(message)
        and _CACHE_CONTROL_REJECTION.search(message)
    ):
        return "cache_control_unsupported"
    if normalized_code == "thinking_loop" or _THINKING_LOOP_PATTERN.search(message):
        return "thinking_loop"
    if normalized_code == "empty_output" or _EMPTY_OUTPUT_PATTERN.search(message):
        return "empty_output"
    if normalized_code in {"rate_limit", "rate_limit_exceeded"} or status_code == 429:
        return "rate_limit"
    if normalized_code == "missing_api_key":
        return "missing_auth"
    if normalized_code in {"invalid_model", "model_not_found"}:
        return "invalid_model"
    return "provider_error"


def _extract_should_retry(payload: dict[str, Any]) -> bool | None:
    headers = payload.get("headers")
    if isinstance(headers, dict):
        for key, raw in headers.items():
            if str(key).lower() == "x-should-retry" and isinstance(raw, str):
                verdict = raw.strip().lower()
                if verdict == "true":
                    return True
                if verdict == "false":
                    return False
    return None


def _is_terminal_client_status(status_code: int | None) -> bool:
    """Whether a status is a permanent client error: 4xx except 408 and 429."""
    return status_code is not None and 400 <= status_code < 500 and status_code not in {408, 429}


def _extract_error_type(payload: dict[str, Any]) -> str | None:
    error_obj = payload.get("error")
    if isinstance(error_obj, dict):
        nested_type = error_obj.get("type")
        if isinstance(nested_type, str) and nested_type.strip():
            return nested_type
    return None


def _is_transient_stream_error(*, code: str | None, error_type: str | None, message: str) -> bool:
    if code is not None and code.strip().lower() in _TRANSIENT_ERROR_CODES:
        return True
    if error_type is not None and error_type.strip().lower() in _TRANSIENT_ERROR_CODES:
        return True
    return any(p.search(message) for p in _TRANSIENT_ERROR_PATTERNS)


def parse_provider_error(payload: dict[str, Any], *, source: ProviderErrorSource = "api") -> ParsedProviderError:
    message = _extract_error_message(payload) or f"provider {source} error"
    status_code = _extract_status_code(payload)
    code = _extract_error_code(payload)
    error_type = _extract_error_type(payload)
    kind = _classify_api_error_kind(status_code=status_code, code=code, message=message)
    retryable = _retryable_for_kind(kind)
    if payload.get("network_failure") is True:
        # SDK-recognized connection/time-out classes opt into retry without
        # relabeling the causal provider error as a generic transient failure.
        retryable = True
    elif status_code == 408 or (status_code is not None and status_code >= 500):
        # These statuses authorize retry policy; they do not classify the cause as transient.
        retryable = True
    elif _is_terminal_client_status(status_code):
        retryable = False
    elif status_code is None and kind == "provider_error" and _is_transient_stream_error(code=code, error_type=error_type, message=message):
        # In-band HTTP 200 SSE errors carry no HTTP status; retry only known transient tokens/phrases.
        retryable = True
    should_retry_verdict = _extract_should_retry(payload)
    if should_retry_verdict is not None and kind not in {"cancelled", "payload_rejected"}:
        retryable = should_retry_verdict
    details = dict(payload)
    guidance = guidance_for_provider_error_kind(kind)
    retry_after = _extract_retry_after(payload)
    details.update(
        {
            "source": source,
            "status_code": status_code,
            "error_code": code,
            "guidance": guidance,
        }
    )
    if should_retry_verdict is not None:
        details["x_should_retry"] = should_retry_verdict
    return ParsedProviderError(
        kind=kind,
        message=_strip_provider_error_wrapper(message),
        details=details,
        retryable=retryable,
        retry_after=retry_after,
        guidance=guidance,
    )


def _extract_error_message(payload: dict[str, Any]) -> str | None:
    direct = payload.get("message")
    if isinstance(direct, str) and direct.strip():
        if _SDK_ERROR_WRAPPER_PREFIX.match(direct.strip()) is None:
            return direct
        # The SDK synthesised `Error code: <status> - <body>`; prefer the provider's own text.
        return _nested_error_message(payload) or _sdk_error_wrapper_body(direct) or direct
    return _nested_error_message(payload)


def _extract_error_code(payload: dict[str, Any]) -> str | None:
    code = payload.get("code")
    if isinstance(code, str) and code.strip():
        return code
    error_obj = payload.get("error")
    if isinstance(error_obj, dict):
        error_payload = dict(error_obj)
        nested_code = error_payload.get("code")
        if isinstance(nested_code, str) and nested_code.strip():
            return nested_code
    return None


def _extract_status_code(payload: dict[str, Any]) -> int | None:
    raw_status = payload.get("status_code")
    if isinstance(raw_status, int):
        return raw_status
    if isinstance(raw_status, str) and raw_status.isdigit():
        return int(raw_status)
    return None


#: The header names OMP reads for a retry hint; the longest parsed value wins
#: (``packages/ai/src/utils/retry-after.ts``).
_RETRY_AFTER_HEADERS = frozenset({"retry-after-ms", "retry-after", "x-ratelimit-reset-ms", "x-ratelimit-reset"})
_RESET_HEADERS = frozenset({"x-ratelimit-reset-ms", "x-ratelimit-reset"})
_MS_PER_SECOND = 1000.0
_EPOCH_MS_FLOOR = 1_000_000_000_000.0
_EPOCH_SECONDS_FLOOR = 1_000_000_000.0


def _retry_after_from_value(raw: object) -> float | None:
    """Seconds from one raw hint (a number, a numeric string, or an HTTP date)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return float(raw)
    if not isinstance(raw, str):
        return None
    try:
        return float(raw)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(raw)
        except TypeError, ValueError, OverflowError:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return (retry_at - datetime.now(UTC)).total_seconds()


def _reset_header_seconds(raw: object, *, milliseconds: bool) -> float | None:
    """An ``x-ratelimit-reset*`` counter, read the way OMP reads it
    (``utils/retry-after.ts``): a delta unless the number is large enough to
    be an absolute epoch (milliseconds first, then seconds). A counter that has
    already elapsed is not a hint; only ``retry-after``'s own zero is a retry-now
    signal.
    """
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    now = datetime.now(UTC).timestamp()
    if value <= 0:
        return None
    if value > _EPOCH_MS_FLOOR:
        delta = value / _MS_PER_SECOND - now
    elif value > _EPOCH_SECONDS_FLOOR:
        delta = value - now
    else:
        delta = value / _MS_PER_SECOND if milliseconds else value
    return delta if delta > 0 else None


def _retry_after_from_header(header: str, raw: object) -> float | None:
    """Seconds from one header value, in the unit its own name declares."""
    if header in _RESET_HEADERS:
        return _reset_header_seconds(raw, milliseconds=header.endswith("-ms"))
    value = _retry_after_from_value(raw)
    if value is None:
        return None
    if header == "retry-after-ms":
        # The millisecond header is a plain positive delta: OMP's
        # ``parseRetryAfterMsHeader`` drops anything <= 0 (``utils/retry-after.ts``).
        return value / _MS_PER_SECOND if value > 0 else None
    return value


def _extract_retry_after(payload: dict[str, Any]) -> float | None:
    """Longest valid structured retry hint, capped at one hour."""
    candidates: list[float] = []
    for key in ("retry_after", "retry-after"):
        direct = _retry_after_from_value(payload.get(key))
        if direct is not None:
            candidates.append(direct)
    headers = payload.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            header = str(key).lower()
            if header not in _RETRY_AFTER_HEADERS:
                continue
            parsed = _retry_after_from_header(header, value)
            if parsed is not None:
                candidates.append(parsed)
    candidates = [value for value in candidates if isfinite(value) and value >= 0]
    if not candidates:
        return None
    return min(max(candidates), 3600.0)


def provider_execution_error_from_payload(
    *,
    provider_name: str,
    model_name: str,
    payload: dict[str, Any],
    source: ProviderErrorSource = "api",
) -> ProviderExecutionError:
    parsed = parse_provider_error(payload, source=source)
    return ProviderExecutionError(
        kind=parsed.kind,
        provider_name=provider_name,
        model_name=model_name,
        message=parsed.message,
        retryable=parsed.retryable,
        retry_after=parsed.retry_after,
        details=parsed.details,
    )
