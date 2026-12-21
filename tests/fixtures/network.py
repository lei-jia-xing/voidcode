"""Shared loopback networking helpers for tests."""

from __future__ import annotations

import socket


def free_port() -> int:
    """Bind an ephemeral IPv4 loopback socket and return its port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])
