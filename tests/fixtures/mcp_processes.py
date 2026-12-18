"""Real Core process registry behind the small MCP manager test surface."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from voidcode.core.processes import ProcessRegistry
from voidcode.sdk.services import EvictedJob, ProcessHandle, ProcessOutput, ProcessResult, ProcessStream, ServiceProcessTransport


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
        persist_stdout: bool = True,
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
            persist_stdout=persist_stdout,
        )

    def spawn_query_service_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        process_id: str | None = None,
        live_stdio: bool = False,
        persist_stdout: bool = True,
    ) -> ProcessHandle:
        return self.spawn_service_process(argv, cwd=cwd, env=env, process_id=process_id, live_stdio=live_stdio, persist_stdout=persist_stdout)

    def spawn_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bool = False,
        stdout_path: Path | str | None = None,
        stderr_path: Path | str | None = None,
        process_id: str | None = None,
    ) -> ProcessHandle:
        identifier = process_id or f"mcp-test-{len(self.registry.list_background(owner=self.owner, session_id=self.session_id))}"
        self.root.mkdir(parents=True, exist_ok=True)
        return self.registry.spawn(
            argv,
            owner=self.owner,
            session_id=self.session_id,
            cwd=None if cwd is None else Path(cwd),
            env=env,
            stdin=stdin,
            stdout_path=Path(stdout_path) if stdout_path else self.root / f"{identifier}.stdout",
            stderr_path=Path(stderr_path) if stderr_path else self.root / f"{identifier}.stderr",
            process_id=identifier,
        )

    def run_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | str | None = None,
        timeout_seconds: float | None = None,
        max_output_bytes: int = 262144,
        on_output: Callable[[ProcessStream, bytes], None] | None = None,
        raw_capture: bool = False,
        raw_media_type: str = "application/octet-stream",
    ) -> ProcessResult:
        _ = (argv, cwd, env, stdin, timeout_seconds, max_output_bytes, on_output, raw_capture, raw_media_type)
        raise NotImplementedError("CoreMcpProcessServices supervises services; it does not run synchronous processes")

    def run_query_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | str | None = None,
        timeout_seconds: float | None = None,
        max_output_bytes: int = 262144,
        on_output: Callable[[ProcessStream, bytes], None] | None = None,
        raw_capture: bool = False,
        raw_media_type: str = "application/octet-stream",
    ) -> ProcessResult:
        return self.run_process(
            argv,
            cwd=cwd,
            env=env,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            on_output=on_output,
            raw_capture=raw_capture,
            raw_media_type=raw_media_type,
        )

    def open_service_process_transport(self, process_id: str) -> ServiceProcessTransport:
        return self.registry.open_transport(
            process_id,
            owner=self.owner,
            session_id=self.session_id,
            cancel_event=None,
        )

    def write_process(self, process_id: str, data: bytes | str) -> int:
        raw = data.encode() if isinstance(data, str) else data
        return self.registry.write(process_id, raw, owner=self.owner, session_id=self.session_id)

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: ProcessStream = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        data, total_bytes, eof, running = self.registry.read_output(
            process_id,
            stream=stream,
            offset=offset,
            limit=limit,
            owner=self.owner,
            session_id=self.session_id,
        )
        return ProcessOutput(
            process_id=process_id,
            stream=stream,
            offset=offset,
            total_bytes=total_bytes,
            data=data,
            eof=eof,
            running=running,
        )

    def cancel_process(self, process_id: str, reason: str = "test cleanup") -> bool:
        _ = reason
        return self.registry.cancel(process_id, owner=self.owner, session_id=self.session_id)

    def list_processes(self) -> tuple[ProcessHandle, ...]:
        return self.registry.list_background(owner=self.owner, session_id=self.session_id)

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return self.registry.evicted_background(owner=self.owner, session_id=self.session_id)

    def close(self) -> None:
        self.registry.stop_services()
