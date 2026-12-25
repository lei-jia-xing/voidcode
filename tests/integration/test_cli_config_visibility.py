"""The file an operator edited is not necessarily the generation serving turns."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


def test_doctor_and_run_distinguish_pending_routing_until_explicit_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    cfg = ws / "voidcode.toml"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    def configure(port: int, model: str) -> None:
        cfg.write_text(
            dumps_toml(
                {
                    "model": {"model": f"endpoint/{model}"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "private-fake-test-key", "base_url": f"http://127.0.0.1:{port}/v1"}},
                }
            )
        )

    def cli(*args: str) -> tuple[dict, str]:
        result = subprocess.run(
            [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "--json", *args],
            input="",
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert "private-fake-test-key" not in result.stderr + result.stdout
        return json.loads(result.stdout), result.stderr

    def check() -> dict:
        report, _ = cli("doctor")
        return next(item for item in report["checks"] if item["name"] == "active_config")

    ok = openai_response(message={"role": "assistant", "content": "ok"}, finish="stop")
    with loopback_server([ok, ok]) as a, loopback_server([ok]) as b:
        configure(a.server_port, "a")
        first, err = cli("run", "first", "--session", "one")
        assert "pending" not in err
        assert check()["status"] == "ok"
        # Even a change of endpoint under the same model name must be visible.
        configure(b.server_port, "a")
        assert check()["status"] == "warn"
        configure(b.server_port, "b")
        warning = check()
        assert warning["status"] == "warn"
        assert "endpoint/a" in warning["summary"] and "endpoint/b" in warning["summary"]
        assert "/reload" in warning["hint"]
        _, err = cli("run", "second", "--session", "two")
        assert "endpoint/a" in err and "endpoint/b" in err
        assert [request["model"] for request in a.requests] == ["a", "a"]
        assert not b.requests

        reload, _ = cli("rpc", "invoke", "two", "reload", "--expected-revision", first["revision_id"])
        assert reload["status"] == "ok" and reload["data"]["activated"], reload
        assert check()["status"] == "ok"
        _, err = cli("run", "third", "--session", "three")
        assert "pending" not in err
        assert [request["model"] for request in b.requests] == ["b"]
        cfg.write_text("[invalid")
        failed = subprocess.run(
            [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "--json", "doctor"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert failed.returncode == 1
        checks = {item["name"]: item for item in json.loads(failed.stdout)["checks"]}
        assert checks["config"]["status"] == "error"
        assert "endpoint/b" in checks["active_config"]["summary"]
