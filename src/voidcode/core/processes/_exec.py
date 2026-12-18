"""One-shot child groups, output capture, and cancellation."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack

from voidcode.sdk.services import ProcessFailure, ProcessResult, ProcessStream, RawStreamCapture

from ._capture import MAX_CAPTURE_BYTES, _RawCapturePair, _RawCaptureSpec, _RawStreamCapture, _read_stream, _StreamCapture, _write_stdin
from ._launch import ProcessLaunch
from ._procfs import stop_process
from ._timing import _CANCEL_RESPONSE_SECONDS, _POLL_SECONDS, _READER_GRACE_SECONDS, _STOP_GRACE_SECONDS


class _GroupTable:
    """Live one-shot child groups, added after spawn and dropped after capture."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._groups: dict[int, subprocess.Popen[bytes]] = {}

    def add(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._groups[process.pid] = process

    def discard(self, pid: int) -> None:
        with self._lock:
            self._groups.pop(pid, None)

    def count(self) -> int:
        with self._lock:
            return len(self._groups)

    def take_all(self) -> list[subprocess.Popen[bytes]]:
        with self._lock:
            processes = list(self._groups.values())
            self._groups.clear()
        return processes


def _join_capture(
    readers: list[threading.Thread],
    stdin_thread: threading.Thread,
    drain_until: float,
) -> bool:
    """Join pipe readers inside the drain budget; False means a reader may still hold data.

    The stdin thread is not part of capture completeness: a child that exited without reading
    its pipe can leave that writer waiting harmlessly. Only a live stdout/stderr reader means
    the returned prefix may be missing bytes the child already wrote.
    """
    for reader in readers:
        reader.join(timeout=max(0.0, drain_until - time.monotonic()))
    stdin_thread.join(timeout=max(0.0, drain_until - time.monotonic()))
    return not any(reader.is_alive() for reader in readers)


def run_oneshot(
    groups: _GroupTable,
    launch: ProcessLaunch,
    *,
    stdin: bytes | str | None,
    timeout_seconds: float | None,
    max_output_bytes: int,
    cancel_event: threading.Event | None = None,
    on_output: Callable[[ProcessStream, bytes], None] | None = None,
    raw_capture: _RawCaptureSpec | None = None,
) -> ProcessResult:
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise ValueError("run_process timeout_seconds must be positive")
    if max_output_bytes <= 0:
        raise ValueError("run_process max_output_bytes must be positive")
    limit = min(int(max_output_bytes), MAX_CAPTURE_BYTES)
    payload = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    with ExitStack() as resources:
        raw_pair = None if raw_capture is None else _RawCapturePair(raw_capture, limit)
        if raw_pair is not None:
            resources.callback(raw_pair.discard)
        stdout_capture = raw_pair.stdout if raw_pair is not None else _StreamCapture(limit)
        stderr_capture = raw_pair.stderr if raw_pair is not None else _StreamCapture(limit)
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=subprocess.PIPE if payload is not None or launch.stdin_prefix else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError as exc:
            raise ProcessFailure("start_failed", f"failed to start process: {exc}") from exc
        groups.add(process)
        resources.callback(groups.discard, process.pid)
        errors: list[BaseException] = []
        writer = threading.Thread(target=_write_stdin, args=(process, launch.stdin_prefix, payload), name="core-stdin", daemon=True)
        readers = [
            threading.Thread(
                target=_read_stream,
                args=(pipe, capture, stream, errors, on_output),
                name=f"core-{stream}",
                daemon=True,
            )
            for pipe, capture, stream in (
                (process.stdout, stdout_capture, "stdout"),
                (process.stderr, stderr_capture, "stderr"),
            )
        ]
        try:
            writer.start()
            for reader in readers:
                reader.start()
            deadline = None if timeout_seconds is None else started + timeout_seconds
            cancelled, timed_out, drain_until = _wait_process(process, deadline, cancel_event, errors)
            drained = _join_capture(readers, writer, drain_until)
        finally:
            if process.poll() is None:
                stop_process(process, drain_until=time.monotonic() + _STOP_GRACE_SECONDS)
            effects = launch.collect() if launch.collect is not None else None
        if errors:
            first = errors[0]
            raise ProcessFailure("capture_failed", f"failed while reading process output: {type(first).__name__}: {first}") from first
        stopped = cancelled or timed_out
        if launch.collect is not None and effects is None and not stopped:
            detail = stderr_capture.preview_text() if isinstance(stderr_capture, _RawStreamCapture) else stderr_capture.text()
            raise ProcessFailure("sandbox_failed", f"isolated process exited without a report (exit {process.returncode}): {detail[:2000]}")
        raw: tuple[RawStreamCapture, ...] = ()
        if raw_pair is not None:
            raw = raw_pair.finish()
            stdout = stderr = ""
            truncated = any(stream.truncated for stream in raw)
        else:
            assert isinstance(stdout_capture, _StreamCapture)
            assert isinstance(stderr_capture, _StreamCapture)
            stdout, stdout_truncated = stdout_capture.snapshot()
            stderr, stderr_truncated = stderr_capture.snapshot()
            truncated = stdout_truncated or stderr_truncated
        return ProcessResult(
            exit_code=None if stopped else process.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((time.monotonic() - started) * 1000),
            truncated=truncated or not drained,
            timed_out=timed_out,
            cancelled=cancelled,
            effects=effects,
            capture_issue=None if drained else "reader_drain_timeout",
            raw=raw,
        )


def _wait_process(
    process: subprocess.Popen[bytes], deadline: float | None, cancel_event: threading.Event | None, errors: list[BaseException]
) -> tuple[bool, bool, float]:
    while True:
        cancelled = cancel_event is not None and cancel_event.is_set()
        remaining = None if deadline is None else deadline - time.monotonic()
        timed_out = not cancelled and remaining is not None and remaining <= 0
        if errors or cancelled or timed_out:
            drain_until = time.monotonic() + (_CANCEL_RESPONSE_SECONDS if cancelled else _READER_GRACE_SECONDS)
            stop_process(process, drain_until=drain_until)
            return cancelled, timed_out, drain_until
        if process.poll() is not None:
            drain_until = time.monotonic() + _READER_GRACE_SECONDS
            stop_process(process, drain_until=drain_until)
            return False, False, drain_until
        slot = _POLL_SECONDS if remaining is None else min(_POLL_SECONDS, remaining)
        if cancel_event is not None:
            cancel_event.wait(slot)
        else:
            time.sleep(slot)
