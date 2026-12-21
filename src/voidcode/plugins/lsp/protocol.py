"""LSP JSON-RPC requests, notifications and frame limits over supervised stdio."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ProcessServices

from .lsp_types import LspRequestError
from .server_registry import RunningLspServer

LSP_REQUEST_TIMEOUT_SECONDS: Final[float] = 30.0
MAX_LSP_HEADER_BYTES: Final[int] = 8192
MAX_LSP_MESSAGE_BYTES: Final[int] = 1024 * 1024

_CONTENT_LENGTH_HEADER = "Content-Length"
_CONTENT_LENGTH_PREFIX = _CONTENT_LENGTH_HEADER.lower() + ":"

# The host offers no blocking read on a service process's log, only paged
# polling reads. The framed reader parks on this never-set event between empty
# pages: a bounded blocking wait with backoff, starting below the old fixed
# sleep so quick servers answer sooner and idle waits cost fewer wakeups.
_LSP_POLL_PARK = threading.Event()
_LSP_POLL_MIN_SECONDS = 0.001
_LSP_POLL_MAX_SECONDS = 0.05


class LspRuntimeError(LspRequestError):
    """Base class for runtime-managed LSP failures."""


class LspProtocolError(LspRuntimeError):
    """Raised when an LSP server violates JSON-RPC/LSP framing or payload rules."""


class LspMessageBoundsError(LspRuntimeError):
    """Raised when an LSP message exceeds configured runtime bounds."""


def encode_lsp_message(message: dict[str, object]) -> bytes:
    """Encode one LSP stdio frame; every write path goes through here."""
    body = json.dumps(message).encode("utf-8")
    return f"{_CONTENT_LENGTH_HEADER}: {len(body)}\r\n\r\n".encode("ascii") + body


def _park_before_retry(idle_polls: int) -> None:
    _LSP_POLL_PARK.wait(min(_LSP_POLL_MAX_SECONDS, _LSP_POLL_MIN_SECONDS * (2 ** min(idle_polls, 6))))


def _parse_header_content_length(header_bytes: bytes) -> int:
    if len(header_bytes) > MAX_LSP_HEADER_BYTES:
        raise LspMessageBoundsError(f"LSP header exceeded {MAX_LSP_HEADER_BYTES} bytes")
    try:
        header_text = header_bytes.decode("ascii")
    except UnicodeDecodeError as exc:
        raise LspProtocolError("invalid ASCII header from LSP server") from exc
    content_length = None
    for line in header_text.split("\r\n"):
        if line.lower().startswith(_CONTENT_LENGTH_PREFIX):
            raw_length = line.split(":", 1)[1].strip()
            try:
                content_length = int(raw_length)
            except ValueError as exc:
                raise LspProtocolError(f"invalid Content-Length from LSP server: {raw_length}") from exc
            break
    if content_length is None:
        raise LspProtocolError("missing Content-Length in LSP response header")
    if content_length < 0:
        raise LspProtocolError("invalid negative Content-Length from LSP server")
    if content_length > MAX_LSP_MESSAGE_BYTES:
        raise LspMessageBoundsError(f"LSP Content-Length {content_length} exceeds {MAX_LSP_MESSAGE_BYTES} bytes")
    return content_length


def _decode_frame_body(body: bytes) -> dict[str, object]:
    try:
        decoded_body = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LspProtocolError("invalid UTF-8 payload from LSP server") from exc
    try:
        payload = json.loads(decoded_body)
    except json.JSONDecodeError as exc:
        raise LspProtocolError("invalid JSON payload from LSP server") from exc
    if not isinstance(payload, dict):
        raise LspProtocolError("expected JSON-RPC object payload from LSP server")
    return payload


def read_lsp_frame(
    services: ProcessServices,
    running_server: RunningLspServer,
    *,
    server_name: str,
    abort_signal: ProviderAbortSignal | None,
    timeout: float = LSP_REQUEST_TIMEOUT_SECONDS,
) -> dict[str, object] | None:
    """Read one LSP stdio frame; the single framed-reader for every request."""
    process_id = running_server.process_id
    deadline = time.monotonic() + timeout
    buffer = bytearray()
    idle_polls = 0

    def _page(needed: int) -> bool:
        nonlocal idle_polls
        if abort_signal is not None and abort_signal.cancelled:
            raise TimeoutError(f"LSP request to {server_name} was cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"LSP server did not respond within {timeout}s")
        page = services.read_process_output(
            process_id,
            stream="stdout",
            offset=running_server.stdout_cursor + len(buffer),
            limit=max(1, min(65536, needed)),
        )
        if page.data:
            buffer.extend(page.data)
            idle_polls = 0
            return True
        if not page.running:
            return False
        _park_before_retry(idle_polls)
        idle_polls += 1
        return True

    while bytes(buffer).find(b"\r\n\r\n") < 0:
        if len(buffer) > MAX_LSP_HEADER_BYTES:
            raise LspMessageBoundsError(f"LSP header exceeded {MAX_LSP_HEADER_BYTES} bytes")
        if not _page(MAX_LSP_HEADER_BYTES + 4 - len(buffer)):
            return None

    header_end = bytes(buffer).find(b"\r\n\r\n")
    content_length = _parse_header_content_length(bytes(buffer[:header_end]))

    body_start = header_end + 4
    while len(buffer) - body_start < content_length:
        if len(buffer) - body_start > MAX_LSP_MESSAGE_BYTES:
            raise LspMessageBoundsError(f"LSP Content-Length {content_length} exceeds {MAX_LSP_MESSAGE_BYTES} bytes")
        if not _page(content_length - (len(buffer) - body_start)):
            return None

    running_server.stdout_cursor += body_start + content_length
    return _decode_frame_body(bytes(buffer[body_start : body_start + content_length]))


def try_read_lsp_frame(
    services: ProcessServices,
    running_server: RunningLspServer,
) -> dict[str, object] | None:
    """Non-blocking read of one already-buffered LSP frame; never blocks or advances cursor on partial frames."""
    buffer = bytearray()
    header_probe = services.read_process_output(
        running_server.process_id,
        stream="stdout",
        offset=running_server.stdout_cursor,
        limit=MAX_LSP_HEADER_BYTES + 4,
    )
    if not header_probe.data:
        return None
    buffer.extend(header_probe.data)
    header_end = bytes(buffer).find(b"\r\n\r\n")
    if header_end < 0:
        if len(buffer) > MAX_LSP_HEADER_BYTES:
            raise LspMessageBoundsError(f"LSP header exceeded {MAX_LSP_HEADER_BYTES} bytes")
        return None
    content_length = _parse_header_content_length(bytes(buffer[:header_end]))

    body_start = header_end + 4
    while len(buffer) - body_start < content_length:
        remaining = content_length - (len(buffer) - body_start)
        next_page = services.read_process_output(
            running_server.process_id,
            stream="stdout",
            offset=running_server.stdout_cursor + len(buffer),
            limit=max(1, min(65536, remaining)),
        )
        if not next_page.data:
            return None
        buffer.extend(next_page.data)

    running_server.stdout_cursor += body_start + content_length
    return _decode_frame_body(bytes(buffer[body_start : body_start + content_length]))


def path_from_file_uri(uri: str) -> Path | None:
    parsed = urlsplit(uri)
    if parsed.scheme != "file":
        return None
    raw_path = parsed.path
    if parsed.netloc and parsed.netloc != "localhost":
        raw_path = f"//{parsed.netloc}{parsed.path}"
        # Python 3.14 rejects remote file authorities on POSIX. Preserve the
        # UNC-style path expected by LSP clients while still decoding escapes.
        if os.name != "nt":
            return Path(unquote(raw_path))
    return Path(url2pathname(raw_path))


def canonical_file_uri(uri: str) -> str:
    """Normalize a ``file://`` URI via resolved path so comparisons match across encodings."""
    parsed_path = path_from_file_uri(uri)
    if parsed_path is None:
        return uri
    return parsed_path.resolve().as_uri()


def _record_notification(running_server: RunningLspServer, message: dict[str, object]) -> None:
    if message.get("method") != "textDocument/publishDiagnostics":
        return
    params = message.get("params")
    if not isinstance(params, Mapping):
        return
    raw_uri = params.get("uri")
    raw_diagnostics = params.get("diagnostics")
    if not isinstance(raw_uri, str) or not isinstance(raw_diagnostics, list):
        return
    canonical_uri = canonical_file_uri(raw_uri)
    items = tuple(dict(item) for item in raw_diagnostics if isinstance(item, Mapping))
    raw_version = params.get("version")
    version = raw_version if type(raw_version) is int else None
    running_server.seen_publish_diagnostics = True
    running_server.diagnostics[canonical_uri] = items
    running_server.diagnostics_versions[canonical_uri] = version


def drain_notifications(services: ProcessServices, running_server: RunningLspServer) -> None:
    for _ in range(64):
        try:
            frame = try_read_lsp_frame(services, running_server)
        except ValueError:
            break
        if frame is None:
            break
        if "method" in frame and "id" not in frame:
            _record_notification(running_server, frame)


def send_request(
    services: ProcessServices,
    running_server: RunningLspServer,
    *,
    method: str,
    params: dict[str, object],
    server_name: str,
    abort_signal: ProviderAbortSignal | None,
) -> dict[str, object]:
    request_id = running_server.next_request_id
    running_server.next_request_id += 1
    write_message(
        services,
        running_server,
        message={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
    )
    deadline = time.monotonic() + LSP_REQUEST_TIMEOUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"LSP server {server_name} did not respond within {LSP_REQUEST_TIMEOUT_SECONDS}s")
        response = read_lsp_frame(services, running_server, server_name=server_name, abort_signal=abort_signal, timeout=remaining)
        if response is None:
            raise LspProtocolError(f"No response from LSP server {server_name} for {method}")
        if "method" in response:
            if not isinstance(response["method"], str):
                raise LspProtocolError("LSP method must be a string")
            if "id" in response:
                if type(response["id"]) not in (str, int):
                    raise LspProtocolError("LSP request id must be an integer or string")
                # No server-request capabilities are advertised. Reject unsupported
                # requests explicitly; notifications must never receive a response.
                write_message(
                    services,
                    running_server,
                    message={"jsonrpc": "2.0", "id": response["id"], "error": {"code": -32601, "message": "Method not found"}},
                )
            else:
                _record_notification(running_server, response)
            continue
        if type(response.get("id")) is int and response["id"] == request_id:
            if ("result" in response) == ("error" in response):
                raise LspProtocolError("LSP response requires exactly one of result or error")
            drain_notifications(services, running_server)
            error_obj = response.get("error")
            if (
                method == "textDocument/diagnostic"
                and isinstance(error_obj, Mapping)
                and error_obj.get("code") == -32601
                and running_server.seen_publish_diagnostics
            ):
                text_doc = params.get("textDocument")
                doc_uri = text_doc.get("uri") if isinstance(text_doc, Mapping) else None
                if isinstance(doc_uri, str):
                    canonical = canonical_file_uri(doc_uri)
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"kind": "full", "items": list(running_server.diagnostics.get(canonical, ()))},
                    }
            return response


def send_notification(
    services: ProcessServices,
    running_server: RunningLspServer,
    *,
    method: str,
    params: dict[str, object],
) -> None:
    write_message(
        services,
        running_server,
        message={"jsonrpc": "2.0", "method": method, "params": params},
    )


def write_message(services: ProcessServices, running_server: RunningLspServer, *, message: dict[str, object]) -> None:
    payload = encode_lsp_message(message)
    try:
        written = services.write_process(running_server.process_id, payload)
    except ValueError as exc:
        raise LspProtocolError(f"LSP server {running_server.process_id} is not reading its stdin: {exc}") from exc
    if written < len(payload):
        raise LspProtocolError(
            f"LSP server {running_server.process_id} accepted only {written} of {len(payload)} stdin bytes; the JSON-RPC frame is truncated"
        )
