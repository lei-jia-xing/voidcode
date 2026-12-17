"""Chromium SOCKS5 endpoint with destination checks at TCP connect time."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

from voidcode.capabilities.network import RestrictedNetworkError, resolve_public_ips


async def _destination(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int]:
    version, count = await reader.readexactly(2)
    if version != 5 or 0 not in await reader.readexactly(count):
        raise ValueError("expected SOCKS5 negotiation")
    writer.write(b"\x05\x00")
    await writer.drain()
    version, command, _, kind = await reader.readexactly(4)
    if version != 5 or command != 1:
        raise ValueError("only TCP connections are allowed")
    if kind == 3:
        size = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(size)).decode("ascii")
    elif kind in (1, 4):
        host = str(ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16)))
    else:
        raise ValueError("unknown address family")
    return host, int.from_bytes(await reader.readexactly(2), "big")


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


@asynccontextmanager
async def browser_proxy(*, allow_loopback: bool, blocked: Callable[[str], None]) -> AsyncGenerator[str]:
    """Apply the same policy to redirects, subresources, fetches and WebSockets."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(10):
                host, port = await _destination(reader, writer)
                try:
                    addresses = await asyncio.to_thread(resolve_public_ips, host, port=port, allow_loopback=allow_loopback)
                except RestrictedNetworkError:
                    blocked(host)
                    raise
                for ip in addresses:
                    try:
                        upstream, peer = await asyncio.open_connection(ip, port, flags=socket.AI_NUMERICHOST)
                        break
                    except OSError:
                        continue
                else:
                    raise OSError("no permitted address could be reached")
            writer.write(b"\x05\x00\x00\x01" + bytes(6))
            await writer.drain()
            pipes = [asyncio.create_task(_copy(reader, peer)), asyncio.create_task(_copy(upstream, writer))]
            try:
                await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in pipes:
                    task.cancel()
                await asyncio.gather(*pipes, return_exceptions=True)
        except OSError, ValueError, asyncio.IncompleteReadError:
            if peer is None:
                writer.write(b"\x05\x02\x00\x01" + bytes(6))
        finally:
            writer.close()
            if peer is not None:
                peer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        yield f"socks5://127.0.0.1:{server.sockets[0].getsockname()[1]}"
