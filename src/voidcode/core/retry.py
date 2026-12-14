"""Runtime-owned provider dispatch retries with backoff and cancellation support."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from voidcode.sdk.provider import ProviderAbortSignal, ProviderExecutionError


@dataclass(frozen=True, slots=True)
class RetryNotice:
    """Structured notice emitted immediately before a provider retry backoff wait."""

    attempt: int
    max_attempts: int
    delay_seconds: float
    error_kind: str
    message: str


#: Total provider calls per turn (the first call plus this many minus one retries).
MAX_ATTEMPTS: int = 4
#: Backoff when the failure carries no structured wait: uniform(0, 1s), (0, 2s), (0, 4s)…
_BACKOFF_BASE_SECONDS: float = 1.0
_BACKOFF_CAP_SECONDS: float = 30.0
#: A structured ``retry_after`` above this refuses the retry instead of stalling the run.
MAX_RETRY_AFTER_SECONDS: float = 300.0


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


def should_retry(exc: BaseException) -> bool:
    """Retry an explicit adapter opt-in, header verdict, or undecided rate limit.

    ``retryable is None`` is undecided, never consent — except ``rate_limit``, whose
    lane the runtime owns: the adapter classifies it ``None`` precisely so this policy
    decides. An explicit ``x-should-retry`` header overrides status/kind heuristics
    except for cancelled turns, rejected payloads, or waits above the cap.
    """
    if not isinstance(exc, ProviderExecutionError):
        return False
    if exc.kind in {"cancelled", "payload_rejected"}:
        return False
    hint = exc.retry_after
    if hint is not None and hint > MAX_RETRY_AFTER_SECONDS:
        return False
    verdict = _should_retry_header_verdict(exc.details)
    if verdict is not None:
        return verdict
    if exc.retryable is False:
        return False
    if exc.retryable is None and exc.kind != "rate_limit":
        return False
    return True


def _retry_delay_seconds(exc: ProviderExecutionError, attempt: int) -> float:
    """Seconds before the next attempt: structured hint first, jittered backoff otherwise."""
    if exc.retry_after is not None:
        return max(0.0, exc.retry_after)
    return random.uniform(0.0, min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2.0 ** (attempt - 1))))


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


def run_with_retry[T](
    call: Callable[[int], T],
    abort_signal: ProviderAbortSignal | None,
    *,
    provider: str,
    model: str,
    on_retry: Callable[[RetryNotice], None] | None = None,
) -> T:
    """Run one provider turn, retrying adapter-approved failures with abort-aware backoff."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return call(attempt)
        except ProviderExecutionError as exc:
            if not should_retry(exc) or attempt >= MAX_ATTEMPTS:
                raise
            delay = _retry_delay_seconds(exc, attempt)
            if on_retry is not None:
                on_retry(
                    RetryNotice(
                        attempt=attempt,
                        max_attempts=MAX_ATTEMPTS,
                        delay_seconds=delay,
                        error_kind=exc.kind,
                        message=str(exc),
                    )
                )
            _backoff_or_raise(abort_signal, delay, provider=provider, model=model)
    raise AssertionError("unreachable: retry loop always returns or raises")
