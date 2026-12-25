"""Runtime-owned provider retry: approved failures replay, everything else fails fast."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

import pytest

from voidcode.capabilities.providers.retry import MAX_ATTEMPTS, should_retry
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.sdk.provider import (
    ProviderAbortSignal,
    ProviderErrorKind,
    ProviderExecutionError,
    ProviderMessage,
    ProviderTurnRequest,
    TurnProvider,
)


class _Abort(ProviderAbortSignal):
    """Minimal subscribable signal: an event plus an immediate-fire hook."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        with self._lock:
            firing: tuple[Callable[[], None], ...] = ()
            if value:
                self._event.set()
                firing = tuple(self._callbacks)
                self._callbacks.clear()
            else:
                self._event.clear()
        for callback in firing:
            callback()

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            fire_now = self._event.is_set()
            if not fire_now:
                self._callbacks.append(callback)

        def _unregister() -> None:
            with self._lock:
                try:
                    self._callbacks.remove(callback)
                except ValueError:
                    pass

        if fire_now:
            callback()
        return _unregister


_PROVIDER_MODULE = """
from voidcode.capabilities.providers.retry import RetryingTurnProvider
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderTurnResult


class FlakyProvider:
    configuration_mode = "workspace"
    name = "flaky"

    def __init__(self) -> None:
        self.script = []
        self.calls = []

    def propose_turn(self, request):
        self.calls.append(request.attempt)
        if self.script:
            raise self.script.pop(0)
        return ProviderTurnResult(output="recovered", tool_calls=())


def create_plugin(config=None):
    return Plugin(providers=(RetryingTurnProvider(FlakyProvider()),))
"""


@runtime_checkable
class _FlakyProvider(TurnProvider, Protocol):
    """The scripted fixture provider admitted from ``_PROVIDER_MODULE``: the ``TurnProvider`` surface plus the wrapped inner script and calls."""

    _inner: TurnProvider


def _flaky_provider(runtime: PluginRuntime) -> object:
    provider, _owner = runtime._providers["flaky"]  # noqa: SLF001 — the fixture exposes its script
    inner = getattr(provider, "_inner", provider)
    assert hasattr(inner, "script") and hasattr(inner, "calls")
    return inner


def _request(*, abort: ProviderAbortSignal | None = None) -> ProviderTurnRequest:
    return ProviderTurnRequest(
        messages=(ProviderMessage("user", "hi"),),
        provider_name="flaky",
        model_name="m",
        abort_signal=abort,
    )


def _failure(kind: ProviderErrorKind, *, retryable: bool | None, retry_after: float | None = None, message: str = "boom") -> ProviderExecutionError:
    return ProviderExecutionError(
        kind=kind,
        provider_name="flaky",
        model_name="m",
        message=message,
        retryable=retryable,
        retry_after=retry_after,
    )


def test_provider_retry_replays_approved_failures_and_fails_fast_otherwise(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(_PROVIDER_MODULE, encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with PluginRuntime((PluginSource(root=source, plugin_id="flaky-fixture", config={}),), workspace=workspace, revision_id="rev-retry") as runtime:
        flaky = _flaky_provider(runtime)

        # Approved failures replay: an explicit adapter opt-in, then a rate limit
        # the adapter left undecided for the runtime to decide.
        flaky.script = [
            _failure("transient_failure", retryable=True),
            _failure("rate_limit", retryable=None, retry_after=0.0),
        ]
        assert runtime.propose_turn(_request(), provider="flaky").output == "recovered"
        assert flaky.calls == [1, 2, 3]

        # A vetoed failure fails fast on its first and only call.
        flaky.calls.clear()
        flaky.script = [_failure("invalid_model", retryable=False)]
        with pytest.raises(ProviderExecutionError, match="boom"):
            runtime.propose_turn(_request(), provider="flaky")
        assert flaky.calls == [1]

        # Endless failures stop at the attempt bound, reraising the last failure.
        flaky.calls.clear()
        flaky.script = [_failure("transient_failure", retryable=True, retry_after=0.0, message=f"boom-{i}") for i in range(MAX_ATTEMPTS + 5)]
        with pytest.raises(ProviderExecutionError, match=f"boom-{MAX_ATTEMPTS - 1}"):
            runtime.propose_turn(_request(), provider="flaky")
        assert flaky.calls == list(range(1, MAX_ATTEMPTS + 1))

        # Cancellation during backoff aborts the wait instead of stalling the run.
        flaky.calls.clear()
        flaky.script = [_failure("transient_failure", retryable=True, retry_after=30.0)]
        abort = _Abort()
        threading.Timer(0.05, lambda: abort.set_cancelled(True)).start()
        with pytest.raises(ProviderExecutionError) as excinfo:
            runtime.propose_turn(_request(abort=abort), provider="flaky")
        assert excinfo.value.kind == "cancelled"
        assert flaky.calls == [1]


class _PlainAbort(ProviderAbortSignal):
    """Minimal protocol-only signal: no subscription hook, cancellation flips on read count."""

    def __init__(self) -> None:
        self._reads = 0

    @property
    def cancelled(self) -> bool:
        self._reads += 1
        return self._reads >= 2

    @property
    def reason(self) -> str | None:
        return None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        raise AssertionError("plain fallback signal is read-driven")


def test_retry_fallback_without_subscription_checks_cancel_around_the_wait(tmp_path: Path) -> None:
    """A signal without on_cancel still aborts: the fallback checks before and after one sleep."""
    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(_PROVIDER_MODULE, encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with PluginRuntime((PluginSource(root=source, plugin_id="flaky-fixture", config={}),), workspace=workspace, revision_id="rev-retry") as runtime:
        flaky = _flaky_provider(runtime)
        flaky.script = [_failure("transient_failure", retryable=True, retry_after=0.0)]
        with pytest.raises(ProviderExecutionError) as excinfo:
            runtime.propose_turn(_request(abort=_PlainAbort()), provider="flaky")
        assert excinfo.value.kind == "cancelled"
        assert flaky.calls == [1]


def test_should_retry_respects_x_should_retry_header_and_blocks_payload_rejected() -> None:
    assert (
        should_retry(
            ProviderExecutionError(
                kind="rate_limit",
                provider_name="flaky",
                model_name="m",
                message="rate limited",
                retryable=None,
                details={"headers": {"X-Should-Retry": "false"}},
            )
        )
        is False
    )
    assert (
        should_retry(
            ProviderExecutionError(
                kind="provider_error",
                provider_name="flaky",
                model_name="m",
                message="gateway hint",
                retryable=False,
                details={"headers": {"x-should-retry": "true"}},
            )
        )
        is True
    )
    assert (
        should_retry(
            ProviderExecutionError(
                kind="payload_rejected",
                provider_name="flaky",
                model_name="m",
                message="payload too large",
                retryable=True,
                details={"headers": {"x-should-retry": "true"}},
            )
        )
        is False
    )


def test_core_runtime_dispatches_single_attempt_without_builtin_retry(tmp_path: Path) -> None:
    raw_module = """
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderExecutionError, ProviderTurnResult


class UnwrappedProvider:
    configuration_mode = "workspace"
    name = "raw"

    def __init__(self) -> None:
        self.calls = 0

    def propose_turn(self, request):
        del request
        self.calls += 1
        raise ProviderExecutionError(
            kind="rate_limit",
            provider_name="raw",
            model_name="m",
            message="429",
            retryable=True,
            retry_after=0.0,
        )


def create_plugin(config=None):
    return Plugin(providers=(UnwrappedProvider(),))
"""
    source = tmp_path / "plugin-raw"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(raw_module, encoding="utf-8")
    workspace = tmp_path / "workspace-raw"
    workspace.mkdir()
    with PluginRuntime((PluginSource(root=source, plugin_id="raw-fixture", config={}),), workspace=workspace, revision_id="rev-raw") as runtime:
        provider, _owner = runtime._providers["raw"]  # noqa: SLF001
        with pytest.raises(ProviderExecutionError, match="429"):
            runtime.propose_turn(
                ProviderTurnRequest(messages=(ProviderMessage("user", "hi"),), provider_name="raw", model_name="m"),
                provider="raw",
            )
        assert getattr(provider, "calls", None) == 1


def test_retry_policy_overrides_from_provider_config() -> None:
    from voidcode.capabilities.providers.dispatch import RegisteredProvider
    from voidcode.capabilities.providers.native.config import (
        OpenAICompatibleProviderConfig,
        openai_compatible_endpoint_config,
        parse_provider_configs_payload,
    )
    from voidcode.capabilities.providers.retry import RetryPolicy, run_with_retry

    with pytest.raises(ValueError, match="max_attempts"):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError, match="backoff_cap_seconds"):
        RetryPolicy(backoff_cap_seconds=-1.0)
    with pytest.raises(ValueError, match="max_attempts"):
        parse_provider_configs_payload({"openai": {"retry": {"max_attempts": 0}}}, source="providers")
    with pytest.raises(ValueError, match="bogus"):
        parse_provider_configs_payload({"openai": {"retry": {"bogus": 1}}}, source="providers")

    configs = parse_provider_configs_payload(
        {
            "openai": {
                "retry": {
                    "max_attempts": 2,
                    "backoff_base_seconds": 0.0,
                    "backoff_cap_seconds": 0.25,
                    "max_retry_after_seconds": 5.0,
                }
            },
            "deepseek": {"retry": {"max_attempts": 1}},
        },
        source="providers",
    )
    assert configs is not None
    deepseek_entry = configs.entry("deepseek")
    assert isinstance(deepseek_entry, OpenAICompatibleProviderConfig)
    assert openai_compatible_endpoint_config("deepseek", deepseek_entry).retry == deepseek_entry.retry

    reg = RegisteredProvider("openai", configs)
    policy = reg.retry_policy_for("openai")
    assert policy == RetryPolicy(max_attempts=2, backoff_base_seconds=0.0, backoff_cap_seconds=0.25, max_retry_after_seconds=5.0)
    assert reg.retry_policy_for("deepseek").max_attempts == 1
    assert reg.retry_policy_for("anthropic").max_attempts == MAX_ATTEMPTS

    calls: list[int] = []

    def _always_fail(attempt: int) -> str:
        calls.append(attempt)
        raise ProviderExecutionError(kind="rate_limit", provider_name="openai", model_name="m", message="429", retryable=True, retry_after=0.0)

    with pytest.raises(ProviderExecutionError, match="429"):
        run_with_retry(_always_fail, None, provider="openai", model="m", policy=policy)
    assert calls == [1, 2]

    # max_retry_after_seconds rejects a longer Retry-After hint without retrying.
    calls.clear()

    def _long_wait(attempt: int) -> str:
        calls.append(attempt)
        raise ProviderExecutionError(kind="rate_limit", provider_name="openai", model_name="m", message="429", retryable=True, retry_after=6.0)

    with pytest.raises(ProviderExecutionError, match="429"):
        run_with_retry(_long_wait, None, provider="openai", model="m", policy=policy)
    assert calls == [1]
