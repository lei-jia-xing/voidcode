"""Browser service lifetime, typed actions, and session-scoped resource views."""

from __future__ import annotations

import os
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.fixtures.core_factory import readonly_services
from tests.fixtures.polling import wait_for
from voidcode.capabilities.network import RestrictedNetworkError, resolve_public_ips
from voidcode.core.coverage import project_tool_result
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.core.services import RuntimeServices
from voidcode.plugins.browser import create_plugin
from voidcode.plugins.browser.protocol import validate_url
from voidcode.sdk import AbortSignal
from voidcode.sdk.testing import make_tool_context
from voidcode.sdk.tools import AttachmentOutput, ToolCall, ToolEffect, ToolFailure, ToolSuccess


def _runtime(tmp_path: Path, **config: object) -> PluginRuntime:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sources = tuple(
        PluginSource(plugin_id=name, root=Path("src/voidcode/plugins", name).resolve(), config=config if name == "browser" else {})
        for name in ("files", "browser")
    )
    return PluginRuntime(sources, workspace=workspace, revision_id="test-revision", artifacts_dir=tmp_path / "artifacts")


def _invoke(runtime: PluginRuntime, action: str, *, session_id: str = "one", **args: object):
    context = make_tool_context(workspace=runtime.workspace, session_id=session_id)
    return runtime.invoke(ToolCall("browser", {"action": action, **args}), context=context).result


def _read(runtime: PluginRuntime, path: str, *, session_id: str = "one", **args: object):
    context = make_tool_context(workspace=runtime.workspace, session_id=session_id)
    return runtime.invoke(ToolCall("grep" if "pattern" in args else "read", {"path": path, **args}), context=context, readonly=True).result


def test_browser_admission_and_invalid_calls_are_passive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for config in ({"allow_loopback": 1}, {"extra": True}, {"timeout_seconds": 0}):
        with pytest.raises(ValueError):
            create_plugin(config)
    plugin = create_plugin({"providers": {"not-used": {}}})
    definition = plugin.tools[0].definition
    assert definition.effects == {ToolEffect.EXECUTE, ToolEffect.NETWORK} and definition.replay_policy == "never"
    monkeypatch.setenv("VOIDCODE_ALLOW_LOCAL_NETWORK_FETCH", "1")
    with _runtime(tmp_path) as runtime:
        for action, args in (
            ("snapshot", {}),
            ("click", {"selector": ""}),
            ("fill", {"selector": "input"}),
            ("screenshot", {"selector": "button"}),
            ("eval", {}),
            ("navigate", {"url": "http://127.0.0.1/"}),
        ):
            assert isinstance(_invoke(runtime, action, **args), ToolFailure)
        for uri in ("console://", "netlog://", "netlog://other"):
            assert isinstance(_read(runtime, uri), ToolFailure)
        assert not runtime.processes.list_background(owner="browser", session_id="one")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "data:text/plain,abc",
        "http://user:secret@localhost",
        "https://example.org\\@localhost",
        "http://169.254.169.254/",
        "http://168.63.129.16/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://[::ffff:169.254.169.254]/",
        "http://localhost:99999/",
        "http://[fd00:ec2::254]/",
        "http://100.100.100.200/",
        "http://192.168.1.2/",
        "http://10.1.2.3/",
    ],
)
def test_browser_loopback_switch_does_not_permit_other_local_destinations(url: str) -> None:
    with pytest.raises(ValueError):
        validate_url(url, allow_loopback=True)


def test_loopback_must_be_explicit_and_never_a_dns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate_url("http://[::1]:8000/", allow_loopback=True) == "http://[::1]:8000/"
    assert resolve_public_ips("localhost", allow_loopback=True) == ("127.0.0.1", "::1")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", (ip, 80)) for ip in ("8.8.8.8", "127.0.0.1")])
    with pytest.raises(RestrictedNetworkError):
        resolve_public_ips("example.org", port=80, allow_loopback=True)


def _worker(monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    spawn = RuntimeServices.spawn_query_service_process

    def substitute(services, argv, **kwargs):
        assert argv[1:5] == ["-I", "-u", "-m", "voidcode.plugins.browser.worker"]
        assert kwargs["live_stdio"]
        assert kwargs["persist_stdout"] is False
        return spawn(services, [sys.executable, "-I", "-u", "-c", script, argv[-1]], **kwargs)

    monkeypatch.setattr(RuntimeServices, "spawn_query_service_process", substitute)


def test_browser_missing_optional_dependency_reports_install_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worker(
        monkeypatch,
        """
import runpy, sys
sys.modules['playwright'] = None
runpy.run_module('voidcode.plugins.browser.worker', run_name='__main__')
""",
    )
    with _runtime(tmp_path) as runtime:
        failure = _invoke(runtime, "navigate", url="https://example.org")
        assert isinstance(failure, ToolFailure)
        assert failure.diagnostics.kind == "tool_environment_error"
        assert "playwright install chromium" in failure.error


def test_slow_browser_chunks_share_one_deadline_and_retire_the_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worker(
        monkeypatch,
        """
import sys, time
sys.stdin.readline()
print('{"kind":"page","url":"https://example.org","text":"ready"}')
sys.stdin.readline()
print("console\\tstarted", file=sys.stderr)
for part in ('{"kind":"page",', '"url":"https://example.org",', '"text":"late"}\\n'):
    time.sleep(2.5)
    sys.stdout.write(part)
""",
    )
    with _runtime(tmp_path, timeout_seconds=1) as runtime:
        assert isinstance(_invoke(runtime, "navigate", url="https://example.org"), ToolSuccess)
        failure = _invoke(runtime, "click", selector="#go")
        assert isinstance(failure, ToolFailure) and "timed out" in failure.error
        assert failure.execution.execution_stopped
        assert isinstance(_invoke(runtime, "snapshot"), ToolFailure)
        (job,) = runtime.processes.list_background(owner="browser", session_id="one")
        assert not job.running and Path(job.stdout_path).read_bytes() == b""
        assert "started" in _read(runtime, "console://").output.text


def test_cancel_reused_browser_terminates_the_service_and_never_replays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worker(
        monkeypatch,
        """
import sys, time
sys.stdin.readline()
print('{"kind":"page","url":"https://example.org","text":"ready"}')
sys.stdin.readline()
print("console\\tstarted", file=sys.stderr)
time.sleep(60)
""",
    )
    signal = AbortSignal()
    with _runtime(tmp_path) as runtime, ThreadPoolExecutor(max_workers=1) as pool:
        assert isinstance(_invoke(runtime, "navigate", url="https://example.org"), ToolSuccess)
        context = make_tool_context(workspace=runtime.workspace, session_id="one", abort_signal=signal)
        request = ToolCall("browser", {"action": "click", "selector": "#go"})
        future = pool.submit(runtime.invoke, request, context=context)
        try:
            wait_for(lambda: "started" in _read(runtime, "console://").output.text, what="browser accepting the second action")
        finally:
            signal.set_cancelled(True)
        failure = future.result(timeout=5).result
        assert isinstance(failure, ToolFailure) and failure.execution.execution_stopped
        assert failure.diagnostics.kind == "tool_cancelled"
        assert isinstance(_invoke(runtime, "click", selector="#go"), ToolFailure)
        jobs = runtime.processes.list_background(owner="browser", session_id="one")
        assert len(jobs) == 1 and not jobs[0].running
        assert "started" in _read(runtime, "console://").output.text


def test_capped_browser_logs_report_incomplete_reads_and_searches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worker(
        monkeypatch,
        """
import sys
sys.stdin.readline()
sys.stderr.buffer.write(b"console\\tfirst\\n" + b"console\\tsecond\\n" * 5000 + b"limit\\n")
print('{"kind":"page","url":"https://example.org","text":"ready"}')
sys.stdin.readline()
""",
    )
    with _runtime(tmp_path) as runtime:
        assert isinstance(_invoke(runtime, "navigate", url="https://example.org"), ToolSuccess)
        end = _read(runtime, "console://", offset=5001)
        assert "second" in end.output.text and "log limit reached" in end.output.text
        assert end.output.bounds.truncated and end.output.bounds.partial
        for uri in ("console://", "netlog://"):
            empty = _read(runtime, uri, pattern="absent")
            assert empty.body.match_count == 0 and empty.body.next_offset is None
            assert empty.output.bounds.partial and "log limit reached" in empty.body.partial_reason


class _Website(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://192.0.2.1:8123/blocked")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""
            <h1>Example form</h1><input id="name"><button id="go">Go</button><p id="out"></p>
            <img src="http://192.0.2.2:8123/blocked">
            <script>
                console.log("loaded");
                document.querySelector("#go").onclick = () => {
                    document.querySelector("#out").textContent = "Hello " + document.querySelector("#name").value;
                    console.log("clicked");
                };
            </script>
        """)


@pytest.mark.skipif("PLAYWRIGHT_BROWSERS_PATH" not in os.environ, reason="set PLAYWRIGHT_BROWSERS_PATH to run the real Chromium test")
def test_chromium_navigation_actions_logs_and_screenshot(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    with ThreadingHTTPServer(("127.0.0.1", 0), _Website) as server, _runtime(tmp_path, allow_loopback=True) as runtime:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            first = _invoke(runtime, "navigate", url=base + "/?private=yes#secret")
            assert isinstance(first, ToolSuccess), first
            assert "HTTP 200" in first.output.text and "private" not in first.output.text
            for action, args in (
                ("wait", {"selector": "#go"}),
                ("fill", {"selector": "#name", "text": "World"}),
                ("press", {"selector": "#name", "key": "End"}),
                ("click", {"selector": "#go"}),
            ):
                result = _invoke(runtime, action, **args)
                assert isinstance(result, ToolSuccess), result
            assert "Hello World" in _invoke(runtime, "snapshot").output.text
            screenshot = _invoke(runtime, "screenshot")
            image = screenshot.output
            assert isinstance(image, AttachmentOutput) and image.mime == "image/png"
            ref = image.bounds.reference
            assert ref.bytes > 1000 and isinstance(_read(runtime, ref.uri).output, AttachmentOutput)
            context = make_tool_context(workspace=runtime.workspace, session_id="one")
            with readonly_services(runtime, context, owner="browser") as (_, services):
                summary, images, clipped = project_tool_result(
                    screenshot,
                    max_bytes=2048,
                    artifact_reader=lambda digest, offset, limit: services.read_artifact(digest, offset=offset, limit=limit),
                )
            assert not clipped and ref.uri in summary
            assert len(images) == 1 and images[0].artifact_id == ref.sha256 and images[0].media_type == "image/png"
            (job,) = runtime.processes.list_background(owner="browser", session_id="one")
            assert Path(job.stdout_path).stat().st_size == 0
            assert Path(job.stderr_path).stat().st_size > 0
            assert isinstance(_invoke(runtime, "snapshot", session_id="two"), ToolFailure)
            assert isinstance(_read(runtime, "console://", session_id="two"), ToolFailure)
            assert "clicked" in _read(runtime, "console://", offset=2).output.text
            assert "clicked" in _read(runtime, "console://", pattern="click").output.text
            assert isinstance(_invoke(runtime, "navigate", url=base + "/redirect"), ToolFailure)
            assert isinstance(_invoke(runtime, "close"), ToolSuccess)
            assert isinstance(_invoke(runtime, "snapshot"), ToolFailure)
            network = _read(runtime, "netlog://").output.text
            assert f"200 GET {base}/" in network and "private" not in network and "secret" not in network
            assert "BLOCKED 192.0.2.1" in network and "BLOCKED 192.0.2.2" in network
        finally:
            server.shutdown()
            thread.join(timeout=5)
