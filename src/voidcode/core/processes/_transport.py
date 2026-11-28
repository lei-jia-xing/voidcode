"""Live stdio for generation-owned service processes.

Stdout is tee'd byte-identically to the durable spool and a bounded live buffer.
Closing a transport unblocks readers and closes stdin without stopping Core's
spool drain; process retirement remains owned by the service registry.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, BinaryIO

from voidcode.sdk.services import ProcessHandle

from ..artifacts import MAX_PAGE_BYTES

_READ_CHUNK_BYTES = 8192
_MAX_LIVE_BUFFER_BYTES = 16 * 1024 * 1024


class _LiveStdio:
    def __init__(
        self,
        process: subprocess.Popen[Any],
        stdout_spool: BinaryIO,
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
            try:
                self._stdout_spool.close()
            except OSError:
                pass
            try:
                if self._process.stdout is not None:
                    self._process.stdout.close()
            except OSError, ValueError:
                pass

    def read(self, size: int) -> bytes:
        if type(size) is not int or not 1 <= size <= MAX_PAGE_BYTES:
            raise ValueError(f"live service read size must be between 1 and {MAX_PAGE_BYTES}")
        with self._condition:
            while True:
                if self._pending:
                    data = bytes(self._pending[:size])
                    del self._pending[:size]
                    return data
                if self._error is not None:
                    raise OSError(self._error)
                if self._eof or self._closed:
                    return b""
                self._condition.wait()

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

    def read(self, size: int) -> bytes:
        return self._live.read(size)

    def write(self, data: bytes) -> int:
        return self._live.write(data)

    def close_input(self) -> None:
        self._live.close_input()

    def close(self) -> None:
        self._live.close()
