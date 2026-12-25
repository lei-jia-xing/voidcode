"""Operator-visible transport diagnostics use only loopback and fake credentials."""

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest
from openai import APIConnectionError, APITimeoutError

from tests.fixtures.core_factory import loopback_server
from tests.provider_loopback import openai_response
from voidcode.capabilities.providers.native.openai_wire import api_error_payload
from voidcode.config import dumps_toml


def _failed_run(workspace: Path, state: Path, port: int) -> subprocess.CompletedProcess[str]:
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
    return subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--text", "run", "test"],
        input="",
        capture_output=True,
        text=True,
        timeout=35,
    )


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
        try:
            r = _failed_run(workspace, tmp_path / "state", port)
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
            assert "Could not connect" in r.stderr and "server is listening" in r.stderr and "base_url" in r.stderr
            assert "timeout" not in r.stderr.lower()


def test_real_cli_distinguishes_disconnect_after_post_from_refused_connection(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    requests: list[tuple[str, bytes]] = []

    class _Disconnect(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            # Read the complete request and close without any response headers.
            requests.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))

    with ThreadingHTTPServer(("127.0.0.1", 0), _Disconnect) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            r = _failed_run(workspace, tmp_path / "state", server.server_port)
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert r.returncode == 1, (r.stdout, r.stderr)
        assert len(requests) == 2
        assert all(path == "/v1/chat/completions" and json.loads(body)["model"] == "test" for path, body in requests)
        assert f"127.0.0.1:{server.server_port}" in r.stderr
        assert "Transport failed while contacting" in r.stderr and "server and proxy logs" in r.stderr
        assert "Could not connect" not in r.stderr and "timeout" not in r.stderr.lower()
        assert r.stderr.count("attempt 2/2") == 1 and "2 attempts" in r.stderr
        assert "private-fake-key-to-redact" not in r.stderr


def test_sdk_network_diagnostics_never_project_credentials_paths_or_query() -> None:
    req = httpx2.Request(
        "POST",
        "https://private-user:private-pass@[::1]:8443/private-path?token=private-query",
        headers={"Authorization": "Bearer private-header"},
        extensions={"timeout": {"connect": 0.25}},
    )
    for cause in (
        None,
        httpx2.ConnectError,
        httpx2.ReadError,
        httpx2.WriteError,
        httpx2.RemoteProtocolError,
        httpx2.ProxyError,
        httpx2.ConnectTimeout,
    ):
        error = APITimeoutError(req) if cause is httpx2.ConnectTimeout else APIConnectionError(request=req, message="private-raw-exception")
        if cause is not None:
            error.__cause__ = cause("private-nested-exception", request=req)
        report = json.dumps(api_error_payload(error))
        assert "[::1]:8443" in report and "private" not in report
        if isinstance(error, APITimeoutError):
            assert "0.25s" in report and "connecting to" in report
        elif cause is httpx2.ConnectError:
            assert "Could not connect" in report and "timeout" not in report
        else:
            assert "Transport failed while contacting" in report and "timeout" not in report
