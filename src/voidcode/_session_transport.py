"""Private synchronous transport wiring shared by the TUI and async SDK."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from .sdk._client_protocol import SessionTransport


@contextmanager
def open_session_transport(
    *,
    workspace: Path | None = None,
    state_dir: Path | None = None,
    server_url: str | None = None,
    token: str | None = None,
) -> Generator[SessionTransport]:
    """Open one typed session client: local owned core or remote WebSocket RPC.

    Exactly one of ``workspace`` (local arm, owns its ``Core``) or
    ``server_url`` (remote arm) is required. Closing the context closes the
    client, and the local arm's core with it.
    """
    if (workspace is None) == (server_url is None):
        raise ValueError("open_session_transport needs exactly one of workspace or server_url")
    if workspace is not None:
        from .bootstrap import open_core
        from .tui.local_client import CoreLocalClient

        core = open_core(workspace, state_dir=state_dir)
        try:
            yield CoreLocalClient(core, workspace=core.workspace)
        finally:
            core.close()
    else:
        from .tui.client import CoreRpcClient

        assert server_url is not None
        client = CoreRpcClient(server_url, token=token)
        try:
            yield client
        finally:
            client.close()
