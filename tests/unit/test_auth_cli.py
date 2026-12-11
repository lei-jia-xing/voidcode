"""``voidcode auth`` CLI: login prompts without echo, logout idempotence, check exit codes."""

from __future__ import annotations

import getpass
import json
import webbrowser
from collections.abc import Iterator
from pathlib import Path

import pytest

from voidcode.auth_store import AuthStore, auth_path
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.cli import main


@pytest.fixture(autouse=True)
def _global_auth_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The auth store is machine-global; isolate it under this test's XDG root."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))


_OPENED_URLS: list[str] = []


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail if a test reaches the real browser opener (a default OAuth login would)."""
    _OPENED_URLS.clear()
    monkeypatch.setattr(webbrowser, "open", lambda url: _OPENED_URLS.append(url) or True)
    yield
    assert _OPENED_URLS == [], f"test attempted a real browser open: {_OPENED_URLS}"


def _args(workspace: Path, state: Path, *rest: str) -> list[str]:
    return ["--workspace", str(workspace), "--state-dir", str(state), *rest]


def _json_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def _prompt_key(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: value)


def test_login_stores_key_without_printing_it_then_check_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    _prompt_key(monkeypatch, "sk-login-secret")

    assert main(_args(workspace, state, "auth", "login", "Anthropic", "--api-key")) == 0
    (result,) = _json_lines(capsys)
    assert result["status"] == "ok"
    assert result["provider"] == "anthropic"
    assert result["method"] == "api_key"
    assert "sk-login-secret" not in json.dumps(result)
    assert AuthStore(auth_path()).read("anthropic") is not None

    assert main(_args(workspace, state, "auth", "check", "anthropic")) == 0
    (checked,) = _json_lines(capsys)
    assert checked == {"status": "ready", "provider": "anthropic", "type": "api_key", "source": "stored credential"}

    assert main(_args(workspace, state, "auth", "logout", "anthropic")) == 0
    (logged_out,) = _json_lines(capsys)
    assert logged_out == {"status": "ok", "provider": "anthropic", "removed": True}
    assert main(_args(workspace, state, "auth", "logout", "anthropic")) == 0
    (logged_out_again,) = _json_lines(capsys)
    assert logged_out_again == {"status": "ok", "provider": "anthropic", "removed": False}

    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(_args(workspace, state, "auth", "check", "anthropic")) == 1
    (missing,) = _json_lines(capsys)
    assert missing["status"] == "not_ready"


def test_oauth_login_stores_credential_without_printing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from voidcode.capabilities.providers.native import oauth_flows
    from voidcode.capabilities.providers.native.oauth_common import OAuthFlowDef

    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    seen: dict[str, object] = {}

    def fake_login(interaction: object, options: object) -> object:
        from voidcode.capabilities.providers.native.credentials import OAuthCredential

        seen["interaction"] = type(interaction).__name__
        seen["options"] = options
        return OAuthCredential(access="acc-secret-token", refresh="ref-secret", expires=4102444800000)

    fake_flow = OAuthFlowDef(provider_id="xai", name="xAI", login=fake_login, refresh=lambda c: c)  # type: ignore[arg-type]
    monkeypatch.setattr(oauth_flows, "get_flow", lambda _provider_id: fake_flow)
    monkeypatch.setattr("webbrowser.open", lambda _url: True)

    assert main(_args(workspace, state, "auth", "login", "xai")) == 0
    (result,) = _json_lines(capsys)
    assert result["method"] == "oauth"
    assert result["provider"] == "xai"
    assert "acc-secret-token" not in json.dumps(result)
    assert "ref-secret" not in json.dumps(result)
    stored = AuthStore(auth_path()).read("xai")
    assert stored is not None and stored.access == "acc-secret-token"
    assert seen["interaction"] == "_CliAuthInteraction"


def test_api_key_flag_bypasses_oauth_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from voidcode.capabilities.providers.native import oauth_flows
    from voidcode.capabilities.providers.native.oauth_common import OAuthFlowDef

    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"

    def fail_login(_interaction: object, _options: object) -> object:
        raise AssertionError("OAuth login must not run with --api-key")

    monkeypatch.setattr(
        oauth_flows,
        "get_flow",
        lambda _p: OAuthFlowDef(provider_id="xai", name="xAI", login=fail_login, refresh=lambda c: c),  # type: ignore[arg-type]
    )
    _prompt_key(monkeypatch, "sk-xai-key")
    assert main(_args(workspace, state, "auth", "login", "xai", "--api-key")) == 0
    (result,) = _json_lines(capsys)
    assert result["method"] == "api_key"
    assert AuthStore(auth_path()).read("xai") is not None


def test_check_refreshes_expired_oauth_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import time as time_module

    from voidcode.capabilities.providers.native import oauth_xai
    from voidcode.capabilities.providers.native.credentials import OAuthCredential

    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    store = AuthStore(auth_path())
    store.put("xai", OAuthCredential(access="acc-old", refresh="ref-old", expires=int(time_module.time() * 1000)))

    def fake_form(url: str, fields: object, **_kwargs: object) -> tuple[int, dict[str, object]]:
        return 200, {"access_token": "acc-new", "refresh_token": "ref-new", "expires_in": 3600}

    monkeypatch.setattr(oauth_xai, "http_form", fake_form)
    assert main(_args(workspace, state, "auth", "check", "xai")) == 0
    (result,) = _json_lines(capsys)
    assert result["status"] == "ready"
    assert result["type"] == "oauth"
    stored = store.read("xai")
    assert stored is not None and stored.access == "acc-new"


def test_login_rejects_empty_key_without_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    _prompt_key(monkeypatch, "   ")
    # --api-key: the default login for openai is the OAuth flow, which must
    # never run unmocked in tests (it would open the real browser).
    assert main(_args(workspace, state, "auth", "login", "openai", "--api-key")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"
    assert not auth_path().exists()


def test_login_rejects_invalid_provider_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _prompt_key(monkeypatch, "sk-unused")
    assert main(_args(workspace, tmp_path / "state", "auth", "login", "Bad Provider!")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"


def test_login_is_refused_when_toml_configures_provider_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text('schema_version = 1\n\n[providers.anthropic]\napi_key = "toml-key"\n', encoding="utf-8")
    state = tmp_path / "state"
    _prompt_key(monkeypatch, "sk-login-secret")
    assert main(_args(workspace, state, "auth", "login", "anthropic")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"
    assert "explicitly in voidcode.toml" in str(result["error"])
    assert not auth_path().exists()


def test_check_reports_environment_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "environment-key")
    assert main(_args(workspace, tmp_path / "state", "auth", "check", "deepseek")) == 0
    (result,) = _json_lines(capsys)
    assert result == {"status": "ready", "provider": "deepseek", "type": "api_key", "source": "DEEPSEEK_API_KEY"}


def test_check_invalid_store_exits_2_and_login_leaves_it_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    path = auth_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    assert main(_args(workspace, state, "auth", "check", "anthropic")) == 2
    (checked,) = _json_lines(capsys)
    assert checked["status"] == "invalid"

    _prompt_key(monkeypatch, "sk-login-secret")
    assert main(_args(workspace, state, "auth", "login", "anthropic", "--api-key")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"
    assert path.read_text(encoding="utf-8") == "{not json"
