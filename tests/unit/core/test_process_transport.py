"""Core-owned live service stdio: tee, bounded writes, EOF, and cancellation."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from voidcode.core.processes import ProcessRegistry


def _python(*lines: str) -> list[str]:
    return [sys.executable, "-c", "\n".join(lines)]


def _spawn(registry: ProcessRegistry, tmp_path: Path, script: list[str], *, process_id: str = "live-1"):
    return registry.spawn(
        script,
        owner="mcp",
        session_id="session-1",
        cwd=tmp_path,
        env=None,
        stdin=True,
        stdout_path=tmp_path / "service.stdout",
        stderr_path=tmp_path / "service.stderr",
        process_id=process_id,
        service=True,
        live_stdio=True,
    )


def _wait_exit(registry: ProcessRegistry, process_id: str) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not registry.list_background(owner="mcp", session_id="session-1")[0].running:
            return
        time.sleep(0.01)
    raise AssertionError("live service did not exit")


def test_live_stdio_tees_raw_stdout_and_stderr_and_closes_input(tmp_path: Path) -> None:
    registry = ProcessRegistry()
    handle = _spawn(
        registry,
        tmp_path,
        _python(
            "import sys",
            "sys.stdout.buffer.write(b'out\\x00\\xff\\r\\n')",
            "sys.stdout.buffer.flush()",
            "sys.stderr.buffer.write(b'err\\n')",
            "sys.stderr.buffer.flush()",
            "for line in sys.stdin.buffer:",
            "    sys.stdout.buffer.write(line.upper())",
            "    sys.stdout.buffer.flush()",
        ),
    )
    transport = registry.open_transport(handle.process_id, owner="mcp", session_id="session-1", cancel_event=None)
    try:
        assert transport.read(7) == b"out\x00\xff\r\n"
        assert transport.write(b"hello\n") == 6
        assert transport.read(6) == b"HELLO\n"
        transport.close_input()
        _wait_exit(registry, handle.process_id)
        assert transport.read(1) == b""
    finally:
        transport.close()
        assert registry.cancel(handle.process_id, owner="mcp", session_id="session-1")

    stdout, _total, _eof, _running = registry.read_output(
        handle.process_id, stream="stdout", offset=0, limit=65536, owner="mcp", session_id="session-1"
    )
    stderr, _total, _eof, _running = registry.read_output(
        handle.process_id, stream="stderr", offset=0, limit=65536, owner="mcp", session_id="session-1"
    )
    assert stdout == b"out\x00\xff\r\nHELLO\n"
    assert stderr == b"err\n"


def test_close_unblocks_a_live_reader_without_stopping_spool_drain(tmp_path: Path) -> None:
    registry = ProcessRegistry()
    handle = _spawn(registry, tmp_path, _python("import time", "time.sleep(30)"))
    transport = registry.open_transport(handle.process_id, owner="mcp", session_id="session-1", cancel_event=None)
    result: list[bytes] = []

    def read() -> None:
        result.append(transport.read(1))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    transport.close()
    reader.join(timeout=5)

    assert not reader.is_alive()
    assert result == [b""]
    assert registry.cancel(handle.process_id, owner="mcp", session_id="session-1")


def test_transport_reopen_rebinds_the_current_cancellation_event(tmp_path: Path) -> None:
    registry = ProcessRegistry()
    handle = _spawn(
        registry,
        tmp_path,
        _python(
            "import sys",
            "for line in sys.stdin.buffer:",
            "    sys.stdout.buffer.write(line)",
            "    sys.stdout.buffer.flush()",
        ),
    )
    old_cancel = threading.Event()
    current_cancel = threading.Event()
    first = registry.open_transport(handle.process_id, owner="mcp", session_id="session-1", cancel_event=old_cancel)
    second = registry.open_transport(handle.process_id, owner="mcp", session_id="session-1", cancel_event=current_cancel)
    try:
        old_cancel.set()
        assert second.write(b"one\n") == 4
        assert second.read(4) == b"one\n"
        assert first.handle.process_id == second.handle.process_id == handle.process_id
    finally:
        second.close()
        first.close()
        assert registry.cancel(handle.process_id, owner="mcp", session_id="session-1")


def test_transport_rejects_foreign_session_and_non_live_service(tmp_path: Path) -> None:
    registry = ProcessRegistry()
    handle = _spawn(registry, tmp_path, _python("import time", "time.sleep(30)"))
    try:
        with pytest.raises(ValueError, match="owner/session"):
            registry.open_transport(handle.process_id, owner="mcp", session_id="other", cancel_event=None)
    finally:
        assert registry.cancel(handle.process_id, owner="mcp", session_id="session-1")

    plain = registry.spawn(
        _python("import time", "time.sleep(30)"),
        owner="mcp",
        session_id="session-1",
        cwd=tmp_path,
        env=None,
        stdin=True,
        stdout_path=tmp_path / "plain.stdout",
        stderr_path=tmp_path / "plain.stderr",
        process_id="plain",
        service=True,
    )
    try:
        with pytest.raises(ValueError, match="no live stdio"):
            registry.open_transport(plain.process_id, owner="mcp", session_id="session-1", cancel_event=None)
    finally:
        assert registry.cancel(plain.process_id, owner="mcp", session_id="session-1")
