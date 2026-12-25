"""Stored provider credentials: store round-trips, validation, and admission precedence."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.narrowing import as_mapping, at_path
from tests.provider_loopback import openai_response
from voidcode.auth_store import AuthStore, auth_path
from voidcode.capabilities.providers.native.credentials import ApiKeyCredential, AuthStoreError, OAuthCredential
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import dumps_toml, parse_config, resolve_providers


@pytest.fixture(autouse=True)
def _global_auth_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The auth store is machine-global; isolate it under this test's XDG root."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch, *provider_ids: str) -> None:
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    for provider_id in provider_ids:
        monkeypatch.delenv(f"{provider_id.upper().replace('-', '_')}_API_KEY", raising=False)


def test_api_key_credential_round_trip_and_listing(tmp_path: Path) -> None:
    path = auth_path()
    store = AuthStore(path)
    store.put("Anthropic", ApiKeyCredential(key="sk-stored", env={"ANTHROPIC_REGION": "eu"}))
    assert store.read("anthropic") == ApiKeyCredential(key="sk-stored", env={"ANTHROPIC_REGION": "eu"})
    assert [(info.provider_id, info.type) for info in store.list()] == [("anthropic", "api_key")]
    assert "sk-stored" not in repr(store.read("anthropic"))


def test_auth_store_is_global_across_workspaces(tmp_path: Path) -> None:
    # The pi-style global store lives at <XDG_STATE_HOME>/voidcode/auth.json,
    # never inside a workspace state directory: a login made for one
    # workspace is readable without any workspace/state-dir context.
    expected = tmp_path / "xdg" / "voidcode" / "auth.json"
    assert auth_path() == expected
    AuthStore(auth_path()).put("deepseek", ApiKeyCredential(key="global-key"))
    assert expected.is_file()
    assert AuthStore(auth_path()).read("deepseek") == ApiKeyCredential(key="global-key")
    assert not (tmp_path / "state").exists()


def test_oauth_credential_round_trip_preserves_extra_fields(tmp_path: Path) -> None:
    store = AuthStore(auth_path())
    credential = OAuthCredential(access="acc", refresh="", expires=2**53, extra={"account_id": "acct-1"})
    store.put("openrouter", credential)
    assert store.read("openrouter") == credential


def test_store_writes_private_file_with_owner_only_mode(tmp_path: Path) -> None:
    path = auth_path()
    AuthStore(path).put("anthropic", ApiKeyCredential(key="sk-stored"))
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


def test_modify_returning_none_leaves_entry_unchanged(tmp_path: Path) -> None:
    store = AuthStore(auth_path())
    assert store.modify("anthropic", lambda _current: None) is None
    assert not store.path.exists()
    store.put("anthropic", ApiKeyCredential(key="sk-stored"))
    assert store.modify("anthropic", lambda _current: None) == ApiKeyCredential(key="sk-stored")
    assert store.read("anthropic") == ApiKeyCredential(key="sk-stored")


def test_delete_is_idempotent(tmp_path: Path) -> None:
    store = AuthStore(auth_path())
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
    path = auth_path()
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
    _clear_provider_env(monkeypatch, "minimax-cn")
    with pytest.raises(ValueError, match="provider 'minimax-cn'"):
        resolve_providers(
            parse_config({"providers": {"minimax-cn": {}}}),
            stored_credentials={"minimax-cn": OAuthCredential(access="acc", refresh="ref", expires=1)},
        )


@pytest.mark.parametrize("provider", ["anthropic", "kimi-code"])
def test_stored_oauth_bearer_providers_resolve_with_auth_header(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    _clear_provider_env(monkeypatch, provider)
    providers = resolve_providers(
        parse_config({"providers": {provider: {}}}),
        stored_credentials={provider: OAuthCredential(access="acc", refresh="ref", expires=1)},
    )
    resolved = as_mapping(providers[provider], what=provider)
    assert resolved["api_key"] == "acc"
    assert resolved["auth_header"] == "Authorization"


def test_stored_oauth_openai_pins_responses_unless_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "openai")
    stored = {"openai": OAuthCredential(access="acc", refresh="ref", expires=1)}
    resolved = as_mapping(resolve_providers(parse_config({"providers": {"openai": {}}}), stored_credentials=stored)["openai"], what="openai")
    assert resolved["api_key"] == "acc"
    assert resolved["api"] == "responses"
    assert resolved["store"] is False
    assert resolved["stream_only"] is True
    explicit_chat = as_mapping(
        resolve_providers(parse_config({"providers": {"openai": {"api": "chat_completions"}}}), stored_credentials=stored)["openai"], what="openai"
    )
    assert explicit_chat["api"] == "chat_completions"
    assert "store" not in explicit_chat
    assert "stream_only" not in explicit_chat
    explicit_store = as_mapping(
        resolve_providers(parse_config({"providers": {"openai": {"store": True, "stream_only": False}}}), stored_credentials=stored)["openai"],
        what="openai",
    )
    assert explicit_store["api"] == "responses"
    assert explicit_store["store"] is True
    assert explicit_store["stream_only"] is False


def test_stored_oauth_flat_providers_use_access_as_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "xai", "openrouter")
    stored = {
        "xai": OAuthCredential(access="acc-xai", refresh="ref", expires=1),
        "openrouter": OAuthCredential(access="sk-or", refresh="", expires=2**53 - 1),
    }
    providers = resolve_providers(parse_config({"providers": {"xai": {}, "openrouter": {}}}), stored_credentials=stored)
    assert as_mapping(providers["xai"], what="xai")["api_key"] == "acc-xai"
    assert as_mapping(providers["openrouter"], what="openrouter")["api_key"] == "sk-or"


def test_stored_copilot_oauth_derives_base_url_from_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "github-copilot")
    token = "tid=1;exp=2;proxy-ep=proxy.enterprise.example.com;"
    providers = resolve_providers(
        parse_config({"providers": {"github-copilot": {}}}),
        stored_credentials={"github-copilot": OAuthCredential(access=token, refresh="gho_x", expires=1)},
    )
    resolved = as_mapping(providers["github-copilot"], what="github-copilot")
    assert resolved["auth"] == {"method": "oauth", "token": token}
    assert resolved["base_url"] == "https://api.enterprise.example.com"


def test_stored_key_for_custom_provider_uses_toml_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "my-gateway")
    providers = resolve_providers(
        parse_config({"providers": {"my-gateway": {"base_url": "http://127.0.0.1:4000/v1"}}}),
        stored_credentials={"my-gateway": ApiKeyCredential(key="stored-key")},
    )
    assert providers["my-gateway"] == {"api_key": "stored-key", "base_url": "http://127.0.0.1:4000/v1"}


def test_google_vertex_resolves_like_google_with_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode.capabilities.providers.dispatch import provider_configs

    _clear_provider_env(monkeypatch, "google-vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_API_KEY", "vertex-key")
    providers = resolve_providers(parse_config({"providers": {"google-vertex": {"project": "p1", "region": "us-central1"}}}))
    resolved = as_mapping(providers["google-vertex"], what="google-vertex")
    assert resolved["api_key"] == "vertex-key"
    configs = provider_configs({"providers": providers})
    entry = configs.entry("google-vertex")
    assert entry is not None and entry.auth is not None  # type: ignore[attr-defined]
    assert entry.auth.method == "api_key" and entry.auth.api_key == "vertex-key"
    assert entry.project == "p1"


def test_local_engine_row_resolves_keyless_from_toml_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "ollama")
    providers = resolve_providers(parse_config({"providers": {"ollama": {}}}))
    assert providers["ollama"] == {"api_key": None, "base_url": "http://127.0.0.1:11434/v1"}


def test_live_admission_captures_stored_key_but_recorded_admission_ignores_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode.bootstrap import admit_live, bundled_sources

    _clear_provider_env(monkeypatch, "anthropic")
    AuthStore(auth_path()).put("anthropic", ApiKeyCredential(key="stored-key"))
    config = parse_config({"providers": {"anthropic": {}}})

    live = admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-live")
    live_snapshot = as_mapping(at_path(live.private_snapshot, "providers", "anthropic"), what="live anthropic snapshot")
    assert live_snapshot["api_key"] == "stored-key"

    recorded = admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-recorded", use_environment=False)
    recorded_snapshot = as_mapping(at_path(recorded.private_snapshot, "providers", "anthropic"), what="recorded anthropic snapshot")
    assert recorded_snapshot["api_key"] is None


def test_provider_env_vars_excludes_endpoint_base_url() -> None:
    from voidcode.config import provider_env_vars

    # ENDPOINT_BASE_URL names a base URL, never a credential source.
    assert "ENDPOINT_BASE_URL" not in provider_env_vars("endpoint")
    assert provider_env_vars("endpoint")
    assert provider_env_vars("no-such-provider") == ()


def test_auth_check_endpoint_base_url_alone_is_not_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from voidcode._cli_commands import _auth_check

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ENDPOINT_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.delenv("ENDPOINT_API_KEY", raising=False)
    assert _auth_check(tmp_path, "endpoint") == 1
    assert json.loads(capsys.readouterr().out)["status"] == "not_ready"


def test_auth_reports_match_actual_endpoint_wire_credential_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_env(monkeypatch, "endpoint")
    monkeypatch.setenv("ENDPOINT_API_KEY", "fake-environment-key")
    store = AuthStore(auth_path())
    store.put("endpoint", ApiKeyCredential(key="fake-stored-key"))
    replies = [openai_response(message={"role": "assistant", "content": "OK"}, finish="stop") for _ in range(4)]
    with loopback_server(replies) as server:
        cases = (
            ({"api_key": "fake-config-key"}, "ready", "voidcode.toml", 0, "Bearer fake-config-key"),
            ({"api_key": False}, "not_ready", "voidcode.toml (api_key=false)", 1, None),
            ({}, "ready", "stored credential", 0, "Bearer fake-stored-key"),
            ({}, "ready", "ENDPOINT_API_KEY", 0, "Bearer fake-environment-key"),
        )
        for index, (extra, expected_status, source, code, authorization) in enumerate(cases):
            if index == 3:
                assert store.delete("endpoint")
            workspace = tmp_path / f"workspace-{index}"
            workspace.mkdir()
            state = tmp_path / f"state-{index}"
            entry = {"base_url": f"http://127.0.0.1:{server.server_port}/v1", **extra}
            (workspace / "voidcode.toml").write_text(
                dumps_toml(
                    {
                        "model": {"model": "endpoint/exact-model"},
                        "providers": {"endpoint": entry},
                        "plugins": bundled_plugin_config("providers"),
                    }
                ),
                encoding="utf-8",
            )

            def run(workspace: Path, state: Path, *args: str, mode: str = "--json") -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "voidcode",
                        mode,
                        "-C",
                        str(workspace),
                        "--state-dir",
                        str(state),
                        *args,
                    ],
                    input="",
                    capture_output=True,
                    encoding="utf-8",
                    timeout=30,
                )

            check = run(workspace, state, "auth", "check", "endpoint")
            report = run(workspace, state, "auth", "status")
            assert check.returncode == code and report.returncode == 0
            payload = json.loads(check.stdout)
            assert payload["status"] == expected_status and payload["source"] == source
            listed = next(row for row in json.loads(report.stdout)["providers"] if row["provider"] == "endpoint")
            assert listed["status"] == expected_status and listed["source"] == source and listed["exit_code"] == code
            assert all(
                secret not in check.stdout + check.stderr + report.stdout + report.stderr
                for secret in ("fake-config-key", "fake-stored-key", "fake-environment-key")
            )
            if index == 1:
                human_check = run(workspace, state, "auth", "check", "endpoint", mode="--text")
                human_status = run(workspace, state, "auth", "status", mode="--text")
                assert human_check.returncode == 1 and human_status.returncode == 0
                assert "api_key=false" in human_check.stdout and "API key explicitly disabled" in human_check.stdout
                assert "api_key=false" in human_status.stdout
                assert "stored credential" not in human_check.stdout + human_status.stdout
            assert len(server.requests) == index and not state.exists()
            result = run(workspace, state, "run", "probe")
            assert result.returncode == 0, (result.stdout, result.stderr)
            assert json.loads(result.stdout)["status"] == "completed"
            assert len(server.requests) == index + 1
            headers = {key.lower(): value for key, value in server.request_headers[-1].items()}
            assert headers.get("authorization") == authorization


@pytest.mark.parametrize(
    ("provider", "entry", "expected_code", "expected_type"),
    [
        ("openai", {"api_key": "fake-explicit"}, 0, "api_key"),
        ("openai", {"api_key": False}, 1, None),
        ("google", {"auth": {"method": "oauth", "access_token": "fake-explicit"}}, 0, "oauth"),
        ("google", {"api_key": False, "auth": {"method": "oauth", "access_token": "fake-explicit"}}, 0, "oauth"),
    ],
)
def test_auth_check_does_not_refresh_shadowed_expired_oauth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider: str,
    entry: dict[str, object],
    expected_code: int,
    expected_type: str | None,
) -> None:
    from voidcode._cli_commands import _auth_check, _auth_status
    from voidcode.capabilities.providers.native import oauth_flows

    _clear_provider_env(monkeypatch, provider)
    AuthStore(auth_path()).put(provider, OAuthCredential(access="fake-old", refresh="fake-refresh", expires=1))
    (tmp_path / "voidcode.toml").write_text(dumps_toml({"providers": {provider: entry}}), encoding="utf-8")
    before = auth_path().read_bytes()
    refreshes: list[str] = []

    def refresh(_store: object, name: str, **_kwargs: object) -> OAuthCredential:
        refreshes.append(name)
        return OAuthCredential(access="fake-new", refresh="fake-refresh", expires=10**14)

    monkeypatch.setattr(oauth_flows, "refresh_credential", refresh)
    assert _auth_check(tmp_path, provider) == expected_code
    result = json.loads(capsys.readouterr().out)
    assert result["type"] == expected_type and result["source"].startswith("voidcode.toml")
    assert _auth_status(tmp_path) == 0
    listed = next(row for row in json.loads(capsys.readouterr().out)["providers"] if row["provider"] == provider)
    assert listed["type"] == expected_type and listed["source"] == result["source"]
    assert refreshes == [] and auth_path().read_bytes() == before

    # Removing the explicit override restores the normal active OAuth check;
    # offline status remains a read-only report, while check may refresh.
    (tmp_path / "voidcode.toml").write_text(dumps_toml({"providers": {provider: {}}}), encoding="utf-8")
    assert _auth_status(tmp_path) == 0
    capsys.readouterr()
    assert refreshes == []
    assert _auth_check(tmp_path, provider) == 0
    effective = json.loads(capsys.readouterr().out)
    assert effective["type"] == "oauth" and effective["source"] == "stored credential"
    assert refreshes == [provider]
