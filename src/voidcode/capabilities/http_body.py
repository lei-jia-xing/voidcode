"""Incremental wire- and decompressed-byte bounded HTTP body decoding."""

from __future__ import annotations

import time
import zlib
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

_STREAM_CHUNK_BYTES = 16 * 1024


class BodyCancelledError(Exception):
    """Raised when cancellation interrupts body streaming."""


class BodyTimeoutError(Exception):
    """Raised when monotonic deadline expires during body streaming."""


class BodyTooLargeError(Exception):
    """Raised when compressed wire bytes or decompressed bytes exceed the cap."""


class UnsupportedEncodingError(Exception):
    """Raised for unimplemented or unsafe ``Content-Encoding`` codecs."""

    def __init__(self, encoding: str) -> None:
        self.encoding = encoding
        super().__init__(encoding)


class CorruptedCompressedBodyError(Exception):
    """Raised when compressed bytes fail zlib/gzip verification."""


class TruncatedCompressedBodyError(Exception):
    """Raised when a compressed HTTP stream ends before codec EOF."""


class _DeflateStreamDecoder:
    """Incremental RFC 1950 zlib / RFC 1951 raw deflate decoder with bounded output."""

    def __init__(self) -> None:
        self._zlib = zlib.decompressobj(wbits=zlib.MAX_WBITS)
        self._raw_fallback = True
        self._emitted = False

    @property
    def unconsumed_tail(self) -> bytes:
        return self._zlib.unconsumed_tail

    @property
    def eof(self) -> bool:
        return self._zlib.eof

    def decompress(self, data: bytes, *, max_length: int) -> bytes:
        try:
            out = self._zlib.decompress(data, max_length=max_length)
        except zlib.error:
            if not self._raw_fallback or self._emitted:
                raise
            self._raw_fallback = False
            self._zlib = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
            out = self._zlib.decompress(data, max_length=max_length)
        else:
            self._raw_fallback = False
        if out:
            self._emitted = True
        return out

    def flush(self, length: int) -> bytes:
        return self._zlib.flush(length)


class _GzipStreamDecoder:
    """Thin wrapper unifying gzip decompressor calls with bounded ``max_length``."""

    def __init__(self) -> None:
        self._zlib = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)

    @property
    def unconsumed_tail(self) -> bytes:
        return self._zlib.unconsumed_tail

    @property
    def eof(self) -> bool:
        return self._zlib.eof

    def decompress(self, data: bytes, *, max_length: int) -> bytes:
        return self._zlib.decompress(data, max_length=max_length)

    def flush(self, length: int) -> bytes:
        return self._zlib.flush(length)


def _content_decoders(raw_encoding: str) -> list[_GzipStreamDecoder | _DeflateStreamDecoder] | None:
    codings = [item.strip().lower() for item in raw_encoding.split(",") if item.strip()]
    decoders: list[_GzipStreamDecoder | _DeflateStreamDecoder] = []
    for coding in codings:
        if coding == "identity":
            continue
        if coding in {"gzip", "x-gzip"}:
            decoders.append(_GzipStreamDecoder())
        elif coding == "deflate":
            decoders.append(_DeflateStreamDecoder())
        else:
            return None
    # Multiple Content-Encoding headers/codings are listed in encode order, so decode outer-last.
    return list(reversed(decoders))


def _pump_decoders(
    stage_idx: int,
    chunk: bytes | None,
    decoders: list[_GzipStreamDecoder | _DeflateStreamDecoder],
    raw: bytearray,
    *,
    cap: int,
) -> bool:
    """Incrementally decompress *chunk* (or flush on ``None``) without exceeding *cap* bytes."""
    if stage_idx == len(decoders):
        if chunk is None:
            return True
        if len(raw) + len(chunk) > cap:
            return False
        raw.extend(chunk)
        return True
    stage = decoders[stage_idx]
    if chunk is None:
        while True:
            rem = cap - len(raw)
            step = 1 if rem <= 0 else min(_STREAM_CHUNK_BYTES, rem + 1)
            out = stage.flush(step)
            if not out:
                break
            if not _pump_decoders(stage_idx + 1, out, decoders, raw, cap=cap):
                return False
            if len(out) < step:
                break
        return _pump_decoders(stage_idx + 1, None, decoders, raw, cap=cap)
    pending = chunk
    while pending:
        rem = cap - len(raw)
        step = 1 if rem <= 0 else min(_STREAM_CHUNK_BYTES, rem + 1)
        out = stage.decompress(pending, max_length=step)
        if rem <= 0 and (out or stage.unconsumed_tail):
            return False
        if out and not _pump_decoders(stage_idx + 1, out, decoders, raw, cap=cap):
            return False
        pending = stage.unconsumed_tail
        if not pending:
            break
    return True


def read_bounded_http_bytes(
    response: httpx.Response,
    *,
    max_bytes: int,
    is_cancelled: Callable[[], bool],
    deadline: float | None = None,
) -> bytes:
    """Stream raw HTTP wire bytes and decompress incrementally under hard memory caps."""
    raw = bytearray()
    if response.is_stream_consumed:
        for chunk in response.iter_bytes(chunk_size=_STREAM_CHUNK_BYTES):
            if is_cancelled():
                raise BodyCancelledError
            if deadline is not None and time.monotonic() > deadline:
                raise BodyTimeoutError
            if len(raw) + len(chunk) > max_bytes:
                raise BodyTooLargeError
            raw.extend(chunk)
        return bytes(raw)

    raw_encoding = response.headers.get("content-encoding", "").strip()
    decoders = _content_decoders(raw_encoding) if raw_encoding else []
    if decoders is None:
        raise UnsupportedEncodingError(raw_encoding)

    wire_bytes = 0
    try:
        for wire_chunk in response.iter_raw():
            if is_cancelled():
                raise BodyCancelledError
            if deadline is not None and time.monotonic() > deadline:
                raise BodyTimeoutError
            wire_bytes += len(wire_chunk)
            if wire_bytes > max_bytes:
                raise BodyTooLargeError
            if not _pump_decoders(0, wire_chunk, decoders, raw, cap=max_bytes):
                raise BodyTooLargeError
        if is_cancelled():
            raise BodyCancelledError
        if not _pump_decoders(0, None, decoders, raw, cap=max_bytes):
            raise BodyTooLargeError
        if any(not decoder.eof for decoder in decoders):
            raise TruncatedCompressedBodyError
    except zlib.error as exc:
        raise CorruptedCompressedBodyError from exc
    return bytes(raw)
