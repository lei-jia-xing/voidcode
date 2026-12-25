"""Async SDK ownership invariants, including cancellation during acquisition/close."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

import pytest

from voidcode.client import Client, Session
from voidcode.sdk import ClientError
from voidcode.sdk._client_protocol import SessionTransport
from voidcode.sdk._client_run_models import CancelReceipt, RunResult, RunSpec


class _HeldTransport:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()

    def run(self, session_id: str, spec: RunSpec) -> RunResult:
        self.started.set()
        if not self.release.wait(timeout=5):
            raise RuntimeError("test worker was not released")
        assert not self.closed.is_set()
        return RunResult(session_id, "run", "revision", "completed", output=spec.prompt)

    def cancel(self, session_id: str) -> CancelReceipt:
        self.release.set()
        return CancelReceipt(session_id, True)

    @contextmanager
    def context(self) -> Generator[SessionTransport]:
        try:
            yield cast(SessionTransport, self)
        finally:
            self.closed.set()


async def _started(event: threading.Event) -> None:
    async with asyncio.timeout(5):
        while not event.is_set():
            await asyncio.sleep(0.001)


def test_cancelled_client_enter_releases_late_acquired_context() -> None:
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    @contextmanager
    def context() -> Generator[SessionTransport]:
        started.set()
        assert release.wait(5)
        try:
            yield cast(SessionTransport, object())
        finally:
            closed.set()

    async def main() -> None:
        client = Client(context())
        enter = asyncio.create_task(client.__aenter__())
        await _started(started)
        enter.cancel()
        await asyncio.sleep(0)
        assert not enter.done() and not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await enter
        assert closed.is_set()
        await client.close()

    asyncio.run(main())


def test_close_during_acquisition_does_not_leak_open_context() -> None:
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    @contextmanager
    def context() -> Generator[SessionTransport]:
        started.set()
        assert release.wait(5)
        try:
            yield cast(SessionTransport, object())
        finally:
            closed.set()

    async def main() -> None:
        client = Client(context())
        enter = asyncio.create_task(client.__aenter__())
        await _started(started)
        close = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        assert not close.done()
        release.set()
        with pytest.raises(ClientError) as failure:
            await enter
        assert failure.value.code == "client_closed"
        await close
        assert closed.is_set()

    asyncio.run(main())


def test_cancelled_close_owns_drain_and_never_tears_down_running_worker() -> None:
    transport = _HeldTransport()

    async def main() -> None:
        async with Client(transport.context()) as client:
            session = Session(client, "live")
            result = asyncio.create_task(session.run("first"))
            await _started(transport.started)
            result.cancel()
            with pytest.raises(asyncio.CancelledError):
                await result
            close = asyncio.create_task(client.close())
            await asyncio.sleep(0)
            close.cancel()
            await asyncio.sleep(0)
            assert not close.done() and not transport.closed.is_set()
            with pytest.raises(ClientError) as failure:
                await session.info()
            assert failure.value.code == "client_closed"
            transport.release.set()
            with pytest.raises(asyncio.CancelledError):
                await close
            assert transport.closed.is_set()

    asyncio.run(main())


def test_explicit_stop_is_not_starved_by_default_executor_worker() -> None:
    from concurrent.futures import ThreadPoolExecutor

    transport = _HeldTransport()

    async def main() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        async with Client(transport.context()) as client:
            session = Session(client, "live")
            run = asyncio.create_task(session.run("first"))
            await _started(transport.started)
            async with asyncio.timeout(1):
                assert (await session.cancel()).cancellation_requested
                assert (await run).output == "first"
        assert transport.closed.is_set()

    asyncio.run(main())
