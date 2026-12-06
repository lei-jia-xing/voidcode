"""Bounded log scanning and background-process polling."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Literal

import psutil

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ProcessHandle, ProcessOutput, ProcessServices

from . import background_limits as _limits
from .background_models import _StreamName


@dataclass(frozen=True, slots=True)
class _StreamScan:
    """One stream's log lines as read through the host's bounded byte windows."""

    lines: list[str]
    truncated: bool
    bytes_scanned: int


def _scan_stream(services: ProcessServices, process_id: str, stream: _StreamName) -> _StreamScan:
    """Every line of one stream's log, read out of the host's bounded byte windows.

    Lines retain endings with CRLF normalized to LF. The scan stops at a byte
    ceiling: a runaway log costs a bounded read, and the caller is told `truncated` rather than
    handed a silently short page. `bytes_scanned` is the honest byte cursor for the next read.
    """
    chunks: list[bytes] = []
    offset = 0
    while True:
        remaining = _limits._LOG_SCAN_BYTES - offset
        if remaining <= 0:
            text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
            return _StreamScan(lines=text.splitlines(keepends=True), truncated=True, bytes_scanned=offset)
        page = services.read_process_output(process_id, stream=stream, offset=offset, limit=min(_limits._LOG_PAGE_BYTES, remaining))
        offset += len(page.data)
        chunks.append(page.data)
        if page.eof or not page.data:
            text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
            return _StreamScan(lines=text.splitlines(keepends=True), truncated=not page.eof, bytes_scanned=offset)


def _wait_for_ready(services: ProcessServices, process_id: str, *, pattern: str | None, timeout: float, context: ToolContext) -> bool | None:
    """Whether the process printed `pattern`; `None` when not requested or waiting was cancelled.

    Both streams are polled from the byte the last poll consumed, keeping the legacy tail window,
    and a process that exits first ends the wait without waiting out the whole timeout.
    """
    if pattern is None:
        return None
    deadline = time.monotonic() + timeout
    offsets = {"stdout": 0, "stderr": 0}
    scanned = {"stdout": b"", "stderr": b""}
    while True:
        running = False
        drained = True
        for stream in ("stdout", "stderr"):
            if context.abort_signal is not None and context.abort_signal.cancelled:
                return None
            page = services.read_process_output(process_id, stream=stream, offset=offsets[stream], limit=_limits._LOG_PAGE_BYTES)
            offsets[stream] += len(page.data)
            running = running or page.running
            drained = drained and page.eof
            if not page.data:
                continue
            window = scanned[stream] + page.data
            scanned[stream] = window[-_limits._READY_SCAN_BYTES :]
            text = window.decode("utf-8", errors="replace").replace("\r\n", "\n")
            if any(pattern in line for line in text.splitlines()):
                return True
        if (not running and drained) or time.monotonic() >= deadline:
            return False
        time.sleep(_limits._PROCESS_POLL_SECONDS)


@dataclass(frozen=True, slots=True)
class _ProcessWaitResult:
    handle: ProcessHandle
    status: Literal["completed", "timed_out", "cancelled", "pattern_matched"]
    matched_lines: tuple[str, ...] = ()


_NOTIFY_LOCK = threading.Lock()
_NOTIFY_CURSORS: dict[tuple[str, str], dict[_StreamName, int]] = {}


def detect_restart_orphan(pid: int, start_time: str, session_id: str) -> bool:
    """Whether ``pid`` is a live VoidCode session process surviving across a host restart."""
    if pid <= 0 or not start_time or not session_id:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if f"{proc.create_time():.6f}" != start_time:
            return False
        env = proc.environ()
    except psutil.Error, OSError:
        return False
    return env.get("VOIDCODE_SESSION_EXEC") == session_id


def scan_notify_lines(
    services: ProcessServices,
    process_id: str,
    *,
    session_id: str,
    pattern: str,
    limit_matches: int = 20,
) -> tuple[str, ...]:
    """Scan new bytes since the last cursor and return new matching lines."""
    if not pattern:
        return ()
    try:
        compiled = re.compile(pattern)
    except re.error:
        compiled = re.compile(re.escape(pattern))
    key = (session_id, process_id)
    with _NOTIFY_LOCK:
        cursors = dict(_NOTIFY_CURSORS.get(key, {"stdout": 0, "stderr": 0}))
    matches: list[str] = []
    for stream in ("stdout", "stderr"):
        offset = cursors[stream]
        buffered = b""
        last_page: ProcessOutput | None = None
        while True:
            page = services.read_process_output(process_id, stream=stream, offset=offset, limit=_limits._LOG_PAGE_BYTES)
            last_page = page
            if not page.data:
                break
            buffered += page.data
            offset += len(page.data)
            if page.eof or len(buffered) >= _limits._READY_SCAN_BYTES:
                break
        if buffered and last_page is not None:
            # Advance only through the final complete newline unless the process exited/EOF'd at end without \n.
            last_nl = buffered.rfind(b"\n")
            chunk_bytes = b""
            if last_nl >= 0:
                consume_len = last_nl + 1
                cursors[stream] = cursors[stream] + consume_len
                chunk_bytes = buffered[:consume_len]
            elif not last_page.running and last_page.eof:
                cursors[stream] = offset
                chunk_bytes = buffered
            if chunk_bytes:
                chunk_text = chunk_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
                for line in chunk_text.splitlines():
                    if compiled.search(line):
                        matches.append(f"[{stream}] {line}")
                        if len(matches) >= limit_matches:
                            break
        if len(matches) >= limit_matches:
            break
    with _NOTIFY_LOCK:
        _NOTIFY_CURSORS[key] = cursors
    return tuple(matches)


def _wait_for_exit(
    services: ProcessServices,
    handle: ProcessHandle,
    *,
    timeout: float,
    context: ToolContext,
    notify_pattern: str | None = None,
) -> _ProcessWaitResult | None:
    """Wait for this supervised process to exit, match ``notify_pattern``, time out, or be cancelled."""
    deadline = time.monotonic() + timeout
    while True:
        if notify_pattern:
            matched = scan_notify_lines(
                services,
                handle.process_id,
                session_id=context.session_id,
                pattern=notify_pattern,
            )
            if matched:
                current = next((c for c in services.list_processes() if c.process_id == handle.process_id), handle)
                return _ProcessWaitResult(current, "pattern_matched", matched_lines=matched)
        if not handle.running:
            break
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return _ProcessWaitResult(handle, "cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _ProcessWaitResult(handle, "timed_out")
        time.sleep(min(_limits._PROCESS_POLL_SECONDS, remaining))
        current = next((candidate for candidate in services.list_processes() if candidate.process_id == handle.process_id), None)
        if current is None:
            return None
        handle = current
    return _ProcessWaitResult(handle, "completed")
