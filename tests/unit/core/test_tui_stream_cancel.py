"""TUI stream ownership over a real RPC connection: quit, switch, and late attach."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path

import pytest
import uvicorn

from tests.fixtures.tui_stubs import StubTerminal
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import EventDraft
from voidcode.sdk._client_frames import HeadFrame, SessionFrame
from voidcode.sdk._client_stream import StreamCancellation
from voidcode.transport.http import CoreTransportApp
from voidcode.transport.rpc import RpcConnection
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, object, dict[str, threading.Event], dict[str, threading.Event]]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins = {name: {"enabled": False} for name in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}), encoding="utf-8")
    core = open_core(workspace, state_dir=tmp_path / "state")
    core.create_session("s1")
    core.create_session("s2")
    heads = {name: threading.Event() for name in ("s1", "s2")}
    closed = {name: threading.Event() for name in ("s1", "s2")}
    original = RpcConnection._events

    async def watch(self, params, session, ready):
        try:
            heads[params.session_id].set()
            await original(self, params, session, ready)
        finally:
            closed[params.session_id].set()

    monkeypatch.setattr(RpcConnection, "_events", watch)
    app = CoreTransportApp(core_factory=lambda: core)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", timeout_graceful_shutdown=1))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}", core, heads, closed
    finally:
        server.should_exit = True
        worker.join(timeout=10)
        assert not worker.is_alive()
        core.close()


def test_quit_cancels_an_idle_follow_stream_before_joining(remote) -> None:
    base, _core, heads, closed = remote
    client = CoreRpcClient(base)
    app = CoreTuiApp(client, session_id="s1", terminal=StubTerminal())  # type: ignore[arg-type]
    results: list[int] = []
    worker = threading.Thread(target=lambda: results.append(app.run()), daemon=True)
    worker.start()
    try:
        assert heads["s1"].wait(5)
        app.running = False
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert results == [0]
        assert app._stream_thread is not None and not app._stream_thread.is_alive()
        assert closed["s1"].wait(5), "server subscription survived quit"
        cancelled = app._stream_cancel
        assert cancelled is not None
        cancelled.close()

        async def consume():
            async for _frame in client.events_stream("s1", cancel=cancelled):
                raise AssertionError("a pre-cancelled stream must not attach")

        asyncio.run(consume())
    finally:
        app.running = False
        worker.join(timeout=5)
        client.close()


def test_session_switch_survives_a_late_old_stream_attach(remote) -> None:
    base, core, heads, closed = remote
    requested = threading.Event()
    release = threading.Event()

    class DelayedClient(CoreRpcClient):
        async def events_stream(
            self,
            session_id: str,
            after_sequence: int = 0,
            *,
            follow: bool = True,
            cancel: StreamCancellation | None = None,
            tail_limit: int | None = None,
        ) -> AsyncGenerator[SessionFrame]:
            if session_id == "s1":
                requested.set()
                await asyncio.to_thread(release.wait, 10)
            async for frame in super().events_stream(session_id, after_sequence, follow=follow, cancel=cancel, tail_limit=tail_limit):
                yield frame

    client = DelayedClient(base)
    terminal = StubTerminal()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)  # type: ignore[arg-type]
    results: list[int] = []
    worker = threading.Thread(target=lambda: results.append(app.run()), daemon=True)
    worker.start()
    try:
        assert requested.wait(5)
        old_worker = app._stream_thread
        assert old_worker is not None
        app._switch_session("s2")
        assert heads["s2"].wait(5)
        release.set()
        old_worker.join(timeout=5)
        assert not old_worker.is_alive()
        session = core.session("s2")
        core.store.commit_staged(
            "s2",
            expected_sequence=session.last_event_sequence,
            expected_run_id=session.run_id,
            run_id=session.run_id or "notice",
            revision_id=core.revision_id,
            events=(EventDraft("core.observer_error", "core", "system", {"error": "after-switch"}),),
            status=session.status,
            checkpoint_kind=None,
            checkpoint_payload=None,
        )
        core.notify_commit()  # direct harness write: notify like the engine paths do
        deadline = time.monotonic() + 5
        while not any("after-switch" in row for row in terminal.committed) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any("after-switch" in row for row in terminal.committed)
        assert not closed["s2"].is_set()
        app.running = False
        worker.join(timeout=5)
        assert not worker.is_alive() and results == [0]
        assert closed["s2"].wait(5)
    finally:
        release.set()
        app.running = False
        worker.join(timeout=5)
        client.close()


def test_local_stream_cancel_wakes_commit_wait_immediately(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session = core.create_session("wake-local")
        client = CoreLocalClient(core, workspace=workspace)
        cancel = StreamCancellation()

        async def _exercise() -> tuple[float, int, int]:
            generation_before = core.commit_generation
            head_ready = asyncio.Event()

            async def _consume() -> None:
                async for frame in client.events_stream(session.session_id, after_sequence=0, follow=True, cancel=cancel):
                    if isinstance(frame, HeadFrame):
                        head_ready.set()

            task = asyncio.create_task(_consume())
            await asyncio.wait_for(head_ready.wait(), timeout=5.0)
            await asyncio.sleep(0.05)
            started = time.monotonic()
            cancel.close()
            await asyncio.wait_for(task, timeout=5.0)
            return time.monotonic() - started, generation_before, core.commit_generation

        elapsed, gen_before, gen_after = asyncio.run(_exercise())
        assert elapsed < 1.0, f"local stream cancel stalled waiting on commit timeout: {elapsed:.2f}s"
        assert gen_after > gen_before, "cancel did not wake commit waiters via notify_commit()"
