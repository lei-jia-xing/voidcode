"""Thread-safe cancellation handle for one owned event-stream connection."""

from __future__ import annotations

import asyncio
from typing import Any


class StreamCancellation:
    """Cancels one owned event-stream connection from another thread.

    Neutral stdlib-only handle: the owning stream attaches its running loop +
    task structurally, and any thread (or a newer generation replacing it) may
    close it. No transport or client dependency.
    """

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._loop is not None and self._task is not None and not self._task.done():
                if not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(self._task.cancel)
            self._loop = None
            self._task = None

    def attach(self, loop: asyncio.AbstractEventLoop, task: asyncio.Task[Any]) -> None:
        """Bind the running stream; a pre-closed handle cancels it at once."""
        with self._lock:
            if self._closed:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(task.cancel)
            else:
                self._loop = loop
                self._task = task

    def detach(self) -> None:
        with self._lock:
            self._loop = None
            self._task = None
