"""Thread-safe cancellation handle for one owned event-stream connection."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any


class StreamCancellation:
    """Cancels one owned event-stream connection from another thread.

    Neutral stdlib-only handle: the owning stream attaches its running loop +
    task structurally, and any thread (or a newer generation replacing it) may
    close it. No transport or client dependency.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[Any] | None = None
        self._on_close: Callable[[], None] | None = None

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            loop = self._loop
            task = self._task
            on_close = self._on_close
            self._loop = None
            self._task = None
            self._on_close = None
        if loop is not None and task is not None and not task.done() and not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)
        if on_close is not None:
            on_close()

    def attach(
        self,
        loop: asyncio.AbstractEventLoop,
        task: asyncio.Task[Any],
        *,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        """Bind the running stream; a pre-closed handle cancels it at once."""
        with self._lock:
            if self._closed:
                should_cancel = True
            else:
                should_cancel = False
                self._loop = loop
                self._task = task
                self._on_close = on_close
        if should_cancel:
            if not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)
            if on_close is not None:
                on_close()

    def detach(self) -> None:
        with self._lock:
            self._loop = None
            self._task = None
            self._on_close = None
