"""Provider-layer transport retries with ``x-should-retry`` support, backoff, and cancellation."""

from __future__ import annotations

import math
import random
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace

from voidcode.sdk.provider import (
    ModelContextLimits,
    ModelLimitsProvider,
    ProviderAbortSignal,
    ProviderExecutionError,
    ProviderRetryNotice,
    ProviderStreamEvent,
    ProviderTurnRequest,
    ProviderTurnResult,
    StreamableTurnProvider,
    TurnProvider,
)

RetryNotice = ProviderRetryNotice

#: Total provider calls per turn (the first call plus this many minus one retries).
MAX_ATTEMPTS: int = 4
#: Backoff when the failure carries no structured wait: equal jitter [cap/2, cap] for 1s, 2s, 4s…
_BACKOFF_BASE_SECONDS: float = 1.0
_BACKOFF_CAP_SECONDS: float = 30.0
#: A structured ``retry_after`` above this refuses the retry instead of stalling the run.
MAX_RETRY_AFTER_SECONDS: float = 300.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Resolved retry policy for a single provider."""

    max_attempts: int = MAX_ATTEMPTS
    backoff_base_seconds: float = _BACKOFF_BASE_SECONDS
    backoff_cap_seconds: float = _BACKOFF_CAP_SECONDS
    max_retry_after_seconds: float = MAX_RETRY_AFTER_SECONDS

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise ValueError("max_attempts must be an integer >= 1")
        for name, value in (
            ("backoff_base_seconds", self.backoff_base_seconds),
            ("backoff_cap_seconds", self.backoff_cap_seconds),
            ("max_retry_after_seconds", self.max_retry_after_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number >= 0")


DEFAULT_RETRY_POLICY = RetryPolicy()


def _should_retry_header_verdict(details: Mapping[str, object] | None) -> bool | None:
    """Return an explicit ``x-should-retry`` verdict from error details if present."""
    if not isinstance(details, Mapping):
        return None
    explicit = details.get("x_should_retry")
    if isinstance(explicit, bool):
        return explicit
    headers = details.get("headers")
    if not isinstance(headers, Mapping):
        return None
    for key, raw in headers.items():
        if str(key).lower() == "x-should-retry" and isinstance(raw, str):
            verdict = raw.strip().lower()
            if verdict == "true":
                return True
            if verdict == "false":
                return False
    return None


def should_retry(exc: BaseException, *, policy: RetryPolicy | None = None) -> bool:
    """Retry an explicit adapter opt-in, header verdict, or undecided rate limit."""
    if not isinstance(exc, ProviderExecutionError):
        return False
    if exc.kind in {"cancelled", "payload_rejected"}:
        return False
    resolved = DEFAULT_RETRY_POLICY if policy is None else policy
    hint = exc.retry_after
    if hint is not None and hint > resolved.max_retry_after_seconds:
        return False
    verdict = _should_retry_header_verdict(exc.details)
    if verdict is not None:
        return verdict
    if exc.retryable is False:
        return False
    if exc.retryable is None and exc.kind != "rate_limit":
        return False
    return True


def _retry_delay_seconds(exc: ProviderExecutionError, attempt: int, *, policy: RetryPolicy | None = None) -> float:
    """Seconds before the next attempt: structured hint first, equal-jitter backoff otherwise."""
    if exc.retry_after is not None:
        return max(0.0, exc.retry_after)
    resolved = DEFAULT_RETRY_POLICY if policy is None else policy
    ceiling = min(resolved.backoff_cap_seconds, resolved.backoff_base_seconds * (2.0 ** (max(1, attempt) - 1)))
    return random.uniform(ceiling / 2.0, ceiling)


def _cancelled_error(provider: str, model: str) -> ProviderExecutionError:
    return ProviderExecutionError(
        kind="cancelled",
        provider_name=provider,
        model_name=model,
        message="provider turn cancelled while waiting to retry",
        retryable=False,
    )


def _backoff_or_raise(abort_signal: ProviderAbortSignal | None, delay: float, *, provider: str, model: str) -> None:
    """One abort-aware backoff: a single blocking wait, never a poll."""
    if abort_signal is None:
        time.sleep(delay)
        return
    on_cancel = getattr(abort_signal, "on_cancel", None)
    if on_cancel is None:
        if abort_signal.cancelled:
            raise _cancelled_error(provider, model)
        time.sleep(delay)
        if abort_signal.cancelled:
            raise _cancelled_error(provider, model)
        return
    done = threading.Event()
    unregister = on_cancel(done.set)
    try:
        if done.wait(delay):
            raise _cancelled_error(provider, model)
    finally:
        unregister()


def _notify_and_backoff(
    exc: ProviderExecutionError,
    *,
    attempt: int,
    abort_signal: ProviderAbortSignal | None,
    provider: str,
    model: str,
    on_retry: Callable[[ProviderRetryNotice], None] | None,
    policy: RetryPolicy,
) -> None:
    delay = _retry_delay_seconds(exc, attempt, policy=policy)
    if on_retry is not None:
        on_retry(
            ProviderRetryNotice(
                attempt=attempt,
                max_attempts=policy.max_attempts,
                delay_seconds=delay,
                error_kind=exc.kind,
                message=str(exc),
            )
        )
    _backoff_or_raise(abort_signal, delay, provider=provider, model=model)


def run_with_retry[T](
    call: Callable[[int], T],
    abort_signal: ProviderAbortSignal | None,
    *,
    provider: str,
    model: str,
    on_retry: Callable[[ProviderRetryNotice], None] | None = None,
    policy: RetryPolicy | None = None,
) -> T:
    """Run one unary provider turn, retrying approved transient failures with abort-aware backoff."""
    resolved = DEFAULT_RETRY_POLICY if policy is None else policy
    for attempt in range(1, resolved.max_attempts + 1):
        try:
            return call(attempt)
        except ProviderExecutionError as exc:
            if not should_retry(exc, policy=resolved) or attempt >= resolved.max_attempts:
                raise
            _notify_and_backoff(
                exc,
                attempt=attempt,
                abort_signal=abort_signal,
                provider=provider,
                model=model,
                on_retry=on_retry,
                policy=resolved,
            )
    raise AssertionError("unreachable: retry loop always returns or raises")


def _triggers_first_byte(event: ProviderStreamEvent) -> bool:
    """Whether an event crosses the pre-first-byte threshold beyond which retries are unsafe."""
    if event.kind == "delta":
        return bool(event.text)
    if event.kind in ("tool_call_start", "tool_call_delta"):
        return bool(event.arguments_delta)
    return event.kind == "tool_call_end"


def stream_with_retry(
    stream_attempt: Callable[[int], Iterator[ProviderStreamEvent]],
    request: ProviderTurnRequest,
    *,
    provider: str,
    policy: RetryPolicy | None = None,
) -> Iterator[ProviderStreamEvent]:
    """Stream one provider turn, retrying approved pre-first-byte transient failures cleanly."""
    model = request.model_name or "unknown"
    resolved = DEFAULT_RETRY_POLICY if policy is None else policy
    for attempt in range(1, resolved.max_attempts + 1):
        bytes_flowed = False
        saw_done = False
        buffered: list[ProviderStreamEvent] = []
        try:
            for event in stream_attempt(attempt):
                if event.kind == "error" and not bytes_flowed and attempt < resolved.max_attempts:
                    err = ProviderExecutionError(
                        kind=event.error_kind or "provider_error",
                        provider_name=provider,
                        model_name=model,
                        message=event.error or "provider stream failed",
                        retryable=event.retryable,
                        retry_after=event.retry_after,
                    )
                    if should_retry(err, policy=resolved):
                        raise err
                if not bytes_flowed and _triggers_first_byte(event):
                    bytes_flowed = True
                elif event.kind == "done":
                    saw_done = True
                if bytes_flowed or saw_done or event.kind == "error":
                    if buffered:
                        yield from buffered
                        buffered.clear()
                    yield event
                else:
                    buffered.append(event)
            if not saw_done and not bytes_flowed and attempt < resolved.max_attempts:
                raise ProviderExecutionError(
                    kind="provider_error",
                    provider_name=provider,
                    model_name=model,
                    message="provider stream ended without a terminal event",
                    retryable=True,
                )
            if buffered:
                yield from buffered
            return
        except ProviderExecutionError as exc:
            if bytes_flowed or not should_retry(exc, policy=resolved) or attempt >= resolved.max_attempts:
                if buffered:
                    yield from buffered
                raise
            buffered.clear()
            _notify_and_backoff(
                exc,
                attempt=attempt,
                abort_signal=request.abort_signal,
                provider=provider,
                model=model,
                on_retry=request.on_retry,
                policy=resolved,
            )


class RetryingTurnProvider:
    """Wrap any ``TurnProvider`` (or ``StreamableTurnProvider``) with standard provider retries."""

    def __init__(
        self,
        inner: TurnProvider,
        *,
        policy: RetryPolicy | None = None,
        policy_for: Callable[[str], RetryPolicy] | None = None,
    ) -> None:
        self._inner = inner
        self._policy = DEFAULT_RETRY_POLICY if policy is None else policy
        self._policy_for = policy_for

    def _resolve_policy(self, provider_name: str) -> RetryPolicy:
        if self._policy_for is not None:
            return self._policy_for(provider_name)
        return self._policy

    @property
    def name(self) -> str:
        return self._inner.name

    def model_limits(self, model_name: str) -> ModelContextLimits | None:
        if isinstance(self._inner, ModelLimitsProvider):
            return self._inner.model_limits(model_name)
        return None

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        provider_name = request.provider_name or self._inner.name
        model_name = request.model_name or "unknown"
        return run_with_retry(
            lambda attempt: self._inner.propose_turn(replace(request, attempt=attempt)),
            request.abort_signal,
            provider=provider_name,
            model=model_name,
            on_retry=request.on_retry,
            policy=self._resolve_policy(provider_name),
        )

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
        if not isinstance(self._inner, StreamableTurnProvider):
            raise ProviderExecutionError(
                kind="unsupported_feature",
                provider_name=request.provider_name or self._inner.name,
                model_name=request.model_name or "unknown",
                message=f"Provider '{request.provider_name or self._inner.name}' does not support streaming",
                retryable=False,
            )
        inner = self._inner
        provider_name = request.provider_name or inner.name
        return stream_with_retry(
            lambda attempt: inner.stream_turn(replace(request, attempt=attempt)),
            request,
            provider=provider_name,
            policy=self._resolve_policy(provider_name),
        )
