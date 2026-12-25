"""Wire-agnostic provider contracts shared by core, runtime, and plugins.

Providers consume neutral messages and tool definitions only. The core owns
context assembly and catalog metadata; opaque provider metadata travels as a
plain mapping, never as a catalog type.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from .json_values import decode_payload, own_json_object
from .services.common import (
    ContributionCacheScope as ContributionCacheScope,
)
from .services.common import (
    ProviderEffortLevel as ProviderEffortLevel,
)
from .services.common import (
    ProviderReasoningEffort as ProviderReasoningEffort,
)
from .services.common import (
    validate_reasoning_effort as validate_reasoning_effort,
)
from .tools import ToolCall, ToolDefinition

type ProviderStreamEventKind = Literal["delta", "tool_call_start", "tool_call_delta", "tool_call_end", "error", "done"]
type ProviderStreamChannel = Literal["text", "tool", "reasoning", "error"]
type ProviderCacheRetention = Literal["none", "short", "long"]
# Provider-native finish reasons are preserved at the adapter boundary.
# ``unknown`` means the upstream omitted or used an unrecognized reason.
type ProviderDoneReason = Literal[
    "stop",
    "tool_calls",
    "length",
    "content_filter",
    "function_call",
    "pause_turn",
    "cancelled",
    "error",
    "unknown",
    "completed",
]
type ProviderErrorKind = Literal[
    "missing_auth",
    "invalid_model",
    "not_configured",
    "rate_limit",
    "transient_failure",
    "context_limit",
    "payload_rejected",
    "cache_control_unsupported",
    "thinking_loop",
    "empty_output",
    "provider_error",
    "unsupported_feature",
    "stream_tool_feedback_shape",
    "cancelled",
]


@dataclass(frozen=True, slots=True)
class ImageAttachment:
    """One image attachment carried on neutral messages."""

    media_type: str
    data: str
    artifact_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.media_type, str) or not self.media_type:
            raise ValueError("media_type must be a non-empty string")
        if not isinstance(self.data, str) or not self.data:
            raise ValueError("data must be a non-empty string")
        if self.artifact_id is not None and not isinstance(self.artifact_id, str):
            raise ValueError("artifact_id must be a string if provided")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "media_type": self.media_type,
            "data": self.data,
        }
        if self.artifact_id is not None:
            payload["artifact_id"] = self.artifact_id
        return payload

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ImageAttachment:
        return decode_payload(ImageAttachment, payload, "image attachment")


@dataclass(frozen=True, slots=True)
class ProviderMessage:
    """One neutral conversation message handed to a provider adapter."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    is_error: bool = False
    reasoning: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    images: tuple[ImageAttachment, ...] = ()
    cache_scope: ContributionCacheScope | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tool_calls, tuple):
            object.__setattr__(self, "tool_calls", tuple(self.tool_calls))
        if not isinstance(self.metadata, Mapping):
            raise ValueError("message metadata must be a mapping")
        object.__setattr__(self, "metadata", own_json_object(self.metadata))
        if not isinstance(self.images, tuple):
            object.__setattr__(self, "images", tuple(self.images))
        for img in self.images:
            if not isinstance(img, ImageAttachment):
                raise ValueError(f"expected ImageAttachment, got {type(img).__name__}")
        if self.cache_scope is not None and self.cache_scope not in ("static", "dynamic"):
            raise ValueError("message cache_scope must be 'static', 'dynamic', or None")


@dataclass(frozen=True, slots=True)
class ProviderRetryNotice:
    """Structured notice emitted by a provider adapter immediately before a retry backoff wait."""

    attempt: int
    max_attempts: int
    delay_seconds: float
    error_kind: str
    message: str


@dataclass(frozen=True, slots=True)
class ProviderTurnRequest:
    messages: tuple[ProviderMessage, ...]
    available_tools: tuple[ToolDefinition, ...] = ()
    raw_model: str | None = None
    provider_name: str | None = None
    model_name: str | None = None
    reasoning_effort: ProviderReasoningEffort | None = None
    cache_retention: ProviderCacheRetention | None = None
    attempt: int = 0
    abort_signal: ProviderAbortSignal | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    max_output_tokens: int | None = None
    on_retry: Callable[[ProviderRetryNotice], None] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", own_json_object(self.metadata))
        if self.max_output_tokens is not None and (type(self.max_output_tokens) is not int or self.max_output_tokens <= 0):
            raise ValueError("max_output_tokens must be a positive integer or None")


@dataclass(frozen=True, slots=True)
class ProviderTokenUsage:
    # ``None`` means the provider did not report that metric; zero is an
    # observed zero. ``input_tokens`` is the *inclusive* prompt total: cache
    # reads are already inside it. Never add ``cache_read_tokens`` on top.
    input_tokens: int | None = None
    #: Total generated tokens, including reasoning; incomplete separate buckets remain unknown.
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    uncached_input_tokens: int | None = None
    #: USD computed once from catalog rates at report time (never repriced).
    cost_usd: float | None = None

    def __post_init__(self) -> None:
        for field_name, count in (
            ("input_tokens", self.input_tokens),
            ("output_tokens", self.output_tokens),
            ("cache_read_tokens", self.cache_read_tokens),
            ("cache_write_tokens", self.cache_write_tokens),
            ("uncached_input_tokens", self.uncached_input_tokens),
        ):
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError(f"{field_name} must be a non-negative integer or None")
        cost = self.cost_usd
        if cost is not None and (type(cost) not in (int, float) or cost < 0 or not math.isfinite(cost)):
            raise ValueError("cost_usd must be a finite non-negative number or None")

    def metadata_payload(self) -> dict[str, int | float | None]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cost_usd": self.cost_usd,
        }


@dataclass(frozen=True, slots=True)
class ProviderTurnResult:
    tool_calls: tuple[ToolCall, ...] = ()
    output: str | None = None
    usage: ProviderTokenUsage | None = None
    # Non-streaming reasoning content so non-streaming turns persist the same
    # reasoning part the streaming path aggregates.
    reasoning: str | None = None
    # Explicit terminal response for simple providers; native adapters use
    # ``unknown`` when the wire omitted its terminal marker. A terminal
    # ``tool_calls`` reason requires at least one call.
    done_reason: ProviderDoneReason = "completed"
    finish_reason_reported: bool = False
    metadata: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ModelContextLimits:
    """Provider-advertised context limits for one model; ``None`` is unknown, never zero.

    These are claims the provider's own catalog/discovery makes about the named
    model, read per dispatch. Consumers use them only to shrink projections and
    must treat every ``None`` as unknown (never infer tokens from bytes).
    """

    context_window: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        for name in ("context_window", "max_input_tokens", "max_output_tokens"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"model context limit {name} must be a positive integer or None")

    def as_payload(self) -> dict[str, object]:
        return {
            "context_window": self.context_window,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
        }


@runtime_checkable
class ProviderAbortSignal(Protocol):
    """Cancellation handle a run hands to providers and tools."""

    @property
    def cancelled(self) -> bool: ...

    @property
    def reason(self) -> str | None: ...

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None: ...


@runtime_checkable
class _WaitableAbortSignal(Protocol):
    def wait(self, timeout: float | None = None) -> bool: ...


@runtime_checkable
class _SubscribableAbortSignal(Protocol):
    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]: ...


_logger = logging.getLogger(__name__)


class AbortSignal:
    """Thread-safe concrete ``ProviderAbortSignal`` with event wait and one-shot callbacks."""

    __slots__ = ("_event", "_lock", "_reason", "_callbacks")

    def __init__(self, *, cancelled: bool = False, reason: str | None = None) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = reason if cancelled else None
        self._callbacks: list[Callable[[], None]] = []
        if cancelled:
            self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason if self._event.is_set() else None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        with self._lock:
            self._reason = reason if value else None
            firing: tuple[Callable[[], None], ...] = ()
            if value:
                self._event.set()
                firing = tuple(self._callbacks)
                self._callbacks.clear()
            else:
                self._event.clear()
        for callback in firing:
            self._fire_callback(callback)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until cancelled or ``timeout`` seconds elapse; return True when cancelled."""
        return self._event.wait(timeout)

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a one-shot cancellation callback and return an idempotent unregister handle."""
        with self._lock:
            already = self._event.is_set()
            if not already:
                self._callbacks.append(callback)

        def _unregister() -> None:
            with self._lock:
                with suppress(ValueError):
                    self._callbacks.remove(callback)

        if already:
            self._fire_callback(callback)
        return _unregister

    @staticmethod
    def _fire_callback(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:
            _logger.exception("abort signal callback failed")


def wait_for_abort(signal: ProviderAbortSignal | None, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for ``signal`` to become cancelled."""
    if signal is None:
        if timeout > 0:
            time.sleep(timeout)
        return False
    if signal.cancelled:
        return True
    if isinstance(signal, _WaitableAbortSignal):
        return signal.wait(max(0.0, timeout))
    if timeout <= 0:
        return signal.cancelled
    deadline = time.monotonic() + timeout
    while not signal.cancelled:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return signal.cancelled
        time.sleep(min(0.05, remaining))
    return True


def subscribe_abort(signal: ProviderAbortSignal | None, callback: Callable[[], None]) -> Callable[[], None]:
    """Attach a one-shot callback to ``signal`` when supported; return an unregister handle."""
    if signal is None:
        return lambda: None
    if isinstance(signal, _SubscribableAbortSignal):
        return signal.on_cancel(callback)
    if signal.cancelled:
        callback()
    return lambda: None


@dataclass(frozen=True, slots=True)
class ProviderStreamEvent:
    kind: ProviderStreamEventKind
    channel: ProviderStreamChannel = "text"
    text: str | None = None
    metadata: dict[str, object] | None = None
    error: str | None = None
    error_kind: ProviderErrorKind | None = None
    done_reason: ProviderDoneReason | None = None
    usage: ProviderTokenUsage | None = None
    # Every call has a stable ordinal. Only tool_call_end supplies the complete
    # name, identity and parsed arguments used for execution.
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str | None = None
    tool_call_ordinal: int | None = None
    fragment_ordinal: int | None = None
    parsed_arguments: dict[str, object] | None = None
    retryable: bool | None = None
    retry_after: float | None = None


@dataclass(slots=True, eq=False)
class ProviderExecutionError(ValueError):
    kind: ProviderErrorKind
    provider_name: str
    model_name: str
    message: str
    # ``None`` means the adapter did not make a retry decision. Explicit False
    # is a provider veto that must not be overridden by kind defaults.
    retryable: bool | None = None
    retry_after: float | None = None
    details: dict[str, object] | None = None

    def __str__(self) -> str:
        status: int | None = None
        if isinstance(self.details, Mapping):
            for key in ("status_code", "status"):
                raw = self.details.get(key)
                if type(raw) is int:
                    status = raw
                    break
        tag = f"{self.kind}, HTTP {status}" if status is not None else self.kind
        prefix = f"{self.provider_name} ({tag})" if self.provider_name else tag
        return f"{prefix}: {self.message}" if self.message else prefix


@runtime_checkable
class TurnProvider(Protocol):
    @property
    def name(self) -> str: ...

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult: ...


@runtime_checkable
class StreamableTurnProvider(TurnProvider, Protocol):
    """A turn provider that can also answer the same turn as an event stream."""

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]: ...


@runtime_checkable
class ModelLimitsProvider(Protocol):
    """A turn provider that advertises per-model context limits.

    Separate from ``TurnProvider`` so existing providers keep working: the core
    probes with ``isinstance`` and treats a missing probe as unknown limits.
    ``None`` means the model is absent or its limits are unadvertised.
    """

    def model_limits(self, model_name: str) -> ModelContextLimits | None: ...
