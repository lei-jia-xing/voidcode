"""Serve core RPC and health endpoints on loopback."""

from __future__ import annotations

import secrets
from pathlib import Path

from .http import create_core_app


def generate_bearer_token() -> str:
    return secrets.token_urlsafe(32)


def serve_core(
    *,
    workspace: Path,
    state_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    bearer_token: str | None = None,
    quiet: bool = False,
) -> None:
    import uvicorn

    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("transport binds loopback only")
    token = bearer_token or generate_bearer_token()
    app = create_core_app(
        workspace=workspace,
        state_dir=state_dir,
        bearer_token=token,
    )
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", timeout_graceful_shutdown=10, ws_max_size=4 * 1024 * 1024)
    server = uvicorn.Server(config)
    with config.bind_socket() as sock:
        actual_port = sock.getsockname()[1]
        host_repr = f"[{host}]" if ":" in host else host
        endpoint = f"http://{host_repr}:{actual_port}"
        if not quiet:
            print(f"core endpoint: {endpoint}", flush=True)
            print(f"core bearer token: {token}", flush=True)
            print(f"core ready: {endpoint}", flush=True)

        server.run(sockets=[sock])
