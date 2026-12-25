"""Unit tests for mid-session OAuth token refresh (proactive expiry + reactive 401 + rotation safety)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from voidcode.auth_store import AuthStore, auth_path
from voidcode.bootstrap import admit_live, bundled_sources
from voidcode.capabilities.providers import dispatch as dispatch_mod
from voidcode.capabilities.providers.dispatch import (
    OAuthSessionRefresher,
    RegisteredProvider,
    _OAuthProviderTrack,
    provider_configs,
)
from voidcode.capabilities.providers.native import oauth_flows
from voidcode.capabilities.providers.native.credentials import OAuthCredential
from voidcode.capabilities.providers.native.errors import provider_execution_error_from_payload
from voidcode.capabilities.providers.native.file_store import FileCredentialStore
from voidcode.config import parse_config
from voidcode.sdk.provider import (
    ProviderConfigurationMode,
    ProviderDelta,
    ProviderDone,
    ProviderExecutionError,
    ProviderMessage,
    ProviderStreamEvent,
    ProviderTurnRequest,
    ProviderTurnResult,
    StreamableTurnProvider,
)


def _request(provider: str = "anthropic", model: str = "claude-sonnet-4") -> ProviderTurnRequest:
    return ProviderTurnRequest(
        messages=(ProviderMessage(role="user", content="hi"),),
        available_tools=(),
        raw_model=f"{provider}/{model}",
        provider_name=provider,
        model_name=model,
    )


def test_proactive_oauth_refresh_rotates_token_and_rebuilds_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileCredentialStore(tmp_path / "auth.json")
    now = [1_000_000]
    store.put("anthropic", OAuthCredential(access="tok-old-secret", refresh="ref-1", expires=now[0] + 600_000))

    refresh_calls: list[str] = []

    def _fake_refresh(cred: OAuthCredential) -> OAuthCredential:
        refresh_calls.append(cred.refresh)
        return OAuthCredential(access="tok-new-secret", refresh="ref-2", expires=now[0] + 3_600_000)

    monkeypatch.setitem(oauth_flows.FLOWS, "anthropic", SimpleNamespace(provider_id="anthropic", refresh=_fake_refresh))

    seen_keys: list[str | None] = []
    closed_keys: list[str | None] = []

    class _StubAdapter:
        configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"

        def __init__(self, key: str | None) -> None:
            self._key = key

        def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
            del request
            seen_keys.append(self._key)
            return ProviderTurnResult(output=f"used:{self._key}")

        def close(self) -> None:
            closed_keys.append(self._key)

    monkeypatch.setattr(dispatch_mod, "_materialize", lambda name, entry: _StubAdapter(getattr(entry, "api_key", None)))

    raw = {"anthropic": {"api_key": "tok-old-secret", "base_url": "https://api.anthropic.com", "auth_header": "Authorization"}}
    initial_configs = provider_configs({"providers": raw})
    refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now[0] + 600_000)},
        raw_providers=raw,
        initial_configs=initial_configs,
        clock_ms=lambda: now[0],
    )
    reg = RegisteredProvider("anthropic", initial_configs, oauth_refresher=refresher)

    # Turn 1: well before expiry -> zero refresh calls, uses initial token.
    res1 = reg.propose_turn(_request())
    assert res1.output == "used:tok-old-secret"
    assert refresh_calls == []

    # Advance clock inside the 5-minute refresh margin -> refreshes proactively, closes stale adapter, rebuilds with new token.
    now[0] += 400_000
    res2 = reg.propose_turn(_request())
    assert res2.output == "used:tok-new-secret"
    assert refresh_calls == ["ref-1"]
    assert closed_keys == ["tok-old-secret"]
    assert store.read("anthropic") == OAuthCredential(access="tok-new-secret", refresh="ref-2", expires=now[0] + 3_600_000)

    # Turn 3: fresh expiry far ahead -> no redundant refresh.
    res3 = reg.propose_turn(_request())
    assert res3.output == "used:tok-new-secret"
    assert refresh_calls == ["ref-1"]


def test_reactive_401_refreshes_once_and_adopts_peer_rotation_without_double_spend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileCredentialStore(tmp_path / "auth.json")
    now_ms = 1_000_000
    # Simulate another VoidCode process ALREADY rotated auth.json to tok-peer-rotated!
    store.put("anthropic", OAuthCredential(access="tok-peer-rotated", refresh="ref-peer", expires=now_ms + 3_600_000))

    refresh_calls = 0

    def _should_not_double_spend(cred: OAuthCredential) -> OAuthCredential:
        nonlocal refresh_calls
        refresh_calls += 1
        return cred

    monkeypatch.setitem(oauth_flows.FLOWS, "anthropic", SimpleNamespace(provider_id="anthropic", refresh=_should_not_double_spend))

    class _StubStreamAdapter(StreamableTurnProvider):
        configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"
        name = "anthropic"

        def __init__(self, key: str | None) -> None:
            self._key = key

        def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
            del request
            if self._key == "tok-stale":
                raise ProviderExecutionError(kind="missing_auth", provider_name="anthropic", model_name="m", message="401 expired")
            return ProviderTurnResult(output=f"ok:{self._key}")

        def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
            del request
            if self._key == "tok-stale":
                raise ProviderExecutionError(kind="missing_auth", provider_name="anthropic", model_name="m", message="401 expired")
            yield ProviderDelta(channel="text", text=f"stream:{self._key}")
            yield ProviderDone(done_reason="stop")

    monkeypatch.setattr(dispatch_mod, "_materialize", lambda name, entry: _StubStreamAdapter(getattr(entry, "api_key", None)))

    raw = {"anthropic": {"api_key": "tok-stale", "base_url": "https://api.anthropic.com", "auth_header": "Authorization"}}
    initial_configs = provider_configs({"providers": raw})
    refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms + 3_600_000)},
        raw_providers=raw,
        initial_configs=initial_configs,
        clock_ms=lambda: now_ms,
    )
    reg = RegisteredProvider("anthropic", initial_configs, oauth_refresher=refresher)

    events = list(reg.stream_turn(_request()))
    assert any(ev.kind == "delta" and ev.text == "stream:tok-peer-rotated" for ev in events)
    assert refresh_calls == 0  # Adopted peer's rotated token directly without calling flow.refresh!


def test_reactive_401_from_real_error_parser_refreshes_once_for_propose_and_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileCredentialStore(tmp_path / "auth.json")
    now_ms = 1_000_000
    store.put("anthropic", OAuthCredential(access="tok-peer-rotated", refresh="ref-peer", expires=now_ms + 3_600_000))

    refresh_calls = 0

    def _should_not_double_spend(cred: OAuthCredential) -> OAuthCredential:
        nonlocal refresh_calls
        refresh_calls += 1
        return cred

    monkeypatch.setitem(oauth_flows.FLOWS, "anthropic", SimpleNamespace(provider_id="anthropic", refresh=_should_not_double_spend))

    def _real_401_error() -> ProviderExecutionError:
        err = provider_execution_error_from_payload(
            provider_name="anthropic",
            model_name="m",
            payload={"status_code": 401, "error": {"type": "authentication_error", "message": "invalid x-api-key"}},
        )
        # Real parse_provider_error keeps HTTP 401 as provider_error with status_code in details.
        assert err.kind == "provider_error"
        assert (err.details or {}).get("status_code") == 401
        return err

    class _StubAdapter(StreamableTurnProvider):
        configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"
        name = "anthropic"

        def __init__(self, key: str | None) -> None:
            self._key = key

        def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
            del request
            if self._key == "tok-stale":
                raise _real_401_error()
            return ProviderTurnResult(output=f"unary:{self._key}")

        def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
            del request
            if self._key == "tok-stale":
                raise _real_401_error()
            yield ProviderDelta(channel="text", text=f"stream:{self._key}")
            yield ProviderDone(done_reason="stop")

    monkeypatch.setattr(dispatch_mod, "_materialize", lambda name, entry: _StubAdapter(getattr(entry, "api_key", None)))

    raw = {"anthropic": {"api_key": "tok-stale", "base_url": "https://api.anthropic.com", "auth_header": "Authorization"}}

    # Stream path
    stream_configs = provider_configs({"providers": raw})
    stream_refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms + 3_600_000)},
        raw_providers=raw,
        initial_configs=stream_configs,
        clock_ms=lambda: now_ms,
    )
    reg_stream = RegisteredProvider("anthropic", stream_configs, oauth_refresher=stream_refresher)
    events = list(reg_stream.stream_turn(_request()))
    assert any(ev.kind == "delta" and ev.text == "stream:tok-peer-rotated" for ev in events)
    assert refresh_calls == 0

    # Non-streaming propose_turn path
    unary_configs = provider_configs({"providers": raw})
    unary_refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms + 3_600_000)},
        raw_providers=raw,
        initial_configs=unary_configs,
        clock_ms=lambda: now_ms,
    )
    reg_unary = RegisteredProvider("anthropic", unary_configs, oauth_refresher=unary_refresher)
    result = reg_unary.propose_turn(_request())
    assert result.output == "unary:tok-peer-rotated"
    assert refresh_calls == 0


def test_reactive_401_stops_after_one_retry_when_refreshed_token_still_401(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileCredentialStore(tmp_path / "auth.json")
    now_ms = 1_000_000
    store.put("anthropic", OAuthCredential(access="tok-new-also-bad", refresh="ref-1", expires=now_ms + 3_600_000))

    seen_keys: list[str | None] = []

    class _Always401Adapter(StreamableTurnProvider):
        configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"
        name = "anthropic"

        def __init__(self, key: str | None) -> None:
            self._key = key

        def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
            del request
            seen_keys.append(self._key)
            raise provider_execution_error_from_payload(
                provider_name="anthropic",
                model_name="m",
                payload={"status_code": 401, "message": "still unauthorized"},
            )

        def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
            del request
            seen_keys.append(self._key)
            raise provider_execution_error_from_payload(
                provider_name="anthropic",
                model_name="m",
                payload={"status_code": 401, "message": "still unauthorized"},
            )
            yield  # pragma: no cover

    monkeypatch.setattr(dispatch_mod, "_materialize", lambda name, entry: _Always401Adapter(getattr(entry, "api_key", None)))
    raw = {"anthropic": {"api_key": "tok-old", "base_url": "https://api.anthropic.com", "auth_header": "Authorization"}}

    configs = provider_configs({"providers": raw})
    refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms + 3_600_000)},
        raw_providers=raw,
        initial_configs=configs,
        clock_ms=lambda: now_ms,
    )
    reg = RegisteredProvider("anthropic", configs, oauth_refresher=refresher)

    with pytest.raises(ProviderExecutionError) as exc_info:
        reg.propose_turn(_request())
    assert (exc_info.value.details or {}).get("status_code") == 401
    assert seen_keys == ["tok-old", "tok-new-also-bad"]

    seen_keys.clear()
    configs2 = provider_configs({"providers": raw})
    refresher2 = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms + 3_600_000)},
        raw_providers=raw,
        initial_configs=configs2,
        clock_ms=lambda: now_ms,
    )
    reg2 = RegisteredProvider("anthropic", configs2, oauth_refresher=refresher2)
    with pytest.raises(ProviderExecutionError) as exc_info2:
        list(reg2.stream_turn(_request()))
    assert (exc_info2.value.details or {}).get("status_code") == 401
    assert seen_keys == ["tok-old", "tok-new-also-bad"]


def test_failed_mid_session_refresh_redacts_secrets_and_fails_visibly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileCredentialStore(tmp_path / "auth.json")
    now_ms = 2_000_000
    store.put("anthropic", OAuthCredential(access="super-secret-access-token", refresh="ref-dead", expires=now_ms - 10))

    def _boom(cred: OAuthCredential) -> OAuthCredential:
        raise RuntimeError(f"invalid_grant while refreshing {cred.access}")

    monkeypatch.setitem(oauth_flows.FLOWS, "anthropic", SimpleNamespace(provider_id="anthropic", refresh=_boom))

    raw = {"anthropic": {"api_key": "super-secret-access-token", "base_url": "https://api.anthropic.com"}}
    initial_configs = provider_configs({"providers": raw})
    refresher = OAuthSessionRefresher(
        store=store,
        tracks={"anthropic": _OAuthProviderTrack(expires=now_ms - 10)},
        raw_providers=raw,
        initial_configs=initial_configs,
        clock_ms=lambda: now_ms,
    )
    reg = RegisteredProvider("anthropic", initial_configs, oauth_refresher=refresher)

    with pytest.raises(ProviderExecutionError) as exc_info:
        reg.propose_turn(_request())
    assert exc_info.value.kind == "missing_auth"
    assert "super-secret-access-token" not in exc_info.value.message
    assert "voidcode auth login anthropic" in exc_info.value.message


def test_admit_live_injects_oauth_refresh_only_when_live_and_never_into_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    future_ms = 9_999_999_999_999
    AuthStore(auth_path()).put("anthropic", OAuthCredential(access="tok-live", refresh="ref-live", expires=future_ms))

    cfg = parse_config({"providers": {"anthropic": {}}})
    live = admit_live(cfg, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-live", use_environment=True)
    providers_plugin = next(p for p in live.plugins if p.plugin_id == "providers")
    assert "oauth_refresh" in providers_plugin.config
    oauth_refresh = providers_plugin.config.get("oauth_refresh")
    assert isinstance(oauth_refresh, Mapping)
    oauth_providers = oauth_refresh.get("providers")
    assert isinstance(oauth_providers, Mapping)
    assert "anthropic" in oauth_providers
    # Never leaked into revision payload or snapshot plugins record!
    assert "oauth_refresh" not in str(live.revision_payload)
    private_plugins = live.private_snapshot["plugins"]
    assert "oauth_refresh" not in str(private_plugins)

    # Recorded admission (use_environment=False) never touches auth.json or injects oauth_refresh.
    recorded = admit_live(cfg, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-rec", use_environment=False)
    rec_providers = next(p for p in recorded.plugins if p.plugin_id == "providers")
    assert "oauth_refresh" not in rec_providers.config
