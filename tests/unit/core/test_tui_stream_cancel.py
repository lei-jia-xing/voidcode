"""TUI stream ownership over a real RPC connection: quit, switch, and late attach."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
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


@pytest.mark.parametrize("arm", ["local", "remote"])
def test_sdk_stream_close_never_cancels_the_consumer_task(remote, arm: str) -> None:
    base, core, _heads, closed = remote
    client = CoreLocalClient(core, workspace=core.workspace) if arm == "local" else CoreRpcClient(base)

    async def exercise() -> None:
        preclosed = StreamCancellation()
        preclosed.close()
        assert [frame async for frame in client.events_stream("s1", follow=False, cancel=preclosed)] == []
        # This await used to receive a delayed task.cancel() in the RPC arm.
        await asyncio.sleep(0)

        handle = StreamCancellation()
        async with aclosing(client.events_stream("s1", follow=True, cancel=handle)) as stream:
            assert isinstance(await anext(stream), HeadFrame)
            # Closing from another thread while application code owns the
            # yielded frame must not cancel that unrelated application work.
            await asyncio.to_thread(handle.close)
            await asyncio.sleep(0)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)

        # Sequential reuse of an unclosed handle (as in TUI reconnect) is
        # permitted, but a second live iterator cannot steal its stop signal.
        reusable = StreamCancellation()
        for _ in range(2):
            assert [type(frame) async for frame in client.events_stream("s1", follow=False, cancel=reusable)] == [HeadFrame]
        async with aclosing(client.events_stream("s1", follow=True, cancel=reusable)) as first:
            assert isinstance(await anext(first), HeadFrame)
            async with aclosing(client.events_stream("s2", follow=True, cancel=reusable)) as second:
                with pytest.raises(RuntimeError, match="already attached"):
                    await anext(second)
            reusable.close()
            with pytest.raises(StopAsyncIteration):
                await anext(first)

    try:
        asyncio.run(exercise())
        if arm == "remote":
            assert closed["s1"].wait(5), "server subscription survived iterator stop"
        assert client.get_session("s1").session_id == "s1"
    finally:
        client.close()


@pytest.mark.parametrize("arm", ["local", "remote"])
@pytest.mark.parametrize("with_handle", [False, True])
def test_sdk_stream_external_timeout_propagates_and_unsubscribes(remote, arm: str, with_handle: bool) -> None:
    base, core, _heads, closed = remote
    client = CoreLocalClient(core, workspace=core.workspace) if arm == "local" else CoreRpcClient(base)

    async def exercise() -> None:
        cancel = StreamCancellation() if with_handle else None
        async with aclosing(client.events_stream("s1", follow=True, cancel=cancel)) as stream:
            assert isinstance(await anext(stream), HeadFrame)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.15):
                    await anext(stream)
        # A caller-owned timeout must not turn a reusable handle into closed.
        if cancel is not None:
            assert not cancel.is_closed
        assert client.get_session("s1").session_id == "s1"

    try:
        asyncio.run(exercise())
        if arm == "remote":
            assert closed["s1"].wait(5), "server subscription survived external timeout"
    finally:
        client.close()


@pytest.mark.parametrize("arm", ["local", "remote"])
def test_sdk_stream_stop_during_initial_read_is_prompt(remote, arm: str, monkeypatch: pytest.MonkeyPatch) -> None:
    base, core, heads, _closed = remote
    client = CoreLocalClient(core, workspace=core.workspace) if arm == "local" else CoreRpcClient(base)
    started = threading.Event()
    release = threading.Event()
    original = core.session_row

    def delayed(session_id: str):
        started.set()
        if not release.wait(10):
            raise TimeoutError("test never released initial row read")
        return original(session_id)

    monkeypatch.setattr(core, "session_row", delayed)

    async def exercise() -> None:
        cancel = StreamCancellation()

        async def consume() -> list[SessionFrame]:
            return [frame async for frame in client.events_stream("s1", follow=True, cancel=cancel)]

        task = asyncio.create_task(consume())
        try:
            assert await asyncio.to_thread(started.wait, 5), "initial read did not start"
            cancel.close()
            assert await asyncio.wait_for(task, timeout=2) == []
        finally:
            release.set()

    try:
        asyncio.run(exercise())
        # A canceled startup must not create a late server subscription.
        if arm == "remote":
            assert not heads["s1"].is_set()
        assert client.get_session("s1").session_id == "s1"
    finally:
        release.set()
        client.close()


@pytest.mark.parametrize("delay", ["before-send", "connect"])
@pytest.mark.parametrize("stop_kind", ["handle", "timeout"])
def test_rpc_retired_subscribe_worker_cannot_send_late(remote, monkeypatch: pytest.MonkeyPatch, delay: str, stop_kind: str) -> None:
    base, _core, heads, _closed = remote
    client = CoreRpcClient(base)
    if delay == "before-send":
        client.get_session("s1")  # Existing socket: delay only the subscribe worker.
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    server_subscribe = threading.Event()
    original_call = client._call
    original_connect = client._connect
    original_subscribe = RpcConnection._subscribe

    def delay_worker() -> None:
        entered.set()
        assert release.wait(10), "initial RPC worker never released"

    def delayed_call(method: str, *args, **kwargs):
        if method != "session.subscribe":
            return original_call(method, *args, **kwargs)
        try:
            if delay == "before-send":
                delay_worker()
            return original_call(method, *args, **kwargs)
        finally:
            finished.set()

    def delayed_connect():
        if delay == "connect":
            delay_worker()
        return original_connect()

    async def watch_subscribe(self, params):
        server_subscribe.set()
        return await original_subscribe(self, params)

    monkeypatch.setattr(client, "_call", delayed_call)
    monkeypatch.setattr(client, "_connect", delayed_connect)
    monkeypatch.setattr(RpcConnection, "_subscribe", watch_subscribe)

    async def exercise() -> None:
        handle = StreamCancellation() if stop_kind == "handle" else None
        timeout = asyncio.timeout(None)

        async def consume() -> list[SessionFrame]:
            async with timeout:
                async with aclosing(client.events_stream("s1", follow=True, cancel=handle)) as stream:
                    return [frame async for frame in stream]

        task = asyncio.create_task(consume())
        try:
            assert await asyncio.to_thread(entered.wait, 5), "subscribe worker never entered"
            if handle is not None:
                handle.close()
            else:
                timeout.reschedule(asyncio.get_running_loop().time() + 0.05)
            # The transport lock is still held in the connect variant. Neither
            # explicit stop nor caller timeout may synchronously wait on it.
            done, _ = await asyncio.wait((task,), timeout=2)
            assert task in done, "stream stop blocked on initial socket connect"
            if handle is None:
                with pytest.raises(TimeoutError):
                    task.result()
            else:
                assert task.result() == []
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 5), "retired worker did not settle"
        assert (await asyncio.to_thread(client.get_session, "s2")).session_id == "s2"
        assert not server_subscribe.is_set(), "retired worker sent a late subscribe"
        assert not heads["s1"].is_set()

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        client.close()
