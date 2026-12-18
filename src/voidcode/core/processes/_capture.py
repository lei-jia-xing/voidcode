"""Bounded stream capture and the reader/writer threads for one-shot runs."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import BinaryIO, Final

from voidcode.sdk.services import ArtifactReference, ProcessFailure, ProcessStream, RawStreamCapture

from ..artifacts import ArtifactStore

#: Hard ceiling for one stream's capture. The bound exists so a runaway command cannot exhaust the
#: core's memory; a caller that wants more must spill the output itself.
MAX_CAPTURE_BYTES: Final[int] = 256 * 1024 * 1024
_READ_CHUNK_BYTES: Final[int] = 8192


@dataclass(slots=True)
class _StreamCapture:
    """Bounded in-memory capture; excess bytes are dropped and reported.

    The lock lets the result path snapshot a prefix while a stalled reader thread is still
    alive: the reader may append later, but a returned result is always a consistent prefix.
    """

    limit: int
    chunks: list[bytes] = field(default_factory=list)
    byte_count: int = 0
    truncated: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def append(self, chunk: bytes) -> None:
        with self._lock:
            room = self.limit - self.byte_count
            if room <= 0:
                self.truncated = True
                return
            if len(chunk) > room:
                self.chunks.append(chunk[:room])
                self.byte_count = self.limit
                self.truncated = True
                return
            self.chunks.append(chunk)
            self.byte_count += len(chunk)

    def snapshot(self) -> tuple[str, bool]:
        with self._lock:
            text = b"".join(self.chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
            return text, self.truncated

    def text(self) -> str:
        return self.snapshot()[0]


@dataclass(frozen=True, slots=True)
class _RawCaptureSpec:
    store: ArtifactStore
    owner: str
    media_type: str


class _RawStreamCapture:
    """One incremental raw spill; store failures become typed capture data."""

    def __init__(self, spec: _RawCaptureSpec, stream: ProcessStream, limit: int) -> None:
        self._store = spec.store
        self._stream = stream
        self._limit = limit
        self._spill_id, self._spill = spec.store.start_spill(spec.media_type, owner=spec.owner)
        self._seen = 0
        self._captured = 0
        self._error: str | None = None
        self._finished = False
        self._preview = bytearray()
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        with self._lock:
            if self._finished:
                return
            self._seen += len(chunk)
            room = max(0, 2048 - len(self._preview))
            if room:
                self._preview.extend(chunk[:room])
            if self._error is not None:
                return
            accepted = chunk[: max(0, self._limit - self._captured)]
            try:
                if accepted:
                    self._spill.append(accepted)
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"
                self._store.discard(self._spill_id)
                return
            self._captured += len(accepted)

    def finish(self) -> RawStreamCapture:
        with self._lock:
            if self._finished:
                raise RuntimeError("raw stream capture already finished")
            self._finished = True
            if self._error is None:
                try:
                    digest, size, media_type = self._store.finish(self._spill_id)
                except Exception as exc:
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._store.discard(self._spill_id)
                else:
                    if size != self._captured:
                        self._error = "stored artifact byte count does not match captured bytes"
                    else:
                        return RawStreamCapture(
                            stream=self._stream,
                            bytes_captured=self._captured,
                            bytes_dropped=self._seen - self._captured,
                            artifact=ArtifactReference(sha256=digest, bytes=size, media_type=media_type),
                        )
            return RawStreamCapture(
                stream=self._stream,
                bytes_captured=0,
                bytes_dropped=self._seen,
                artifact=None,
                capture_error=self._error or "raw stream capture failed",
            )

    def discard(self) -> None:
        with self._lock:
            if not self._finished:
                self._finished = True
                self._store.discard(self._spill_id)

    def preview_text(self) -> str:
        with self._lock:
            return bytes(self._preview).decode("utf-8", errors="replace")


class _RawCapturePair:
    def __init__(self, spec: _RawCaptureSpec, limit: int) -> None:
        self._captures: tuple[_RawStreamCapture, _RawStreamCapture] | None = None
        stdout: _RawStreamCapture | None = None
        try:
            stdout = _RawStreamCapture(spec, "stdout", limit)
            stderr = _RawStreamCapture(spec, "stderr", limit)
            self._captures = (stdout, stderr)
        except BaseException as exc:
            if stdout is not None:
                stdout.discard()
            raise ProcessFailure("capture_failed", f"failed to prepare raw process capture: {type(exc).__name__}: {exc}") from exc

    @property
    def stdout(self) -> _RawStreamCapture:
        assert self._captures is not None
        return self._captures[0]

    @property
    def stderr(self) -> _RawStreamCapture:
        assert self._captures is not None
        return self._captures[1]

    def finish(self) -> tuple[RawStreamCapture, RawStreamCapture]:
        return self.stdout.finish(), self.stderr.finish()

    def discard(self) -> None:
        if self._captures is None:
            return
        for capture in self._captures:
            capture.discard()
        self._captures = None


def _write_stdin(process: subprocess.Popen[bytes], prefix: bytes, payload: bytes | None) -> None:
    if process.stdin is None:
        return
    try:
        if prefix:
            process.stdin.write(prefix)
        if payload:
            process.stdin.write(payload)
        process.stdin.flush()
    except BrokenPipeError, OSError, ValueError:
        pass
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError, OSError, ValueError:
            pass


def _read_stream(
    pipe: BinaryIO,
    capture: _StreamCapture | _RawStreamCapture,
    stream_name: ProcessStream,
    errors: list[BaseException],
    on_output: Callable[[ProcessStream, bytes], None] | None,
) -> None:
    try:
        while True:
            reader = getattr(pipe, "read1", None)
            chunk = reader(_READ_CHUNK_BYTES) if callable(reader) else pipe.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            capture.append(chunk)
            if on_output is not None:
                try:
                    on_output(stream_name, chunk)
                except Exception:
                    # Streaming is observational: a broken sink never alters the command result.
                    pass
    except (OSError, ValueError) as exc:
        errors.append(exc)
    finally:
        try:
            pipe.close()
        except OSError, ValueError:
            pass
