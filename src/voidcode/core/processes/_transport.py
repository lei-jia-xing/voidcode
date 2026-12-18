"""Live stdio for generation-owned service processes.

Core drains stdout into a bounded live buffer and, by default, the durable log.
Closing unblocks readers and closes stdin without stopping the drain.
"""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from typing import BinaryIO

from voidcode.sdk.services import ProcessHandle

from ..artifacts import MAX_PAGE_BYTES
from ._timing import _POLL_SECONDS

_READ_CHUNK_BYTES = 8192
_MAX_LIVE_BUFFER_BYTES = 16 * 1024 * 1024


class _LiveStdio:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        stdout_spool: BinaryIO | None,
        write: Callable[[bytes, threading.Event | None], int],
        close_input: Callable[[], None],
    ) -> None:
        self._process = process
        self._stdout_spool = stdout_spool
        self._write = write
        self._close_input = close_input
        self._cancel_event: threading.Event | None = None
        self._condition = threading.Condition()
        self._pending = bytearray()
        self._eof = False
        self._closed = False
        self._error: str | None = None
        self._reader = threading.Thread(target=self._read_stdout, name="core-service-stdio", daemon=True)
        self._reader.start()

    def bind_cancel_event(self, cancel_event: threading.Event | None) -> None:
        with self._condition:
            self._cancel_event = cancel_event
            self._condition.notify_all()

    def _read_stdout(self) -> None:
        try:
            while True:
                pipe = self._process.stdout
                if pipe is None:
                    raise RuntimeError("live service stdout pipe is missing")
                reader = getattr(pipe, "read1", None)
                chunk = reader(_READ_CHUNK_BYTES) if callable(reader) else pipe.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                if self._stdout_spool is not None:
                    try:
                        self._stdout_spool.write(chunk)
                        self._stdout_spool.flush()
                    except OSError as exc:
                        with self._condition:
                            self._error = f"stdout spool failed: {type(exc).__name__}: {exc}"
                with self._condition:
                    if self._closed:
                        continue
                    self._pending.extend(chunk)
                    if len(self._pending) > _MAX_LIVE_BUFFER_BYTES:
                        self._error = "live service stdout buffer exceeded 16 MiB"
                        self._closed = True
                    self._condition.notify_all()
        except BaseException as exc:
            with self._condition:
                self._error = f"stdout reader failed: {type(exc).__name__}: {exc}"
        finally:
            with self._condition:
                self._eof = True
                self._condition.notify_all()
            if self._stdout_spool is not None:
                with suppress(OSError):
                    self._stdout_spool.close()
            if self._process.stdout is not None:
                with suppress(OSError, ValueError):
                    self._process.stdout.close()

    def read(self, size: int, *, timeout_seconds: float | None = None) -> bytes:
        if type(size) is not int or not 1 <= size <= MAX_PAGE_BYTES:
            raise ValueError(f"live service read size must be between 1 and {MAX_PAGE_BYTES}")
        if timeout_seconds is not None and (type(timeout_seconds) not in (int, float) or not 0 <= timeout_seconds <= threading.TIMEOUT_MAX):
            raise ValueError(f"timeout_seconds must be between 0 and {threading.TIMEOUT_MAX} or None")
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        with self._condition:
            while True:
                if deadline is not None and self._cancel_event is not None and self._cancel_event.is_set():
                    raise CancelledError("live service read cancelled")
                if self._pending:
                    data = bytes(self._pending[:size])
                    del self._pending[:size]
                    return data
                if self._error is not None:
                    raise OSError(self._error)
                if self._eof or self._closed:
                    return b""
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("live service read timed out")
                self._condition.wait(min(remaining, _POLL_SECONDS) if self._cancel_event is not None else remaining)

    def write(self, data: bytes) -> int:
        if not isinstance(data, bytes):
            raise TypeError("live service writes require bytes")
        with self._condition:
            if self._closed or self._eof or self._process.poll() is not None:
                raise ValueError("live service process is not accepting stdin")
            cancel_event = self._cancel_event
        return self._write(data, cancel_event)

    def close_input(self) -> None:
        self._close_input()

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._condition.notify_all()
        self._close_input()


@dataclass(frozen=True, slots=True)
class _ServiceProcessTransport:
    handle: ProcessHandle
    _live: _LiveStdio

    def read(self, size: int, *, timeout_seconds: float | None = None) -> bytes:
        return self._live.read(size, timeout_seconds=timeout_seconds)

    def write(self, data: bytes) -> int:
        return self._live.write(data)

    def close_input(self) -> None:
        self._live.close_input()

    def close(self) -> None:
        self._live.close()
