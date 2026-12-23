"""Standalone tmux regression suite for VoidCode's inline TUI.

Runs every interactive probe against a local loopback OpenAI-compatible server
(no external API key or network required):

  startup, /model, /palette, /help, /context, !shell, Ctrl+J multiline draft,
  non-empty draft Ctrl+C, 52x20 / 44x18 resize with CJK wrapping, approval gate
  (y allow-once, no request UUID), and mid-stream Esc interrupt.

Usage:
  uv run python scripts/tmux_tui_smoke.py
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml

_MODEL_ID = "endpoint/smoke-model"
_PROBE_FILE = "tmux-probe.txt"
_PROBE_CONTENT = "hello from tmux approval\n"


@dataclass
class _TurnSpec:
    kind: str  # "text" | "tool_write" | "slow_stream"
    text: str = ""
    chunk_delay: float = 0.08
    chunk_count: int = 60


@dataclass
class _LoopbackState:
    turns: list[_TurnSpec] = field(default_factory=list)
    index: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def next_turn(self) -> _TurnSpec:
        with self.lock:
            if self.index < len(self.turns):
                spec = self.turns[self.index]
                self.index += 1
                return spec
            return _TurnSpec(kind="text", text="DEFAULT-OK")


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _start_loopback(state: _LoopbackState) -> tuple[ThreadingHTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = format, args

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/models"):
                self._send_json({"object": "list", "data": [{"id": "smoke-model", "object": "model"}]})
                return
            self.send_response(404)
            self.send_header("Connection", "close")
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            try:
                self._handle_post()
            except Exception as exc:
                print(f"[loopback error] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                self.send_response(500)
                self.end_headers()

        def _handle_post(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
            stream = bool(body.get("stream"))
            spec = state.next_turn()
            created = int(time.time())
            completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"

            if spec.kind == "tool_write":
                tool_call = {
                    "id": "call-write-1",
                    "type": "function",
                    "function": {"name": "write", "arguments": json.dumps({"path": _PROBE_FILE, "content": _PROBE_CONTENT})},
                }
                if stream:
                    self._begin_sse()
                    self._write_sse_chunk(completion_id, created, {"role": "assistant", "content": None}, finish=None)
                    self._write_sse_chunk(
                        completion_id,
                        created,
                        {"tool_calls": [{"index": 0, **tool_call}]},
                        finish=None,
                    )
                    self._write_sse_chunk(completion_id, created, {}, finish="tool_calls")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                self._send_json(
                    {
                        "id": completion_id,
                        "object": "chat.completion",
                        "created": created,
                        "model": "smoke-model",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": None, "tool_calls": [tool_call]},
                                "finish_reason": "tool_calls",
                            }
                        ],
                    }
                )
                return

            if spec.kind == "slow_stream":
                self._begin_sse()
                self._write_sse_chunk(completion_id, created, {"role": "assistant", "content": ""}, finish=None)
                for idx in range(spec.chunk_count):
                    try:
                        self._write_sse_chunk(completion_id, created, {"content": f"SLOW-STREAM-{idx:03d} "}, finish=None)
                    except BrokenPipeError, ConnectionResetError:
                        return
                    time.sleep(spec.chunk_delay)
                try:
                    self._write_sse_chunk(completion_id, created, {}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except BrokenPipeError, ConnectionResetError:
                    return
                return

            if stream:
                self._begin_sse()
                self._write_sse_chunk(completion_id, created, {"role": "assistant", "content": spec.text}, finish=None)
                self._write_sse_chunk(completion_id, created, {}, finish="stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            self._send_json(
                {
                    "id": completion_id,
                    "object": "chat.completion",
                    "created": created,
                    "model": "smoke-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": spec.text},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )

        def _begin_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

        def _write_sse_chunk(self, completion_id: str, created: int, delta: dict[str, Any], *, finish: str | None) -> None:
            self.wfile.write(
                _sse(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": "smoke-model",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                )
            )
            self.wfile.flush()

        def _send_json(self, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, worker


class _TmuxSession:
    def __init__(self, socket_path: Path, session_name: str = "voidcode-smoke") -> None:
        self.socket_path = socket_path
        self.session_name = session_name

    def _cmd(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["tmux", "-S", str(self.socket_path), *args],
            check=False,
            text=True,
            capture_output=True,
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"tmux {' '.join(args)} failed (rc={result.returncode}): {result.stderr.strip()}")
        return result

    def start(self, command: str, *, width: int = 90, height: int = 26) -> None:
        self._cmd("new-session", "-d", "-s", self.session_name, "-x", str(width), "-y", str(height), command)
        self._cmd("set-option", "-t", self.session_name, "remain-on-exit", "on")

    def send_text(self, text: str) -> None:
        self._cmd("send-keys", "-t", self.session_name, "-l", "--", text)

    def send_key(self, *keys: str) -> None:
        self._cmd("send-keys", "-t", self.session_name, *keys)

    def resize(self, width: int, height: int) -> None:
        self._cmd("resize-window", "-t", self.session_name, "-x", str(width), "-y", str(height))

    def capture(self) -> str:
        return self._cmd("capture-pane", "-p", "-t", self.session_name).stdout

    def wait_for(self, needle: str, *, timeout: float = 15.0, desc: str = "") -> str:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            last = self.capture()
            if needle in last:
                return last
            time.sleep(0.05)
        label = desc or f"{needle!r}"
        raise AssertionError(f"timed out waiting for {label} after {timeout}s.\nLast pane:\n{last}")

    def wait_gone(self, needle: str, *, timeout: float = 15.0, desc: str = "") -> str:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            last = self.capture()
            if needle not in last:
                return last
            time.sleep(0.05)
        label = desc or f"{needle!r} to disappear"
        raise AssertionError(f"timed out waiting for {label} after {timeout}s.\nLast pane:\n{last}")

    def wait_pred(self, predicate, *, timeout: float = 15.0, desc: str = "predicate") -> str:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            last = self.capture()
            if predicate(last):
                return last
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {desc} after {timeout}s.\nLast pane:\n{last}")

    def close(self) -> None:
        self._cmd("kill-server", check=False)


def _write_workspace_config(workspace: Path, port: int) -> None:
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    for name in ("providers", "files", "compaction", "exec", "user_shell"):
        plugins[name] = {"enabled": True}
    config: dict[str, object] = {
        "schema_version": 1,
        "model": {"model": _MODEL_ID},
        "policy": {"approval_mode": "ask"},
        "providers": {
            "endpoint": {
                "api_key": "tmux-smoke-key",
                "base_url": f"http://127.0.0.1:{port}/v1",
            }
        },
        "plugins": plugins,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def _run_probe(name: str, fn) -> None:
    started = time.monotonic()
    fn()
    elapsed = (time.monotonic() - started) * 1000.0
    print(f"[PASS] {name} ({elapsed:.0f}ms)")


def main() -> int:
    if shutil.which("tmux") is None:
        print("tmux is required to run scripts/tmux_tui_smoke.py", file=sys.stderr)
        return 2

    state = _LoopbackState(
        turns=[
            _TurnSpec(kind="tool_write"),
            _TurnSpec(kind="text", text="APPROVAL-OK-MARKER"),
            _TurnSpec(kind="slow_stream", chunk_delay=0.08, chunk_count=80),
        ]
    )
    server, worker = _start_loopback(state)

    try:
        with tempfile.TemporaryDirectory(prefix="voidcode-tmux-smoke-") as tmp:
            root = Path(tmp)
            tmux = _TmuxSession(root / "tmux.sock")
            try:
                workspace = root / "workspace"
                state_dir = root / "state"
                home_dir = root / "home"
                workspace.mkdir()
                state_dir.mkdir()
                home_dir.mkdir()
                _write_workspace_config(workspace, server.server_port)

                repo_src = Path(__file__).resolve().parents[1] / "src"
                launch = " ".join(
                    [
                        "env",
                        "-u",
                        "HTTP_PROXY",
                        "-u",
                        "HTTPS_PROXY",
                        "-u",
                        "http_proxy",
                        "-u",
                        "https_proxy",
                        "-u",
                        "ALL_PROXY",
                        "-u",
                        "all_proxy",
                        f"HOME={shlex.quote(str(home_dir))}",
                        f"XDG_CONFIG_HOME={shlex.quote(str(home_dir / 'config'))}",
                        f"XDG_CACHE_HOME={shlex.quote(str(home_dir / 'cache'))}",
                        f"XDG_STATE_HOME={shlex.quote(str(home_dir / 'state'))}",
                        f"PYTHONPATH={shlex.quote(str(repo_src))}",
                        shlex.quote(sys.executable),
                        "-m",
                        "voidcode",
                        "--workspace",
                        shlex.quote(str(workspace)),
                        "--state-dir",
                        shlex.quote(str(state_dir)),
                    ]
                )
                tmux.start(launch, width=90, height=26)

                _run_probe(
                    "startup",
                    lambda: tmux.wait_for("smoke-model", timeout=20.0, desc="hydrated model in statusline"),
                )

                def _probe_model() -> None:
                    tmux.send_text("/model")
                    tmux.send_key("Enter")
                    tmux.wait_pred(
                        lambda pane: "Loading model catalog" in pane or ("Esc" in pane and "Model" in pane),
                        timeout=10.0,
                        desc="/model picker",
                    )
                    tmux.send_key("Escape")
                    tmux.wait_gone("Loading model catalog", timeout=5.0)

                _run_probe("/model", _probe_model)

                def _probe_palette() -> None:
                    tmux.send_text("/palette")
                    tmux.send_key("Enter")
                    tmux.wait_pred(
                        lambda pane: "[ui]" in pane or "[cmd]" in pane or "[view]" in pane,
                        timeout=10.0,
                        desc="/palette badges",
                    )
                    tmux.send_key("Escape")
                    tmux.wait_pred(lambda pane: "[ui]" not in pane and "[cmd]" not in pane, timeout=5.0, desc="/palette close")

                _run_probe("/palette", _probe_palette)

                def _probe_help() -> None:
                    tmux.send_text("/help")
                    tmux.send_key("Enter")
                    tmux.wait_pred(lambda pane: "TUI Controls" in pane or "/help" in pane, timeout=10.0, desc="/help output")

                _run_probe("/help", _probe_help)

                def _probe_context() -> None:
                    tmux.send_text("/context")
                    tmux.send_key("Enter")
                    tmux.wait_pred(
                        lambda pane: "context" in pane.lower() and ("window" in pane.lower() or "Auto" in pane or "token" in pane.lower()),
                        timeout=10.0,
                        desc="/context output",
                    )
                    tmux.send_key("Escape")
                    tmux.wait_gone("Context Usage & Compaction", timeout=5.0, desc="/context close")

                _run_probe("/context", _probe_context)

                def _probe_shell() -> None:
                    tmux.send_text("!echo hello-from-tmux-shell")
                    tmux.send_key("Enter")
                    pane = tmux.wait_pred(
                        lambda text: (
                            "! echo hello-from-tmux-shell" in text and any(line.strip() == "hello-from-tmux-shell" for line in text.splitlines())
                        ),
                        timeout=10.0,
                        desc="!shell echo and output",
                    )
                    assert "Shell entry unavailable" not in pane, f"!shell unavailable:\n{pane}"

                _run_probe("!shell", _probe_shell)

                def _probe_multiline_and_ctrl_c() -> None:
                    tmux.send_text("line-one")
                    tmux.send_key("C-j")
                    tmux.send_text("line-two")
                    tmux.wait_pred(lambda pane: "line-one" in pane and "line-two" in pane, timeout=8.0, desc="Ctrl+J multiline draft")
                    tmux.send_key("C-c")
                    pane = tmux.wait_gone("line-two", timeout=8.0, desc="Ctrl+C clears draft")
                    lower = pane.lower()
                    assert "again to quit" not in lower and "press ctrl+c" not in lower, f"Ctrl+C armed quit prompt on non-empty draft:\n{pane}"

                _run_probe("multiline Ctrl+J + draft Ctrl+C", _probe_multiline_and_ctrl_c)

                def _probe_resize_and_cjk() -> None:
                    tmux.resize(52, 20)
                    tmux.wait_pred(lambda pane: "smoke-model" in pane, timeout=8.0, desc="model retained at 52x20")
                    cjk = "中文折行测试一行很长用来验证窄屏不会错位"
                    tmux.send_text(cjk)
                    tmux.wait_for("中文折行", timeout=8.0, desc="CJK draft typed")
                    tmux.resize(44, 18)
                    tmux.wait_pred(lambda pane: "中文折行" in pane and "错位" in pane, timeout=8.0, desc="CJK draft wrapped at 44x18")
                    tmux.send_key("C-c")

                    def _composer_cleared(pane: str) -> bool:
                        composer_rows = [line for line in pane.splitlines() if "▎ ❯" in line]
                        return bool(composer_rows) and "中文折行" not in composer_rows[-1]

                    tmux.wait_pred(_composer_cleared, timeout=8.0, desc="clear CJK draft")
                    tmux.resize(90, 26)
                    tmux.wait_for("smoke-model", timeout=8.0, desc="restore 90x26")

                _run_probe("resize 52x20/44x18 + CJK wrap", _probe_resize_and_cjk)

                def _probe_approval_gate() -> None:
                    tmux.send_text("please write tmux probe")
                    tmux.send_key("Enter")
                    try:
                        pane = tmux.wait_for("Tool approval required", timeout=10.0, desc="approval gate")
                    except AssertionError:
                        import sqlite3

                        db = state_dir / "voidcode.db"
                        if db.exists():
                            with sqlite3.connect(db) as conn:
                                rows = conn.execute("SELECT event_type, payload_json FROM session_events ORDER BY sequence DESC LIMIT 6").fetchall()
                                for et, pl in rows:
                                    print(f"[db] {et}: {pl[:400]}", file=sys.stderr, flush=True)
                        raise
                    assert "request:" not in pane.lower(), f"approval gate leaked raw request UUID:\n{pane}"
                    # Clear the TUI's 0.3s arrival input guard before pressing y.
                    time.sleep(0.45)
                    tmux.send_text("y")
                    tmux.wait_for("APPROVAL-OK-MARKER", timeout=20.0, desc="approval completion")
                    target = workspace / _PROBE_FILE
                    assert target.exists() and target.read_text(encoding="utf-8") == _PROBE_CONTENT, f"unexpected {_PROBE_FILE}"

                _run_probe("approval gate (y allow-once)", _probe_approval_gate)

                def _probe_stream_esc() -> None:
                    tmux.send_text("please stream slowly")
                    tmux.send_key("Enter")
                    tmux.wait_for("SLOW-STREAM-001", timeout=20.0, desc="slow stream start")
                    tmux.send_key("Escape")
                    tmux.wait_pred(
                        lambda pane: any(token in pane.lower() for token in ("cancel", "interrupt", "stopped", "esc")),
                        timeout=10.0,
                        desc="Esc interrupt notice",
                    )
                    time.sleep(0.3)
                    tmux.send_text("post-esc-check")
                    tmux.wait_for("post-esc-check", timeout=8.0, desc="composer responsive after Esc")

                _run_probe("mid-stream Esc interrupt", _probe_stream_esc)
            finally:
                tmux.close()

        print("All tmux TUI smoke probes passed.")
        return 0
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
