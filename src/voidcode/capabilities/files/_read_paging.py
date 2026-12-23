"""Bounded raw-byte line splitting, incremental UTF-8 paging, and read DTOs."""

from __future__ import annotations

import codecs
import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, NoReturn, Protocol

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import MAX_RESOURCE_PAGE_BYTES, format_resource_text
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import OpaqueToolBody, OutputBounds, ReadObservation, TextOutput, ToolOutput

from ..tool_errors import raise_tool_diagnostic

DEFAULT_READ_LIMIT = 2000
MAX_LINE_LENGTH = 2000
#: The rendered content budget leaves room for the TextOutput summary, hash,
#: cursor, and JSON envelope inside TOOL_OUTPUT_BYTES.
MAX_PAGE_CONTENT_BYTES = MAX_RESOURCE_PAGE_BYTES
BINARY_SNIFF_BYTES = 4096
_READ_CHUNK_BYTES = 8 * 1024
_MAX_RETAINED_LINE_BYTES = MAX_LINE_LENGTH * 4
_LINE_TRUNCATION_SUFFIX = f"... (line truncated to {MAX_LINE_LENGTH} chars)"


@dataclass(frozen=True, slots=True)
class ReadLine:
    line: int
    text: str
    truncated: bool

    def as_payload(self) -> dict[str, object]:
        return {"line": self.line, "text": self.text, "truncated": self.truncated}


@dataclass(frozen=True, slots=True)
class ReadResultBody:
    """Typed observation of one rendered workspace-file page.

    ``content_hash`` and ``line_count`` are whole-file facts: they are present
    only when this page actually consumed the file from offset 1 to EOF.
    """

    line_count: int | None
    offset: int
    limit: int
    next_offset: int | None
    truncated: bool
    partial: bool
    byte_count: int
    content_hash: str | None
    lines: tuple[ReadLine, ...]
    raw_content: str

    @property
    def whole_file(self) -> bool:
        return (
            self.offset == 1
            and self.next_offset is None
            and self.content_hash is not None
            and self.line_count == len(self.lines)
            and not self.truncated
            and all(not line.truncated for line in self.lines)
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "type": "file",
            "line_count": self.line_count,
            "offset": self.offset,
            "limit": self.limit,
            "next_offset": self.next_offset,
            "truncated": self.truncated,
            "partial": self.partial,
            "byte_count": self.byte_count,
            "content_hash": self.content_hash,
            "lines": [line.as_payload() for line in self.lines],
            "raw_content": self.raw_content,
        }


@dataclass(frozen=True, slots=True)
class _ReadOutcome:
    output: ToolOutput
    body: ReadResultBody | OpaqueToolBody
    coverage: tuple[ReadObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class _RawLine:
    data: bytes
    ending: bytes
    clipped: bool


class _ReadCancelled(Exception):
    """Cancellation landed inside the bounded line scan."""


class _RawLineSplitter:
    """Split raw bytes into bounded lines without decoding unseen bytes."""

    __slots__ = ("_awaiting_lf", "_buffer", "_clipped", "_line_started", "_max_retained", "_parts")

    def __init__(self, max_retained: int = _MAX_RETAINED_LINE_BYTES) -> None:
        self._max_retained = max_retained
        self._buffer = b""
        self._parts = bytearray()
        self._clipped = False
        self._line_started = False
        self._awaiting_lf = False

    def has_buffered_content(self) -> bool:
        """True when bytes for a line beyond the delivered one are already buffered."""
        return bool(self._buffer) or self._awaiting_lf or self._line_started

    def clipped_pending(self) -> bool:
        """True when the open line already exceeds the retained cap and is still growing."""
        return self._line_started and self._clipped and not self._awaiting_lf

    def visible_prefix(self) -> bytes:
        """The retained raw prefix of the currently open line."""
        return bytes(self._parts)

    def feed(self, chunk: bytes, *, eof: bool = False) -> list[_RawLine]:
        if chunk:
            self._buffer += chunk
        completed: list[_RawLine] = []
        while True:
            if self._awaiting_lf:
                if self._buffer:
                    if self._buffer[0] == 0x0A:
                        self._buffer = self._buffer[1:]
                        completed.append(self._emit(b"\r\n"))
                    else:
                        completed.append(self._emit(b"\r"))
                    self._awaiting_lf = False
                    continue
                if eof:
                    self._awaiting_lf = False
                    completed.append(self._emit(b"\r"))
                break
            lf_at = self._buffer.find(b"\n")
            cr_at = self._buffer.find(b"\r")
            if cr_at != -1 and (lf_at == -1 or cr_at < lf_at):
                if cr_at + 1 < len(self._buffer):
                    self._append(self._buffer[:cr_at])
                    if self._buffer[cr_at + 1] == 0x0A:
                        self._buffer = self._buffer[cr_at + 2 :]
                        completed.append(self._emit(b"\r\n"))
                    else:
                        self._buffer = self._buffer[cr_at + 1 :]
                        completed.append(self._emit(b"\r"))
                    continue
                if eof:
                    self._append(self._buffer[:cr_at])
                    self._buffer = b""
                    completed.append(self._emit(b"\r"))
                    continue
                self._append(self._buffer[:cr_at])
                self._buffer = b""
                self._awaiting_lf = True
                break
            if lf_at != -1:
                self._append(self._buffer[:lf_at])
                self._buffer = self._buffer[lf_at + 1 :]
                completed.append(self._emit(b"\n"))
                continue
            self._append(self._buffer)
            self._buffer = b""
            break
        if eof and not self._awaiting_lf and self._line_started:
            completed.append(self._emit(b""))
        return completed

    def _append(self, data: bytes) -> None:
        if not data:
            return
        self._line_started = True
        if self._clipped:
            return
        room = self._max_retained - len(self._parts)
        if len(data) > room:
            self._parts.extend(data[:room])
            self._clipped = True
        else:
            self._parts.extend(data)

    def _emit(self, ending: bytes) -> _RawLine:
        line = _RawLine(bytes(self._parts), ending, self._clipped)
        self._parts = bytearray()
        self._clipped = False
        self._line_started = False
        return line


def _decode_line_text(raw: _RawLine) -> tuple[str, bool]:
    """Decode only this line's retained bytes; unseen later bytes stay untouched."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        text = decoder.decode(raw.data, final=not raw.clipped)
    except UnicodeDecodeError:
        raise_tool_diagnostic(
            message="read only supports UTF-8 text files",
            error_kind="tool_input_mismatch",
            reason="unsupported_encoding",
            retry_guidance="Use a binary or external tool for non-UTF-8 content.",
        )
    clipped = raw.clipped
    if len(text) > MAX_LINE_LENGTH:
        text = text[:MAX_LINE_LENGTH]
        clipped = True
    if clipped:
        return f"{text}{_LINE_TRUNCATION_SUFFIX}", True
    return text, False


class _PageBuilder:
    """Render at most one page; keep counting lines when the caller needs EOF."""

    __slots__ = (
        "bytes_used",
        "clipped",
        "done",
        "has_more",
        "limit",
        "offset",
        "prefix_closed",
        "raw_lines",
        "raw_prefix",
        "rendered",
        "total_lines",
    )

    def __init__(self, offset: int, limit: int) -> None:
        self.offset = offset
        self.limit = limit
        self.rendered: list[ReadLine] = []
        self.raw_lines: list[str] = []
        self.raw_prefix = bytearray()
        self.prefix_closed = False
        self.bytes_used = 0
        self.total_lines = 0
        self.clipped = False
        self.has_more = False
        self.done = False

    def captured_prefix(self) -> bytes:
        return bytes(self.raw_prefix)

    def consume(self, raw: _RawLine) -> None:
        self.total_lines += 1
        if self.done:
            self.has_more = True
            return
        if self.total_lines < self.offset:
            return
        if len(self.rendered) >= self.limit:
            self.has_more = True
            self.done = True
            return
        text, clipped = _decode_line_text(raw)
        raw_line = f"{text}{raw.ending.decode('ascii')}"
        encoded_size = len(raw_line.encode("utf-8"))
        if self.bytes_used + encoded_size > MAX_PAGE_CONTENT_BYTES:
            self.has_more = True
            self.done = True
            return
        if not self.prefix_closed:
            self.raw_prefix.extend(raw.data)
            if raw.clipped:
                self.prefix_closed = True
            else:
                self.raw_prefix.extend(raw.ending)
        self.rendered.append(ReadLine(self.total_lines, text, clipped))
        self.raw_lines.append(raw_line)
        self.bytes_used += encoded_size
        self.clipped = self.clipped or clipped
        if len(self.rendered) >= self.limit:
            self.done = True


def _scan_normal_page(
    source: BinaryIO,
    *,
    offset: int,
    limit: int,
    context: ToolContext,
) -> tuple[_PageBuilder, bool, bool, str | None, bytes | None]:
    """Scan only through the page plus a one-byte EOF probe."""
    splitter = _RawLineSplitter()
    page = _PageBuilder(offset, limit)
    digest = hashlib.sha256() if offset == 1 else None
    while True:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            raise _ReadCancelled
        chunk = source.read(_READ_CHUNK_BYTES)
        if digest is not None:
            digest.update(chunk)
        eof = not chunk
        lines = splitter.feed(chunk, eof=eof)
        for index, raw in enumerate(lines):
            page.consume(raw)
            if page.clipped:
                return page, eof, True, None, page.captured_prefix()
            if page.done:
                if page.has_more or index + 1 < len(lines) or splitter.has_buffered_content():
                    page.has_more = True
                    return page, False, False, None, None
                if eof:
                    return page, True, False, digest.hexdigest() if digest is not None else None, None
                probe = source.read(1)
                if probe:
                    page.has_more = True
                    return page, False, False, None, None
                return page, True, False, digest.hexdigest() if digest is not None else None, None
        if not page.done and splitter.clipped_pending() and page.total_lines + 1 >= offset:
            return page, eof, True, None, page.captured_prefix() + splitter.visible_prefix()
        if eof:
            return page, True, False, digest.hexdigest() if digest is not None else None, None


def _raise_recovery_changed(relative_path: str) -> NoReturn:
    raise_tool_diagnostic(
        message=f"file changed while preparing long-line recovery; retry read: {relative_path}",
        error_kind="stale_read",
        reason="file_changed_during_recovery",
        retry_guidance="Retry the read; the file changed between the page read and the artifact pass.",
        details={"path": relative_path},
    )


def _scan_full_page(
    source: BinaryIO,
    *,
    offset: int,
    limit: int,
    context: ToolContext,
) -> tuple[_PageBuilder, str, int]:
    """One full-file pass that renders the clipped page, counts lines, and hashes bytes."""
    digest = hashlib.sha256()
    page = _PageBuilder(offset, limit)
    splitter = _RawLineSplitter()
    bytes_read = 0
    while True:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            raise _ReadCancelled
        chunk = source.read(_READ_CHUNK_BYTES)
        if not chunk:
            for raw in splitter.feed(b"", eof=True):
                page.consume(raw)
            break
        bytes_read += len(chunk)
        digest.update(chunk)
        for raw in splitter.feed(chunk):
            page.consume(raw)
    return page, digest.hexdigest(), bytes_read


class ArtifactStreamSink(Protocol):
    """Minimal artifact-stream sink accepted by regular-file read helpers."""

    def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = ...) -> ArtifactReference: ...


def _spill_verified(
    candidate: Path,
    *,
    expected_digest: str,
    expected_bytes: int,
    services: ArtifactStreamSink,
    relative_path: str,
    context: ToolContext,
) -> ArtifactReference:
    """Spill the file for byte paging, proving it is the same version the page came from."""
    with candidate.open("rb") as source:

        def chunks() -> Iterator[bytes]:
            while True:
                if context.abort_signal is not None and context.abort_signal.cancelled:
                    raise _ReadCancelled
                chunk = source.read(_READ_CHUNK_BYTES)
                if not chunk:
                    return
                yield chunk

        artifact = services.spill_artifact_stream(chunks(), media_type="text/plain; charset=utf-8")
    if artifact.sha256 != expected_digest or artifact.bytes != expected_bytes:
        _raise_recovery_changed(relative_path)
    return artifact


def _assemble_page_outcome(
    page: _PageBuilder,
    *,
    line_count: int | None,
    content_hash: str | None,
    recovery_reference: ArtifactReference | None,
    relative_path: str,
    offset: int,
    limit: int,
) -> _ReadOutcome:
    truncated = page.has_more or page.clipped
    next_offset = offset + len(page.rendered) if page.has_more else None
    raw_content = "".join(page.raw_lines)
    body = ReadResultBody(
        line_count=line_count,
        offset=offset,
        limit=limit,
        next_offset=next_offset,
        truncated=truncated,
        partial=truncated,
        byte_count=page.bytes_used,
        content_hash=content_hash,
        lines=tuple(page.rendered),
        raw_content=raw_content,
    )

    coverage: tuple[ReadObservation, ...] = ()
    if body.whole_file:
        assert body.content_hash is not None and body.line_count is not None
        coverage = (
            ReadObservation(
                path=relative_path,
                content_hash=body.content_hash,
                lines=tuple(line.line for line in body.lines),
                line_count=body.line_count,
                whole_file=True,
                clipped=False,
            ),
        )

    summary = f"Read {len(page.rendered)} line(s) from {relative_path}"
    summary += "; output is truncated." if truncated else "."
    if recovery_reference is not None:
        summary += f" Full text: read(path={json.dumps(recovery_reference.uri)}, byte_offset=0)."
    return _ReadOutcome(
        output=format_resource_text(
            summary,
            raw_content=raw_content,
            content_hash=content_hash,
            next_offset=next_offset,
            truncated=truncated,
            partial=truncated,
            bounds=OutputBounds(truncated=truncated, partial=truncated, reference=recovery_reference, source=relative_path),
        ),
        body=body,
        coverage=coverage,
    )


def _with_line_numbers(outcome: _ReadOutcome, *, relative_path: str) -> _ReadOutcome:
    """Prefix rendered text lines with aligned 1-based line numbers while keeping ``body.raw_content`` raw."""
    body = outcome.body
    if not isinstance(body, ReadResultBody) or not body.lines or not isinstance(outcome.output, TextOutput):
        return outcome
    width = len(str(body.lines[-1].line))
    numbered_lines: list[str] = []
    raw_lines: list[str] = []
    pos = 0
    bytes_used = 0
    clipped = False
    raw = body.raw_content
    for entry in body.lines:
        end = pos + len(entry.text)
        if raw.startswith("\r\n", end):
            ending = "\r\n"
        elif end < len(raw) and raw[end] in ("\r", "\n"):
            ending = raw[end]
        else:
            ending = ""
        raw_line = f"{entry.text}{ending}"
        numbered_line = f"{entry.line:>{width}}: {raw_line}"
        encoded_len = len(numbered_line.encode("utf-8"))
        if bytes_used + encoded_len > MAX_PAGE_CONTENT_BYTES:
            clipped = True
            break
        numbered_lines.append(numbered_line)
        raw_lines.append(raw_line)
        bytes_used += encoded_len
        pos = end + len(ending)

    kept_lines = body.lines[: len(numbered_lines)]
    if clipped:
        truncated = True
        next_offset = body.offset + len(kept_lines)
        content_hash: str | None = None
        raw_content = "".join(raw_lines)
        body = ReadResultBody(
            line_count=body.line_count,
            offset=body.offset,
            limit=body.limit,
            next_offset=next_offset,
            truncated=True,
            partial=True,
            byte_count=len(raw_content.encode("utf-8")),
            content_hash=None,
            lines=kept_lines,
            raw_content=raw_content,
        )
        coverage: tuple[ReadObservation, ...] = ()
    else:
        truncated = body.truncated
        next_offset = body.next_offset
        content_hash = body.content_hash
        coverage = outcome.coverage

    recovery_reference = outcome.output.bounds.reference
    summary = f"Read {len(kept_lines)} line(s) from {relative_path}"
    summary += "; output is truncated." if truncated else "."
    if recovery_reference is not None:
        recovery_uri = recovery_reference.uri if isinstance(recovery_reference, ArtifactReference) else recovery_reference
        summary += f" Full text: read(path={json.dumps(recovery_uri)}, byte_offset=0)."
    return _ReadOutcome(
        output=format_resource_text(
            summary,
            raw_content="".join(numbered_lines),
            content_hash=content_hash,
            next_offset=next_offset,
            truncated=truncated,
            partial=truncated,
            bounds=OutputBounds(truncated=truncated, partial=truncated, reference=recovery_reference, source=relative_path),
        ),
        body=body,
        coverage=coverage,
    )
