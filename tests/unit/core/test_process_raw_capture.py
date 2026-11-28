"""Raw one-shot capture preserves bytes, bounds, prefixes, and store failures."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from voidcode.core.artifacts import ArtifactStore
from voidcode.core.processes import ProcessRegistry
from voidcode.core.processes._capture import _RawCaptureSpec


def _python(*lines: str) -> list[str]:
    return [sys.executable, "-c", "\n".join(lines)]


def _spec(store: ArtifactStore) -> _RawCaptureSpec:
    return _RawCaptureSpec(store=store, owner="raw-test", media_type="application/octet-stream")


def _artifact_bytes(store: ArtifactStore, reference) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while True:
        data, _total, eof, _media = store.read(reference.sha256, offset=offset, limit=65536)
        chunks.append(data)
        if eof:
            return b"".join(chunks)
        offset += len(data)


def test_raw_capture_round_trips_invalid_utf8_nul_and_crlf(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    stdout = b"out\x00\xff\r\n"
    stderr = b"err\x80\n"
    result = ProcessRegistry().run(
        _python(
            "import sys",
            f"sys.stdout.buffer.write({stdout!r})",
            f"sys.stderr.buffer.write({stderr!r})",
        ),
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_seconds=10,
        max_output_bytes=1024,
        raw_capture=_spec(store),
    )

    assert result.exit_code == 0
    assert result.stdout == result.stderr == ""
    assert result.truncated is False
    assert result.raw[0].artifact is not None and result.raw[1].artifact is not None
    assert _artifact_bytes(store, result.raw[0].artifact) == stdout
    assert _artifact_bytes(store, result.raw[1].artifact) == stderr
    assert result.raw[0].artifact.media_type == "application/octet-stream"


def test_raw_capture_enforces_per_stream_bounds(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    result = ProcessRegistry().run(
        _python("import sys", "sys.stdout.buffer.write(b'abcdef')", "sys.stderr.buffer.write(b'xyz')"),
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_seconds=10,
        max_output_bytes=4,
        raw_capture=_spec(store),
    )

    assert result.truncated is True
    assert (result.raw[0].bytes_captured, result.raw[0].bytes_dropped) == (4, 2)
    assert (result.raw[1].bytes_captured, result.raw[1].bytes_dropped) == (3, 0)
    assert result.raw[0].artifact is not None and result.raw[1].artifact is not None
    assert _artifact_bytes(store, result.raw[0].artifact) == b"abcd"
    assert _artifact_bytes(store, result.raw[1].artifact) == b"xyz"


def test_raw_capture_publishes_the_cancelled_prefix(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    cancelled = threading.Event()
    marker = tmp_path / "prefix-written"

    def cancel_after_prefix() -> None:
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        cancelled.set()

    watcher = threading.Thread(target=cancel_after_prefix, daemon=True)
    watcher.start()
    try:
        result = ProcessRegistry().run(
            _python(
                "import sys, time",
                "from pathlib import Path",
                "sys.stdout.buffer.write(b'prefix')",
                "sys.stdout.buffer.flush()",
                f"Path({str(marker)!r}).write_text('ready')",
                "time.sleep(30)",
            ),
            cwd=tmp_path,
            env=None,
            stdin=None,
            timeout_seconds=None,
            max_output_bytes=1024,
            cancel_event=cancelled,
            raw_capture=_spec(store),
        )
    finally:
        watcher.join(timeout=5)

    assert result.cancelled is True
    assert result.raw[0].artifact is not None
    assert _artifact_bytes(store, result.raw[0].artifact) == b"prefix"


def test_raw_capture_store_finish_failure_preserves_exit_and_other_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    original = store.finish
    calls = {"count": 0}

    def fail_first(spill_id: str):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("finish refused")
        return original(spill_id)

    monkeypatch.setattr(store, "finish", fail_first)
    result = ProcessRegistry().run(
        _python("import sys", "sys.stdout.buffer.write(b'out')", "sys.stderr.buffer.write(b'err')"),
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_seconds=10,
        max_output_bytes=1024,
        raw_capture=_spec(store),
    )

    assert result.exit_code == 0
    assert result.raw[0].artifact is None
    assert result.raw[0].capture_error == "OSError: finish refused"
    assert (result.raw[0].bytes_captured, result.raw[0].bytes_dropped) == (0, 3)
    assert result.raw[1].artifact is not None
    assert _artifact_bytes(store, result.raw[1].artifact) == b"err"
    assert result.truncated is True


def test_raw_capture_discards_spills_when_spawn_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ArtifactStore(tmp_path / "artifacts")

    def fail_spawn(*_args: object, **_kwargs: object):
        raise OSError("spawn refused")

    monkeypatch.setattr("voidcode.core.processes._exec.subprocess.Popen", fail_spawn)
    with pytest.raises(Exception, match="failed to start process"):
        ProcessRegistry().run(
            _python("print('never')"),
            cwd=tmp_path,
            env=None,
            stdin=None,
            timeout_seconds=10,
            max_output_bytes=1024,
            raw_capture=_spec(store),
        )

    assert list(store.root.glob(".spill-*")) == []


def test_text_capture_default_keeps_replacement_decoding_and_crlf_normalization(tmp_path: Path) -> None:
    result = ProcessRegistry().run(
        _python("import sys", "sys.stdout.buffer.write(b'a\\xff\\r\\n')"),
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_seconds=10,
        max_output_bytes=1024,
    )

    assert result.raw == ()
    assert result.stdout == "a\ufffd\n"
