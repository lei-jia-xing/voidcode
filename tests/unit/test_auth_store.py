"""Stored provider credentials: store round-trips, validation, and admission precedence."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.narrowing import as_mapping, at_path
from voidcode.auth_store import ApiKeyCredential, AuthStore, AuthStoreError, OAuthCredential, auth_path
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import parse_config, resolve_providers


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch, *provider_ids: str) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    for provider_id in provider_ids:
        monkeypatch.delenv(f"{provider_id.upper().replace('-', '_')}_API_KEY", raising=False)


def test_api_key_credential_round_trip_and_listing(tmp_path: Path) -> None:
    path = auth_path(tmp_path / "state")
    store = AuthStore(path)
    store.put("Anthropic", ApiKeyCredential(key="sk-stored", env={"ANTHROPIC_REGION": "eu"}))
    assert store.read("anthropic") == ApiKeyCredential(key="sk-stored", env={"ANTHROPIC_REGION": "eu"})
    assert [(info.provider_id, info.type) for info in store.list()] == [("anthropic", "api_key")]
    assert "sk-stored" not in repr(store.read("anthropic"))


def test_oauth_credential_round_trip_preserves_extra_fields(tmp_path: Path) -> None:
    store = AuthStore(auth_path(tmp_path / "state"))
    credential = OAuthCredential(access="acc", refresh="", expires=2**53, extra={"account_id": "acct-1"})
    store.put("openrouter", credential)
    assert store.read("openrouter") == credential


def test_store_writes_private_file_with_owner_only_mode(tmp_path: Path) -> None:
    path = auth_path(tmp_path / "state")
    AuthStore(path).put("anthropic", ApiKeyCredential(key="sk-stored"))
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


def test_modify_returning_none_leaves_entry_unchanged(tmp_path: Path) -> None:
    store = AuthStore(auth_path(tmp_path / "state"))
    assert store.modify("anthropic", lambda _current: None) is None
    assert not store.path.exists()
    store.put("anthropic", ApiKeyCredential(key="sk-stored"))
    assert store.modify("anthropic", lambda _current: None) == ApiKeyCredential(key="sk-stored")
    assert store.read("anthropic") == ApiKeyCredential(key="sk-stored")


def test_delete_is_idempotent(tmp_path: Path) -> None:
    store = AuthStore(auth_path(tmp_path / "state"))
    assert store.delete("anthropic") is False
    store.put("anthropic", ApiKeyCredential(key="sk-stored"))
    assert store.delete("anthropic") is True
    assert store.delete("anthropic") is False
    assert store.read("anthropic") is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '["anthropic"]',
        '{"anthropic": "sk-stored"}',
        '{"anthropic": {"type": "password", "key": "x"}}',
        '{"anthropic": {"type": "api_key", "key": 7}}',
        '{"anthropic": {"type": "api_key", "key": "x", "token": "y"}}',
        '{"anthropic": {"type": "api_key", "key": "x", "env": {"A": 1}}}',
        '{"google": {"type": "oauth", "access": "", "refresh": "r", "expires": 1}}',
        '{"google": {"type": "oauth", "access": "a", "refresh": "r", "expires": "soon"}}',
        '{"google": {"type": "oauth", "access": "a", "refresh": "r", "expires": true}}',
        '{"Bad Provider": {"type": "api_key", "key": "x"}}',
        '{"Anthropic": {"type": "api_key", "key": "x"}, "anthropic": {"type": "api_key", "key": "y"}}',
    ],
)
def test_malformed_store_fails_visibly(tmp_path: Path, content: str) -> None:
    path = auth_path(tmp_path / "state")
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(AuthStoreError):
        AuthStore(path).read_all()


def test_stored_key_beats_environment_and_generic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "environment-key")
    stored = {"anthropic": ApiKeyCredential(key="stored-key")}
    providers = resolve_providers(parse_config({"providers": {"anthropic": {}}}), stored_credentials=stored)
    assert as_mapping(providers["anthropic"], what="anthropic")["api_key"] == "stored-key"


def test_explicit_toml_key_and_false_beat_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "anthropic", "deepseek")
    stored = {"anthropic": ApiKeyCredential(key="stored-key"), "deepseek": ApiKeyCredential(key="stored-key")}
    providers = resolve_providers(
        parse_config({"providers": {"anthropic": {"api_key": "toml-key"}, "deepseek": {"api_key": False}}}),
        stored_credentials=stored,
    )
    assert as_mapping(providers["anthropic"], what="anthropic")["api_key"] == "toml-key"
    assert as_mapping(providers["deepseek"], what="deepseek")["api_key"] is None


def test_explicit_nested_auth_beats_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "google")
    auth = {"method": "oauth", "access_token": "explicit-token"}
    providers = resolve_providers(
        parse_config({"providers": {"google": {"auth": auth, "base_url": "https://example.invalid"}}}),
        stored_credentials={"google": ApiKeyCredential(key="stored-key")},
    )
    resolved = as_mapping(providers["google"], what="google")
    assert resolved["api_key"] is None
    assert resolved["auth"] == auth


def test_stored_oauth_maps_to_google_native_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "google")
    providers = resolve_providers(
        parse_config({"providers": {"google": {"project": "my-project", "base_url": "https://example.invalid"}}}),
        stored_credentials={"google": OAuthCredential(access="acc", refresh="ref", expires=1)},
    )
    resolved = as_mapping(providers["google"], what="google")
    assert resolved["api_key"] is None
    assert resolved["auth"] == {"method": "oauth", "access_token": "acc"}
    assert resolved["project"] == "my-project"


def test_stored_oauth_without_native_shape_fails_visibly(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "openai")
    with pytest.raises(ValueError, match="stored OAuth credential for provider 'openai'"):
        resolve_providers(
            parse_config({"providers": {"openai": {}}}),
            stored_credentials={"openai": OAuthCredential(access="acc", refresh="ref", expires=1)},
        )


def test_stored_key_for_custom_provider_uses_toml_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "my-gateway")
    providers = resolve_providers(
        parse_config({"providers": {"my-gateway": {"base_url": "http://127.0.0.1:4000/v1"}}}),
        stored_credentials={"my-gateway": ApiKeyCredential(key="stored-key")},
    )
    assert providers["my-gateway"] == {"api_key": "stored-key", "base_url": "http://127.0.0.1:4000/v1"}


def test_live_admission_captures_stored_key_but_recorded_admission_ignores_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode.bootstrap import admit_live, bundled_sources

    _clear_provider_env(monkeypatch, "anthropic")
    state_dir = tmp_path / "state"
    AuthStore(auth_path(state_dir)).put("anthropic", ApiKeyCredential(key="stored-key"))
    config = parse_config({"providers": {"anthropic": {}}})

    live = admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-live", state_dir=state_dir)
    live_snapshot = as_mapping(at_path(live.private_snapshot, "providers", "anthropic"), what="live anthropic snapshot")
    assert live_snapshot["api_key"] == "stored-key"

    recorded = admit_live(
        config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-recorded", use_environment=False, state_dir=state_dir
    )
    recorded_snapshot = as_mapping(at_path(recorded.private_snapshot, "providers", "anthropic"), what="recorded anthropic snapshot")
    assert recorded_snapshot["api_key"] is None
