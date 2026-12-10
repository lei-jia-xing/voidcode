"""``voidcode auth`` CLI: login prompts without echo, logout idempotence, check exit codes."""

from __future__ import annotations

import getpass
import json
from pathlib import Path

import pytest

from voidcode.auth_store import AuthStore, auth_path
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.cli import main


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
    assert AuthStore(auth_path(state)).read("anthropic") is not None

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


def test_login_rejects_empty_key_without_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    _prompt_key(monkeypatch, "   ")
    assert main(_args(workspace, state, "auth", "login", "openai")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"
    assert not auth_path(state).exists()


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
    assert not auth_path(state).exists()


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
    path = auth_path(state)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    assert main(_args(workspace, state, "auth", "check", "anthropic")) == 2
    (checked,) = _json_lines(capsys)
    assert checked["status"] == "invalid"

    _prompt_key(monkeypatch, "sk-login-secret")
    assert main(_args(workspace, state, "auth", "login", "anthropic")) == 1
    (result,) = _json_lines(capsys)
    assert result["status"] == "failed"
    assert path.read_text(encoding="utf-8") == "{not json"
