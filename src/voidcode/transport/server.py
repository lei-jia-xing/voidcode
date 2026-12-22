"""Serve core RPC and health endpoints on loopback."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path

from .._paths import state_directory
from .http import create_core_app

#: Handoff file a bare remote client reads its bearer token from when
#: ``--token`` is omitted. Written 0600 beside the state DB and removed on
#: shutdown; stdout only ever announces the endpoint and this file's path.
SERVER_HANDOFF_FILENAME = "server.json"


def generate_bearer_token() -> str:
    return secrets.token_urlsafe(32)


def _write_handoff(path: Path, *, endpoint: str, token: str, workspace: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"endpoint": endpoint, "token": token, "pid": os.getpid(), "workspace": str(workspace)},
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".server_handoff_", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _remove_handoff(path: Path, *, token: str) -> None:
    """Remove our handoff file, unless another serve has since replaced it."""
    current = read_server_handoff(path.parent)
    if current is not None and current.get("token") == token:
        path.unlink(missing_ok=True)


def read_server_handoff(state_dir: Path) -> Mapping[str, object] | None:
    """Read the serve handoff file in ``state_dir``, or ``None`` when absent/malformed."""
    path = state_dir / SERVER_HANDOFF_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("endpoint"), str) or not isinstance(raw.get("token"), str):
        return None
    return raw


def serve_core(
    *,
    workspace: Path,
    state_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    bearer_token: str | None = None,
    quiet: bool = False,
    json_output: bool = False,
) -> None:
    import uvicorn

    from ..bootstrap import open_core

    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("transport binds loopback only")
    token = bearer_token or generate_bearer_token()
    handoff_path = (state_dir or state_directory(workspace)) / SERVER_HANDOFF_FILENAME
    # Boot and validate config/Core before binding, writing server.json, or announcing readiness.
    with open_core(workspace, state_dir=state_dir) as core:
        app = create_core_app(
            workspace=workspace,
            state_dir=state_dir,
            core=core,
            owns_core=False,
            bearer_token=token,
        )
        config = uvicorn.Config(app, host=host, port=port, log_level="warning", timeout_graceful_shutdown=10, ws_max_size=4 * 1024 * 1024)
        server = uvicorn.Server(config)
        with config.bind_socket() as sock:
            actual_port = sock.getsockname()[1]
            host_repr = f"[{host}]" if ":" in host else host
            endpoint = f"http://{host_repr}:{actual_port}"
            _write_handoff(handoff_path, endpoint=endpoint, token=token, workspace=workspace)
            try:
                if not quiet:
                    if json_output:
                        print(
                            json.dumps(
                                {"status": "ready", "endpoint": endpoint, "handoff": str(handoff_path)},
                                ensure_ascii=False,
                                allow_nan=False,
                            ),
                            flush=True,
                        )
                    else:
                        print(f"core endpoint: {endpoint}", flush=True)
                        print(f"core handoff: {handoff_path}", flush=True)
                        print(f"core ready: {endpoint}", flush=True)
                server.run(sockets=[sock])
            finally:
                _remove_handoff(handoff_path, token=token)
