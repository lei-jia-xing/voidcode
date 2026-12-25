"""Tests for provider retry visibility (events, trace, TUI) and context_limit automatic recovery."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.retry import RetryNotice, run_with_retry
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.projections.trace import TraceProjector
from voidcode.sdk import ProviderExecutionError
from voidcode.tui.stream_handlers import _provider_retry
from voidcode.tui.trace_view import _span_detail


def _write_plugin(root: Path, plugin_id: str, source: str) -> Path:
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(source, encoding="utf-8")
    return pkg


def _write_config(
    ws: Path,
    *,
    provider_name: str,
    model_name: str,
    plugin_id: str,
    plugin_path: Path,
    disable_compaction: bool = False,
) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    plugins: dict[str, object] = {
        plugin_id: {"enabled": True, "path": str(plugin_path)},
    }
    if disable_compaction:
        plugins["compaction"] = {"enabled": False}
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": f"{provider_name}/{model_name}"},
                "policy": {"approval_mode": "yolo"},
                "providers": {provider_name: {"api_key": "k", "base_url": "http://127.0.0.1:1"}},
                "plugins": plugins,
            }
        ),
        encoding="utf-8",
    )


def test_run_with_retry_notifies_on_retry_before_backoff() -> None:
    notices: list[RetryNotice] = []
    attempts = 0

    def _call(attempt: int) -> str:
        nonlocal attempts
        attempts = attempt
        if attempt < 3:
            raise ProviderExecutionError(
                kind="rate_limit",
                provider_name="mock",
                model_name="m1",
                message="429 slow down",
                retry_after=0.0,
            )
        return "ok"

    assert run_with_retry(_call, None, provider="mock", model="m1", on_retry=notices.append) == "ok"
    assert attempts == 3
    assert len(notices) == 2
    assert notices[0].attempt == 1
    assert notices[0].error_kind == "rate_limit"
    assert notices[1].attempt == 2


def test_provider_retry_emits_event_and_projects_into_trace_and_tui(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "ext",
        "flaky_provider",
        """from collections.abc import Iterator
from voidcode.capabilities.providers.retry import RetryingTurnProvider
from voidcode.sdk import (
    Plugin, ProviderDelta, ProviderDone, ProviderExecutionError, ProviderStreamEvent,
    ProviderTokenUsage, ProviderTurnRequest, ProviderTurnResult,
)
from voidcode.sdk.provider import StreamableTurnProvider


class _FlakyStreamProvider(StreamableTurnProvider):
    configuration_mode = "workspace"
    name = "flaky"

    def __init__(self) -> None:
        self.calls = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        raise AssertionError("streaming path expected")

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
        del request
        self.calls += 1
        if self.calls <= 2:
            raise ProviderExecutionError(
                kind="rate_limit",
                provider_name="flaky",
                model_name="fast",
                message="temporary 429",
                retry_after=0.0,
            )
        yield ProviderDelta("recovered")
        yield ProviderDone(
            done_reason="stop",
            usage=ProviderTokenUsage(input_tokens=10, output_tokens=5),
        )


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(RetryingTurnProvider(_FlakyStreamProvider()),))
""",
    )
    ws = tmp_path / "ws"
    _write_config(ws, provider_name="flaky", model_name="fast", plugin_id="flaky_provider", plugin_path=plugin_dir)

    with open_core(ws, state_dir=tmp_path / "state") as core:
        sess = core.create_session("retry-trace")
        res = core.run("hello", session_id=sess.session_id)
        assert res.status == "completed", res.error
        assert res.output == "recovered"

        events = core.store.events(sess.session_id)
        retry_events = [ev for ev in events if ev.event_type == EventType.PROVIDER_RETRY]
        assert len(retry_events) == 2
        assert [ev.payload["attempt"] for ev in retry_events] == [1, 2]
        assert all(ev.payload["error_kind"] == "rate_limit" for ev in retry_events)

        session_rec = core.store.session(sess.session_id)
        assert session_rec is not None
        report = TraceProjector(core.store).report(session_rec)
        run_span = report.spans[0]
        turn_span = next(child for child in run_span.children if child.kind == "provider_turn")
        assert turn_span.retry_count == 2
        assert "2 retries" in _span_detail(turn_span)

    # TUI handler surfaces a clear status line instead of appearing frozen.
    fake_app = SimpleNamespace(status_line="", _active=False)
    fake_app._mark_run_active = lambda: setattr(fake_app, "_active", True)
    payload = {"provider": "flaky", "model": "fast", "attempt": 2, "max_attempts": 4, "delay_ms": 1500, "error_kind": "rate_limit"}
    _provider_retry(fake_app, payload)  # type: ignore[arg-type]
    assert "Retrying flaky/fast in 1.5s (attempt 3/4, rate limit)" == fake_app.status_line
    assert fake_app._active is True


def test_context_limit_without_overflow_plugin_fails_visibly_with_no_fallback(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "ext",
        "no_ovf_provider",
        """from voidcode.sdk import Plugin, ProviderExecutionError, ProviderTurnRequest, ProviderTurnResult

CALLS = 0


class _OverflowingProvider:
    configuration_mode = "workspace"
    name = "overflow"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        global CALLS
        del request
        CALLS += 1
        raise ProviderExecutionError(
            kind="context_limit",
            provider_name="overflow",
            model_name="small",
            message="prompt exceeds context window",
            retryable=False,
        )


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_OverflowingProvider(),))
""",
    )
    ws = tmp_path / "ws"
    _write_config(
        ws,
        provider_name="overflow",
        model_name="small",
        plugin_id="no_ovf_provider",
        plugin_path=plugin_dir,
        disable_compaction=True,
    )
    with open_core(ws, state_dir=tmp_path / "state") as core:
        prov, _owner = core.plugin_runtime._providers["overflow"]
        mod = sys.modules[type(prov).__module__]
        sess = core.create_session("no-overflow-plugin")
        res = core.run("hello", session_id=sess.session_id)
        assert res.status == "failed"
        assert "context window" in (res.error or "")
        assert mod.CALLS == 1


def test_context_limit_triggers_overflow_hook_once_and_caps_retries(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "ext",
        "custom_ovf_plugin",
        """from voidcode.sdk import ContextOverflowContext, Plugin, ProviderExecutionError, ProviderTurnRequest, ProviderTurnResult

CALLS = 0
OVERFLOW_SEEN: list[str] = []
ALWAYS_OVERFLOW = False


class _RecoverableProvider:
    configuration_mode = "workspace"
    name = "rec"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        global CALLS
        del request
        CALLS += 1
        if ALWAYS_OVERFLOW or CALLS == 1:
            raise ProviderExecutionError(
                kind="context_limit",
                provider_name="rec",
                model_name="small",
                message="maximum context length exceeded",
                retryable=False,
            )
        return ProviderTurnResult(output="succeeded after compaction")


def _recover(overflow: ContextOverflowContext, context, services) -> bool:
    del context
    OVERFLOW_SEEN.append(f"{overflow.provider}/{overflow.model}")
    services.emit_notice("emergency compaction applied", level="warning")
    return True


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_RecoverableProvider(),), context_overflow=_recover)
""",
    )

    ws = tmp_path / "ws"
    _write_config(
        ws,
        provider_name="rec",
        model_name="small",
        plugin_id="custom_ovf_plugin",
        plugin_path=plugin_dir,
        disable_compaction=True,
    )
    with open_core(ws, state_dir=tmp_path / "state") as core:
        prov, _owner = core.plugin_runtime._providers["rec"]
        mod = sys.modules[type(prov).__module__]

        # Case 1: recovers on retry and succeeds.
        mod.CALLS = 0
        mod.OVERFLOW_SEEN.clear()
        mod.ALWAYS_OVERFLOW = False
        sess1 = core.create_session("recover-ok")
        res1 = core.run("big prompt", session_id=sess1.session_id)
        assert res1.status == "completed", res1.error
        assert res1.output == "succeeded after compaction"
        assert mod.CALLS == 2
        assert mod.OVERFLOW_SEEN == ["rec/small"]

        # Case 2: if retry STILL overflows, cap at 1 recovery attempt (no infinite loop).
        mod.CALLS = 0
        mod.OVERFLOW_SEEN.clear()
        mod.ALWAYS_OVERFLOW = True
        sess2 = core.create_session("recover-capped")
        res2 = core.run("still too big", session_id=sess2.session_id)
        assert res2.status == "failed"
        assert mod.CALLS == 2
        assert mod.OVERFLOW_SEEN == ["rec/small"]


def test_compaction_plugin_recovers_live_context_limit_end_to_end(tmp_path: Path) -> None:
    """Real bundled compaction plugin projects the covered window on context_limit and retries cleanly."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.txt").write_text(("payload line " + ("x" * 200) + "\n") * 80, encoding="utf-8")

    plugin_dir = _write_plugin(
        tmp_path / "ext",
        "overflow_provider",
        """from voidcode.sdk import Plugin, ProviderExecutionError, ProviderTurnRequest, ProviderTurnResult, ToolCall

CALLS: list[int] = []


class _Provider:
    configuration_mode = "workspace"
    name = "ovf"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        # Side model_query for compaction summary has no available_tools.
        if not request.available_tools:
            return ProviderTurnResult(output="Compact summary: inspected big.txt.")
        CALLS.append(len(request.messages))
        if len(CALLS) == 1:
            return ProviderTurnResult(
                output="Reading big.txt",
                tool_calls=(ToolCall(tool_name="read", arguments={"path": "big.txt"}, tool_call_id="r1"),),
            )
        if len(CALLS) == 2:
            raise ProviderExecutionError(
                kind="context_limit",
                provider_name="ovf",
                model_name="tiny",
                message="maximum context length exceeded",
                retryable=False,
            )
        return ProviderTurnResult(output="recovered after emergency compaction")


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_Provider(),))
""",
    )
    _write_config(ws, provider_name="ovf", model_name="tiny", plugin_id="overflow_provider", plugin_path=plugin_dir)

    with open_core(ws, state_dir=tmp_path / "state") as core:
        sess = core.create_session("e2e-overflow")
        res = core.run("Read big.txt and summarize", session_id=sess.session_id, max_steps=6)
        assert res.status == "completed", res.error
        assert res.output == "recovered after emergency compaction"
        events = core.store.events(sess.session_id)
        assert any(ev.event_type == EventType.WINDOW_PROJECTED for ev in events)
        compacted = [ev for ev in events if ev.event_type == "plugin.compaction.context_compacted"]
        assert compacted and compacted[-1].payload["reason"] == "overflow"
