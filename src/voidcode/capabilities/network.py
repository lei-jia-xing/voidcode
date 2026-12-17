"""Destination checks and pinned HTTP connections for untrusted URLs."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from typing import TYPE_CHECKING

import httpcore
import httpx

if TYPE_CHECKING:
    from httpcore._backends.base import SOCKET_OPTION

_AZURE_PLATFORM = ipaddress.IPv4Address("168.63.129.16")


def safe_log_url(value: str) -> str:
    """Omit credentials, queries, fragments and inline document contents from logs."""
    try:
        url = httpx.URL(value)
        if url.scheme not in {"http", "https"}:
            return f"{url.scheme}:" if url.scheme else "<invalid-url>"
        return str(url.copy_with(query=None, fragment=None, username=None, password=None))[:2048]
    except httpx.InvalidURL, ValueError:
        return "<invalid-url>"


class RestrictedNetworkError(ValueError):
    """The destination is not a globally routable unicast address."""


class UnresolvableHostError(ValueError):
    """The destination host could not be resolved."""


def _is_restricted_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and (mapped := ip.ipv4_mapped) is not None:
        ip = mapped
    # Python considers multicast, some IPv6 translation prefixes and the Azure
    # platform address global. None is a public unicast destination for these tools.
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip == _AZURE_PLATFORM


def resolve_public_ips(host: str, *, port: int = 0, allow_loopback: bool = False) -> tuple[str, ...]:
    """Resolve once and return only permitted IP literals for the connection."""
    stripped_host = host.strip("[]").lower()
    if allow_loopback and stripped_host in {"localhost", "localhost."}:
        return ("127.0.0.1", "::1")
    if stripped_host in {"localhost", "localhost.localdomain"}:
        raise RestrictedNetworkError("url points to a restricted/private network address")
    try:
        ip = ipaddress.ip_address(stripped_host)
    except ValueError:
        pass
    else:
        if allow_loopback and ip.is_loopback:
            return (str(ip),)
        if _is_restricted_ip(ip):
            raise RestrictedNetworkError("url points to a restricted/private network address")
        return (str(ip),)
    try:
        addr_info = socket.getaddrinfo(stripped_host, port, type=socket.SOCK_STREAM) if port else socket.getaddrinfo(stripped_host, None)
    except OSError:
        raise UnresolvableHostError("url host could not be resolved") from None
    if not addr_info:
        raise UnresolvableHostError("url host could not be resolved")
    resolved_ips: list[str] = []
    for _, _, _, _, sockaddr in addr_info:
        ip_str = str(sockaddr[0])
        resolved_ip = ipaddress.ip_address(ip_str)
        if _is_restricted_ip(resolved_ip):
            raise RestrictedNetworkError("url resolves to a restricted/private network address")
        canonical = str(resolved_ip)
        if canonical not in resolved_ips:
            resolved_ips.append(canonical)
    return tuple(resolved_ips)


class _PinnedPublicNetworkBackend(httpcore.SyncBackend):
    """Resolve and validate destinations at connect time and dial only the pinned IP literal."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        ips = resolve_public_ips(host, port=port)
        last_error: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for ip in ips:
            try:
                return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error


class PinnedPublicTransport(httpx.HTTPTransport):
    """HTTP transport that closes the DNS-rebinding TOCTOU window during TCP dial."""

    def __init__(self) -> None:
        super().__init__(http1=True, http2=False, trust_env=False)
        if isinstance(self._pool, httpcore.ConnectionPool):
            self._pool.close()
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            http1=True,
            http2=False,
            network_backend=_PinnedPublicNetworkBackend(),
        )
