"""Supervised process entries: identity, log targets, stdin I/O, and owned-tree cleanup."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Final

from voidcode.sdk.observed_effects import ObservedEffects
from voidcode.sdk.services import ProcessFailure, ProcessHandle

from ..artifacts import MAX_PAGE_BYTES
from ._procfs import descendants, remaining_group, stop_process
from ._timing import _STOP_GRACE_SECONDS, _WRITE_DEADLINE_SECONDS, _WRITE_POLL_SECONDS

if TYPE_CHECKING:
    import psutil

    from ._transport import _LiveStdio


@dataclass(slots=True)
class _Background:
    """One supervised process: identity, group, stdin pipe, and its log targets."""

    process_id: str
    owner: str
    session_id: str
    pid: int
    start_time: str
    stdout_path: Path
    stderr_path: Path
    process: subprocess.Popen[bytes]
    #: Whether this generation service is restricted to read-only query leases.
    query_service: bool = False
    children: tuple[psutil.Process, ...] = ()
    collect: Callable[[], ObservedEffects | None] | None = None
    _effects: ObservedEffects | None = field(default=None, init=False)
    _report_error: str | None = field(default=None, init=False)
    stop_requested: bool = field(default=False, init=False)
    _settlement_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: Live stdout tee for services spawned with ``live_stdio=True``.
    live: _LiveStdio | None = None
    #: Session event tip when spawned, used to scope ``after_sequence`` queries and cancellations.
    spawn_sequence: int | None = None

    def running(self) -> bool:
        return self.process.poll() is None

    def settle_report(self) -> None:
        """Collect once. A bad report belongs to this job and cannot block cleanup of the others."""
        if self.running():
            return
        with self._settlement_lock:
            if self.collect is None:
                return
            collect, self.collect = self.collect, None
            try:
                self._effects = collect()
            except ProcessFailure as exc:
                self._report_error = exc.detail
            else:
                if self._effects is None and not self.stop_requested:
                    self._report_error = f"isolated process {self.process_id!r} exited without a report (exit {self.process.returncode})"

    def effects(self) -> ObservedEffects | None:
        self.settle_report()
        if self._report_error is not None:
            raise ProcessFailure("sandbox_failed", self._report_error)
        return self._effects

    def handle(self) -> ProcessHandle:
        running = self.running()
        if not running:
            self.settle_report()
        return ProcessHandle(
            process_id=self.process_id,
            pid=self.pid,
            start_time=self.start_time,
            stdout_path=str(self.stdout_path),
            stderr_path=str(self.stderr_path),
            running=running,
            exit_code=None if running else self.process.returncode,
        )


#: Exited background entries retained per owner/session; live jobs are never evicted.
MAX_EXITED_BACKGROUND_PER_SESSION: Final[int] = 64


def _refresh_tree(entry: _Background) -> None:
    if entry.running():
        entry.children = tuple(set(entry.children).union(descendants(entry.pid)))


def _write_blocking_bounded(
    process_id: str,
    pipe: IO[bytes],
    data: bytes,
    *,
    deadline: float,
    cancel_event: threading.Event | None,
) -> int:
    """Chunked pipe writer for platforms lacking non-blocking pipe descriptors."""
    payload = memoryview(data)
    written = 0
    write_lock = threading.Lock()
    done = threading.Event()
    failure: BaseException | None = None

    def _writer() -> None:
        nonlocal written, failure
        offset = 0
        try:
            while offset < len(payload):
                if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline:
                    break
                chunk = payload[offset : offset + 4096]
                count = pipe.write(chunk)
                pipe.flush()
                step = len(chunk) if count is None else count
                if step <= 0:
                    break
                with write_lock:
                    written += step
                offset += step
        except (BrokenPipeError, OSError, ValueError) as exc:
            failure = exc
        finally:
            done.set()

    worker = threading.Thread(target=_writer, name=f"core-stdin-{process_id[:16]}", daemon=True)
    worker.start()
    while not done.is_set():
        if cancel_event is not None and cancel_event.is_set():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done.wait(timeout=min(remaining, _WRITE_POLL_SECONDS))
    with write_lock:
        accepted = written
    if failure is not None and accepted == 0:
        raise ValueError(f"background process {process_id} is not reading its stdin: {failure}") from failure
    return accepted


def _write_entry(
    process_id: str,
    entry: _Background,
    data: bytes,
    *,
    deadline: float | None,
    cancel_event: threading.Event | None,
) -> int:
    """Write one supervised entry's stdin without an unbounded blocking write."""
    _refresh_tree(entry)
    pipe = entry.process.stdin
    if pipe is None:
        raise ValueError(f"background process {process_id} was started without a stdin pipe")
    if entry.process.poll() is not None:
        raise ValueError(f"background process {process_id} has exited")
    if deadline is None:
        deadline = time.monotonic() + _WRITE_DEADLINE_SECONDS
    if os.name != "posix" or not hasattr(os, "set_blocking"):
        return _write_blocking_bounded(process_id, pipe, data, deadline=deadline, cancel_event=cancel_event)
    try:
        fd = pipe.fileno()
        os.set_blocking(fd, False)
    except (OSError, ValueError) as exc:
        raise ValueError(f"background process {process_id} stdin is unavailable: {exc}") from exc
    payload = memoryview(data)
    written = 0
    try:
        while written < len(payload):
            if cancel_event is not None and cancel_event.is_set():
                break
            if time.monotonic() >= deadline:
                break
            try:
                count = os.write(fd, payload[written:])
            except BlockingIOError:
                # A full pipe is retried inside the deadline; no writer thread is ever parked.
                time.sleep(_WRITE_POLL_SECONDS)
                continue
            except (BrokenPipeError, OSError, ValueError) as exc:
                if written:
                    # Bytes already accepted are a real side effect; report them honestly.
                    break
                raise ValueError(f"background process {process_id} is not reading its stdin: {exc}") from exc
            if count <= 0:
                break
            written += count
    finally:
        try:
            os.set_blocking(fd, True)
        except OSError, ValueError:
            pass
    return written


def _close_entry_input(entry: _Background) -> None:
    pipe = entry.process.stdin
    if pipe is None:
        return
    try:
        pipe.close()
    except BrokenPipeError, OSError, ValueError:
        pass


def _read_entry_output(
    process_id: str,
    entry: _Background,
    *,
    stream: str,
    offset: int,
    limit: int,
) -> tuple[bytes, int, bool, bool]:
    _refresh_tree(entry)
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"unknown output stream: {stream!r}")
    if offset < 0:
        raise ValueError("process output offset must not be negative")
    if limit <= 0 or limit > MAX_PAGE_BYTES:
        raise ValueError(f"process output limit must be between 1 and {MAX_PAGE_BYTES}")
    path = entry.stdout_path if stream == "stdout" else entry.stderr_path
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(limit)
            total = handle.seek(0, os.SEEK_END)
    except OSError as exc:
        raise ValueError(f"background process {process_id} has no readable {stream}: {exc}") from exc
    return data, total, offset + len(data) >= total, entry.running()


def _cancel_entry(entry: _Background, *, drain_until: float | None = None) -> bool:
    if entry.running():
        entry.stop_requested = True
    if entry.live is not None:
        entry.live.close()
    _close_entry_input(entry)
    if drain_until is None:
        drain_until = time.monotonic() + 2 * _STOP_GRACE_SECONDS
    stopped = stop_process(entry.process, drain_until=drain_until, tracked=entry.children)
    entry.settle_report()
    return stopped


def _entry_settled(entry: _Background) -> bool:
    if entry.running() or remaining_group(entry.pid):
        return False
    entry.settle_report()
    return True


def _session_entries(
    entries: dict[str, _Background],
    session_id: str,
    *,
    after_sequence: int | None = None,
    exclude_query_services: bool = False,
) -> tuple[_Background, ...]:
    """Snapshot running entries for ``session_id`` matching sequence and query-service filters."""
    return tuple(
        entry
        for entry in entries.values()
        if entry.session_id == session_id
        and (not exclude_query_services or not entry.query_service)
        and entry.running()
        and (after_sequence is None or entry.spawn_sequence is None or entry.spawn_sequence > after_sequence)
    )


def _cancel_entries(targets: tuple[_Background, ...]) -> tuple[str, ...]:
    """Stop each target entry and return the ids confirmed stopped."""
    return tuple(entry.process_id for entry in targets if _cancel_entry(entry))


def _drain_bucket(lock: threading.Lock, bucket: dict[str, _Background]) -> list[_Background]:
    with lock:
        entries = list(bucket.values())
        bucket.clear()
    return entries
