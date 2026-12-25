"""Thread-safe cancellation handle for one owned event-stream iterator."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable


class StreamStopped(Exception):
    """The stream's own cancellation handle was closed."""


async def wait_stream_operation[T](operation: Awaitable[T], stopped: asyncio.Future[None] | None) -> T:
    """Race an owned stream operation against its stop signal, never cancel its caller."""
    if stopped is None:
        return await operation
    work = asyncio.ensure_future(operation)
    try:
        done, _ = await asyncio.wait((work, stopped), return_when=asyncio.FIRST_COMPLETED)
        if stopped in done:
            raise StreamStopped
        return work.result()
    except BaseException:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        raise


class StreamCancellation:
    """One-shot stop signal for an owned event-stream iterator, safe to close from any thread.

    Closing the handle does not cancel the consumer's task. A closed handle stays
    closed; callers must use a new handle for a new stream.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._stopped: asyncio.Future[None] | None = None
        self._on_close: Callable[[], None] | None = None

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            stopped, self._stopped = self._stopped, None
            on_close, self._on_close = self._on_close, None
        if stopped is not None:
            loop = stopped.get_loop()

            def wake() -> None:
                if not stopped.done():
                    stopped.set_result(None)

            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(wake)
                except RuntimeError:
                    # The loop can finish between the check and scheduling.
                    if not loop.is_closed():
                        raise
        if on_close is not None:
            on_close()

    def attach(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        on_close: Callable[[], None] | None = None,
    ) -> asyncio.Future[None]:
        """Bind exactly one live stream and return its stop signal."""
        stopped = loop.create_future()
        with self._lock:
            if self._closed:
                stopped.set_result(None)
            elif self._stopped is not None:
                raise RuntimeError("stream cancellation handle is already attached")
            else:
                self._stopped = stopped
                self._on_close = on_close
        return stopped

    def detach(self, stopped: asyncio.Future[None]) -> None:
        with self._lock:
            if self._stopped is stopped:
                self._stopped = None
                self._on_close = None
