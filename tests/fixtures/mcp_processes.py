"""Real Core process registry behind the small MCP manager test surface."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from voidcode.core.processes import ProcessRegistry
from voidcode.sdk.services import ProcessHandle, ServiceProcessTransport


class CoreMcpProcessServices:
    def __init__(self, root: Path, *, session_id: str = "mcp-session") -> None:
        self.registry = ProcessRegistry()
        self.root = root
        self.session_id = session_id
        self.owner = "mcp-test"

    def spawn_service_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        process_id: str | None = None,
        live_stdio: bool = False,
    ) -> ProcessHandle:
        identifier = process_id or f"mcp-test-{len(self.registry.list_background(owner=self.owner, session_id=self.session_id))}"
        self.root.mkdir(parents=True, exist_ok=True)
        return self.registry.spawn(
            argv,
            owner=self.owner,
            session_id=self.session_id,
            cwd=None if cwd is None else Path(cwd),
            env=env,
            stdin=True,
            stdout_path=self.root / f"{identifier}.stdout",
            stderr_path=self.root / f"{identifier}.stderr",
            process_id=identifier,
            service=True,
            live_stdio=live_stdio,
        )

    def open_service_process_transport(self, process_id: str) -> ServiceProcessTransport:
        return self.registry.open_transport(
            process_id,
            owner=self.owner,
            session_id=self.session_id,
            cancel_event=None,
        )

    def cancel_process(self, process_id: str, reason: str = "test cleanup") -> bool:
        _ = reason
        return self.registry.cancel(process_id, owner=self.owner, session_id=self.session_id)

    def close(self) -> None:
        self.registry.stop_services()
