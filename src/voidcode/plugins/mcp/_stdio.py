"""Adapter from Core live stdio to the MCP SDK's newline-delimited streams."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Any

import anyio
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import TypeAdapter

from voidcode.sdk.services import ServiceProcessTransport

_READ_CHUNK_BYTES = 65536
_MESSAGE_ADAPTER = TypeAdapter(JSONRPCMessage)


@asynccontextmanager
async def core_stdio_transport(
    transport: ServiceProcessTransport,
) -> AsyncGenerator[tuple[Any, Any]]:
    """Expose MCP 2.x's public SessionMessage streams over a Core transport."""
    read_stream_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream[SessionMessage](0)

    async def stdout_reader() -> None:
        buffer = b""
        try:
            async with read_stream_writer:
                while True:
                    chunk = await anyio.to_thread.run_sync(transport.read, _READ_CHUNK_BYTES)
                    if not chunk:
                        return
                    lines = (buffer + chunk).split(b"\n")
                    buffer = lines.pop()
                    for line in lines:
                        if not line:
                            continue
                        message = _MESSAGE_ADAPTER.validate_json(line.decode("utf-8"))
                        await read_stream_writer.send(SessionMessage(message=message))
        except OSError, ValueError, UnicodeDecodeError, anyio.ClosedResourceError, anyio.BrokenResourceError:
            return

    async def stdin_writer() -> None:
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    payload = session_message.message.model_dump_json(by_alias=True, exclude_unset=True).encode("utf-8") + b"\n"
                    written = await anyio.to_thread.run_sync(transport.write, payload)
                    if written != len(payload):
                        raise OSError("Core service transport accepted only part of an MCP message")
            await anyio.to_thread.run_sync(transport.close_input)
        except OSError, ValueError, anyio.ClosedResourceError, anyio.BrokenResourceError:
            with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                await read_stream_writer.aclose()

    async with anyio.create_task_group() as group:
        group.start_soon(stdout_reader)
        group.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            with anyio.CancelScope(shield=True):
                write_stream.close()
                await anyio.to_thread.run_sync(transport.close)
            group.cancel_scope.cancel()
