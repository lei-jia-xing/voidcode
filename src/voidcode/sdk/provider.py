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
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol, runtime_checkable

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

type ProviderDeltaChannel = Literal["text", "reasoning"]
type ProviderCacheRetention = Literal["none", "short", "long"]
type ProviderConfigurationMode = Literal["workspace", "independent"]
"""Whether an admitted provider needs a root providers entry or manages itself.

Independent providers still implement any actual authentication needed by their
own adapter. This does not waive the Core's tool policy, or native credentials.
"""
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
_DONE_REASONS = frozenset(
    {"stop", "tool_calls", "length", "content_filter", "function_call", "pause_turn", "cancelled", "error", "unknown", "completed"}
)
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
    metadata: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tool_calls, tuple):
            object.__setattr__(self, "tool_calls", tuple(self.tool_calls))
        if any(not isinstance(call, ToolCall) for call in self.tool_calls):
            raise ValueError("provider result tool_calls must contain ToolCall values")
        for call in self.tool_calls:
            if not isinstance(call.tool_name, str):
                raise ValueError("provider result tool call name must be text")
            if call.tool_call_id is not None and not isinstance(call.tool_call_id, str):
                raise ValueError("provider result tool call id must be text or None")
        if self.output is not None and not isinstance(self.output, str):
            raise ValueError("provider result output must be text or None")
        if self.reasoning is not None and not isinstance(self.reasoning, str):
            raise ValueError("provider result reasoning must be text or None")
        if self.usage is not None and not isinstance(self.usage, ProviderTokenUsage):
            raise ValueError("provider result usage must be ProviderTokenUsage or None")
        _validate_done(self.done_reason, self.finish_reason_reported)
        if self.metadata is not None:
            object.__setattr__(self, "metadata", _owned_metadata(self.metadata))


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


def _owned_metadata(metadata: Mapping[str, object]) -> Mapping[str, object]:
    if not isinstance(metadata, Mapping):
        raise ValueError("provider metadata must be a JSON object")
    return own_json_object(metadata)


def _validate_done(reason: ProviderDoneReason, reported: bool) -> None:
    if not isinstance(reason, str) or reason not in _DONE_REASONS:
        raise ValueError("provider done_reason is not a recognized terminal reason")
    if type(reported) is not bool:
        raise ValueError("provider finish_reason_reported must be a boolean")


def _validate_tool_event(ordinal: int, *, tool_call_id: str | None = None, tool_name: str | None = None) -> None:
    if type(ordinal) is not int or ordinal < 0:
        raise ValueError("provider stream requires a non-negative tool call ordinal")
    if tool_call_id is not None and (not isinstance(tool_call_id, str) or not tool_call_id):
        raise ValueError("provider stream tool call id was malformed")
    if tool_name is not None and (not isinstance(tool_name, str) or not tool_name):
        raise ValueError("provider stream tool call name was malformed")


@dataclass(frozen=True, slots=True)
class ProviderDelta:
    """An observational text or reasoning fragment, never executable work."""

    kind: ClassVar[Literal["delta"]] = "delta"
    text: str
    channel: ProviderDeltaChannel = "text"
    metadata: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        if self.channel not in ("text", "reasoning") or not isinstance(self.text, str):
            raise ValueError("provider stream delta requires text on the text or reasoning channel")
        if self.metadata is not None:
            object.__setattr__(self, "metadata", _owned_metadata(self.metadata))


@dataclass(frozen=True, slots=True)
class ProviderToolCallStarted:
    """An in-flight tool call; native identity/name may not have arrived yet."""

    kind: ClassVar[Literal["tool_call_start"]] = "tool_call_start"
    ordinal: int
    tool_call_id: str | None = None
    tool_name: str | None = None

    def __post_init__(self) -> None:
        _validate_tool_event(self.ordinal, tool_call_id=self.tool_call_id, tool_name=self.tool_name)


@dataclass(frozen=True, slots=True)
class ProviderToolCallDelta:
    """An observational argument fragment; only the completed call can execute."""

    kind: ClassVar[Literal["tool_call_delta"]] = "tool_call_delta"
    ordinal: int
    arguments_delta: str
    fragment_ordinal: int | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None

    def __post_init__(self) -> None:
        _validate_tool_event(self.ordinal, tool_call_id=self.tool_call_id, tool_name=self.tool_name)
        if not isinstance(self.arguments_delta, str):
            raise ValueError("provider stream tool call arguments fragment must be text")
        if self.fragment_ordinal is not None and (type(self.fragment_ordinal) is not int or self.fragment_ordinal < 0):
            raise ValueError("provider stream tool call fragment ordinal must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class ProviderToolCallCompleted:
    """The authoritative parsed native call, identified by a stable ordinal."""

    kind: ClassVar[Literal["tool_call_end"]] = "tool_call_end"
    ordinal: int
    call: ToolCall

    def __post_init__(self) -> None:
        if not isinstance(self.call, ToolCall) or not self.call.tool_name or not self.call.tool_call_id:
            raise ValueError("provider stream ended with an incomplete tool call")
        _validate_tool_event(self.ordinal, tool_call_id=self.call.tool_call_id, tool_name=self.call.tool_name)


@dataclass(frozen=True, slots=True)
class ProviderDone:
    """The single terminal stream receipt, separate from observational deltas.

    A stream failure is raised as ProviderExecutionError, never another done event.
    """

    kind: ClassVar[Literal["done"]] = "done"
    done_reason: ProviderDoneReason = "completed"
    usage: ProviderTokenUsage | None = None
    finish_reason_reported: bool = False
    metadata: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        _validate_done(self.done_reason, self.finish_reason_reported)
        if self.usage is not None and not isinstance(self.usage, ProviderTokenUsage):
            raise ValueError("provider stream usage must be ProviderTokenUsage or None")
        if self.metadata is not None:
            object.__setattr__(self, "metadata", _owned_metadata(self.metadata))


type ProviderStreamEvent = ProviderDelta | ProviderToolCallStarted | ProviderToolCallDelta | ProviderToolCallCompleted | ProviderDone


def provider_event_has_output(event: ProviderStreamEvent) -> bool:
    """The first-byte boundary shared by observers and retry policy."""
    if isinstance(event, ProviderDelta):
        return bool(event.text)
    if isinstance(event, ProviderToolCallDelta):
        return bool(event.arguments_delta)
    return isinstance(event, ProviderToolCallCompleted)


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


def provider_result_issue(result: ProviderTurnResult) -> str | None:
    """Check settlement invariants without changing durable historical decoding.

    A structurally valid but contradictory model turn can still be retained as
    failed-turn evidence by the Core. A standalone provider author can call
    the same pure check before returning a result.
    """
    if any(not call.tool_name for call in result.tool_calls):
        return "provider returned a tool call with no name"
    ids = [call.tool_call_id for call in result.tool_calls]
    if any(not identity for identity in ids) or len(ids) != len(set(ids)):
        return "provider returned missing/duplicate native call identities"
    if result.done_reason not in {"stop", "tool_calls", "completed", "pause_turn"}:
        return f"provider did not complete its turn: {result.done_reason}"
    if result.done_reason == "tool_calls" and not result.tool_calls:
        return "provider indicated tool calls but returned none"
    return None


def collect_provider_stream(
    events: Iterable[ProviderStreamEvent],
    *,
    provider_name: str,
    model_name: str,
    on_output: Callable[[ProviderStreamEvent], None] | None = None,
) -> ProviderTurnResult:
    """Collect one stream into a neutral result; no state, retry, or tool execution.

    Only complete calls are collected. A producer must supply exactly one
    terminal receipt, or raise ProviderExecutionError. Call provider_result_issue
    to check semantic terminal consistency before settlement.
    """

    def malformed(message: str, *, retryable: bool = False) -> ProviderExecutionError:
        return ProviderExecutionError(kind="provider_error", provider_name=provider_name, model_name=model_name, message=message, retryable=retryable)

    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    calls: dict[int, ToolCall] = {}
    pending: set[int] = set()
    terminal: ProviderDone | None = None
    bytes_flowed = False
    for event in events:
        if terminal is not None:
            raise malformed("provider stream continued after its terminal event")
        if isinstance(event, ProviderDelta):
            parts = reasoning_parts if event.channel == "reasoning" else text_parts
            parts.append(event.text)
        elif isinstance(event, (ProviderToolCallStarted, ProviderToolCallDelta)):
            if event.ordinal in calls:
                raise malformed("provider stream continued a completed tool call")
            pending.add(event.ordinal)
        elif isinstance(event, ProviderToolCallCompleted):
            if event.ordinal in calls:
                raise malformed("provider stream continued a completed tool call")
            calls[event.ordinal] = event.call
            pending.discard(event.ordinal)
        elif isinstance(event, ProviderDone):
            terminal = event
        else:
            raise malformed("unknown provider stream event")
        if provider_event_has_output(event):
            bytes_flowed = True
            if on_output is not None:
                on_output(event)
    if terminal is None:
        raise malformed("provider stream ended without a terminal event", retryable=not bytes_flowed)
    if pending:
        raise malformed("provider stream ended with an incomplete tool call")
    return ProviderTurnResult(
        tool_calls=tuple(calls[index] for index in sorted(calls)),
        output="".join(text_parts),
        reasoning="".join(reasoning_parts) or None,
        usage=terminal.usage,
        done_reason=terminal.done_reason,
        finish_reason_reported=terminal.finish_reason_reported,
        metadata=terminal.metadata,
    )


@runtime_checkable
class TurnProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def configuration_mode(self) -> ProviderConfigurationMode: ...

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
