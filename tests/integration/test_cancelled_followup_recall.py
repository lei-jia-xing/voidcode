"""Queued user input that did not execute remains explicitly recoverable."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.network import free_port
from tests.fixtures.png import rgb_png
from tests.fixtures.polling import wait_for
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore
from voidcode.tui.client import CoreRpcClient

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


@contextmanager
def _session_endpoint(workspace: Path, state: Path, *, remote: bool) -> Iterator[tuple[str | None, str | None]]:
    if not remote:
        yield None, None
        return
    port = free_port()
    token = "queue-recall-fixture-token"
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", str(port), "--bearer-token", token],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    def healthy() -> bool:
        assert proc.poll() is None, "served fixture exited"
        try:
            with CoreRpcClient(base, token=token) as client:
                return client.health().status == "ok"
        except ValueError, OSError, RuntimeError:
            return False

    try:
        wait_for(healthy, what="served fixture health")
        yield base, token
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@pytest.mark.parametrize("remote", [False, True], ids=["embedded", "rpc"])
def test_cancelled_followups_replay_and_recall_exact_image_without_sending(tmp_path: Path, remote: bool) -> None:
    workspace, state = tmp_path / "ws", tmp_path / "state"
    workspace.mkdir()
    image = rgb_png(20, 20)
    (workspace / "fixture.png").write_bytes(image)
    entered, release = threading.Event(), threading.Event()
    first = openai_response(message={"role": "assistant", "content": "LATE-REPLY"}, finish="stop")
    second = openai_response(message={"role": "assistant", "content": "RECALLED-IMAGE-OK"}, finish="stop")
    with loopback_server([]) as provider:

        def reply(_request: dict[str, object], index: int) -> dict[str, object]:
            if index == 1:
                entered.set()
                assert release.wait(timeout=30)
                return first
            return second

        provider.before_reply = reply
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "fake", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=state) as core:
            sid = core.create_session("queuecase").session_id
        with _session_endpoint(workspace, state, remote=remote) as (base, token):
            with TuiPty(workspace, state, width=120, height=30, session_id=sid, server=base, token=token) as terminal:
                try:
                    terminal.until("exact-model")
                    terminal.send(b"FIRST-TASK\r")
                    assert entered.wait(timeout=20)
                    terminal.until("Esc to interrupt")
                    terminal.send(b"QUEUED-TEXT\r")
                    terminal.until("Queued: QUEUED-TEXT")
                    terminal.send(b"\x1bi")  # Alt+I
                    terminal.until("Image path:")
                    terminal.send(b"fixture.png\r")
                    terminal.until("fixture.png")
                    terminal.send(b"QUEUED-IMAGE\r")
                    terminal.until("Queued #2: QUEUED-IMAGE")
                    terminal.type_and_move_left("keep-draft", 2)
                    terminal.send(b"\x1b")
                    terminal.until("Cancelled queued follow-up (not sent): QUEUED-IMAGE")
                    release.set()
                    terminal.until("Operation aborted")
                    visible = terminal.settle(0.1)
                    assert "Cancelled queued follow-up (not sent): QUEUED-TEXT" in visible
                    assert "Cancelled queued follow-up (not sent): QUEUED-IMAGE (1 image)" in visible
                    assert "Alt+Up recall cancelled" in visible
                    assert len(provider.requests) == 1
                    terminal.send(b"Z")
                    terminal.until("keep-draZft")
                    terminal.send(b"\x1b[1;3A")  # Alt+Up cannot overwrite an existing draft
                    terminal.until("Current draft kept")
                    assert "keep-draZft" in terminal.screen.visible()
                    terminal.send(b"\x05\x15/quit\r")
                    assert terminal.process.wait(timeout=10) == 0
                finally:
                    release.set()

            # Restart, not merely an in-memory history trick. Artifact bytes remain
            # in persisted state; the original workspace file can disappear.
            (workspace / "fixture.png").unlink()
            with TuiPty(workspace, state, width=120, height=30, session_id=sid, server=base, token=token) as terminal:
                terminal.until("Cancelled queued follow-up (not sent): QUEUED-IMAGE")
                terminal.until("Operation aborted")
                assert len(provider.requests) == 1
                terminal.send(b"\x1b[A")
                terminal.until_screen(
                    lambda screen: any("▎ ❯ QUEUED-IMAGE" in row for row in screen.visible().splitlines()), "cancelled text history"
                )
                terminal.send(b"\x1b[A")
                terminal.until_screen(
                    lambda screen: any("▎ ❯ QUEUED-TEXT" in row for row in screen.visible().splitlines()), "older cancelled text history"
                )
                terminal.send(b"\x1b[B\x1b[B")
                terminal.until_screen(lambda screen: any(row.strip() == "▎ ❯" for row in screen.visible().splitlines()), "empty composer")
                terminal.send(b"\x1b[1;3A")
                terminal.until("Cancelled follow-up recalled with 1 image(s)")
                assert "restored image" in terminal.settle(0.1)
                assert len(provider.requests) == 1
                terminal.send(b"\r")
                terminal.until("RECALLED-IMAGE-OK")
                terminal.until_gone("Esc to interrupt")
                assert len(provider.requests) == 2
                messages = provider.requests[1]["messages"]
                assert isinstance(messages, list)
                assert all("QUEUED-TEXT" not in str(message.get("content")) for message in messages)
                content = [message["content"] for message in messages if message["role"] == "user"][-1]
                assert isinstance(content, list)
                assert any(part.get("text") == "QUEUED-IMAGE" for part in content)
                images = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
                assert images == ["data:image/png;base64," + base64.b64encode(image).decode("ascii")]
                terminal.send(b"\x1b[1;3A")
                terminal.until("Cancelled follow-up recalled")
                assert "▎ ❯ QUEUED-TEXT" in terminal.settle(0.1)
                terminal.send(b"\x05\x15/quit\r")
                assert terminal.process.wait(timeout=10) == 0
        with SqliteStore(state / "voidcode.db") as store:
            entries = store.events(sid)
            cancelled = [event.payload for event in entries if event.event_type == "core.followup_cancelled"]
            assert [item["prompt"] for item in cancelled] == ["QUEUED-TEXT", "QUEUED-IMAGE"]
            assert [item["image_count"] for item in cancelled] == [0, 1]
            assert len(store.pending_followups(sid)) == 0
            history = store.recent_user_prompts(sid, until_sequence=entries[-1].sequence)
            assert history == ("FIRST-TASK", "QUEUED-TEXT", "QUEUED-IMAGE", "QUEUED-IMAGE")
