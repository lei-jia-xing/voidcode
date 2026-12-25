"""Operator-visible transport diagnostics use only loopback and fake credentials."""

import json
import socket
import subprocess
import sys
import threading
from pathlib import Path

import httpx2
import pytest
from openai import APIConnectionError, APITimeoutError

from tests.fixtures.core_factory import loopback_server
from tests.provider_loopback import openai_response
from voidcode.capabilities.providers.native.openai_wire import api_error_payload
from voidcode.config import dumps_toml


@pytest.mark.parametrize("timeout", [False, True], ids=["refused", "slow-reader"])
def test_real_cli_reports_retry_and_endpoint_without_credentials(tmp_path: Path, timeout: bool) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    release = threading.Event()
    ok = openai_response(message={"role": "assistant", "content": "late"}, finish="stop")
    with loopback_server([]) as server, socket.socket() as unused:

        def wait_for_release(_request: dict[str, object], _index: int) -> dict[str, object]:
            release.wait(10)
            return ok

        server.before_reply = wait_for_release
        unused.bind(("127.0.0.1", 0))
        port = server.server_port if timeout else unused.getsockname()[1]
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test"},
                    "providers": {
                        "endpoint": {
                            "base_url": f"http://127.0.0.1:{port}/v1",
                            "api_key": "private-fake-key-to-redact",
                            "timeout_seconds": 0.2,
                            "retry": {"max_attempts": 2, "backoff_base_seconds": 0.01, "backoff_cap_seconds": 0.01},
                        }
                    },
                }
            )
        )
        try:
            r = subprocess.run(
                [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(tmp_path / "state"), "--text", "run", "test"],
                input="",
                capture_output=True,
                text=True,
                timeout=35,
            )
        finally:
            release.set()
        assert r.returncode == 1, (r.stdout, r.stderr)
        assert "endpoint/test" in r.stderr and f"127.0.0.1:{port}" in r.stderr
        assert r.stderr.count("attempt 2/2") == 1
        assert "2 attempts" in r.stderr and "private-fake-key-to-redact" not in r.stderr
        if timeout:
            assert "0.2s" in r.stderr and "waiting for a response" in r.stderr and "timeout_seconds" in r.stderr
            assert len(server.requests) == 2
        else:
            assert "server is listening" in r.stderr and "base_url" in r.stderr and "connect timeout: 0.2s" in r.stderr


def test_sdk_network_diagnostics_never_project_credentials_paths_or_query() -> None:
    req = httpx2.Request(
        "POST",
        "https://private-user:private-pass@[::1]:8443/private-path?token=private-query",
        headers={"Authorization": "Bearer private-header"},
        extensions={"timeout": {"connect": 0.25}},
    )
    for error in (APIConnectionError(request=req, message="private-raw-exception"), APITimeoutError(req)):
        error.__cause__ = httpx2.ConnectTimeout("private-nested-exception", request=req)
        report = json.dumps(api_error_payload(error))
        assert "[::1]:8443" in report and "private" not in report
        if isinstance(error, APITimeoutError):
            assert "0.25s" in report and "connecting to" in report
