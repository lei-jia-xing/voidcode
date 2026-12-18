"""Foreground suspension and child-process execution service Protocols."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Protocol, runtime_checkable

from .processes import EvictedJob, ProcessHandle, ProcessOutput, ProcessResult, ProcessStream, ServiceProcessTransport

if TYPE_CHECKING:
    from .._ask_models import AskRequestDraft
    from ..foreground import CompositionDraft, CompositionReceipt


@runtime_checkable
class SuspendServices(Protocol):
    """Suspension intents: foreground composition and ask waits."""

    def suspend_foreground_composition(self, draft: CompositionDraft, *, idempotency_key: str | None = None) -> CompositionReceipt:
        """Park a new composition or return the identity of an idempotent existing one.

        A first stage unwinds the tool callback with ``SuspendComposition``.
        A matching retry returns its existing receipt; a key reused for a
        different draft is rejected. Tool-callback leases only; commands,
        hooks, background actions, and composition-bound leases are refused.
        """
        ...

    def suspend_for_ask(self, draft: AskRequestDraft, *, idempotency_key: str | None = None) -> NoReturn:
        """Stage a validated ask draft on the lease and raise SuspendAsk.

        Tool-callback leases only. Media digests are shape-checked here;
        existence is resolved by the plugin via read_artifact BEFORE suspending
        (FileNotFoundError = visible stage error, no park).
        """
        ...


@runtime_checkable
class ProcessServices(Protocol):
    """Child process lifecycle: run, query, spawn, I/O, cancel and list."""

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
        """Run one child process synchronously in its own process group under this lease.

        ``raw_capture`` stores each stream byte-identically in its own artifact and returns
        references in ``ProcessResult.raw``; text fields stay empty. The default text mode
        retains bounded UTF-8 replacement decoding and CRLF normalization.
        """
        ...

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
        """Run one read-only query child process under this lease."""
        ...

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
        """Start a supervised service process tied to the lifetime of this runtime generation.

        ``live_stdio=True`` enables a live transport. With it, set ``persist_stdout=False``
        to skip appending stdout bytes to the private log. Stderr is always logged.
        Opening the transport rebinds the service to the current cancellation lease.
        """
        ...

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
        """Start a read-only service with the same stream options as spawn_service_process."""
        ...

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
        """Start a long-lived supervised process that outlives the current invocation."""
        ...

    def open_service_process_transport(self, process_id: str) -> ServiceProcessTransport:
        """Open live stdio for one service started with ``live_stdio=True``.

        The process must belong to this lease's owner/session. Opening marks it
        active for the current invocation, so cancellation stops the exact service
        while a read or write is blocked.
        """
        ...

    def write_process(self, process_id: str, data: bytes | str) -> int:
        """Write to a supervised process's stdin; returns the bytes accepted.

        Only for processes started with `stdin=True` in this runtime: a process that survived a
        core restart keeps running but its pipe did not, so that write is refused rather than lost.
        The core bounds the write and honors the lease's cancellation, so a partial count is the
        honest result of a deadline, cancellation, or a pipe the process stopped reading.
        """
        ...

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: ProcessStream = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        """Read one bounded page of a supervised process's log, with its liveness."""
        ...

    def cancel_process(self, process_id: str, reason: str = "owner cancellation") -> bool:
        """Stop a supervised process: SIGTERM its group, then SIGKILL; True when it is gone."""
        ...

    def list_processes(self) -> tuple[ProcessHandle, ...]:
        """Every process this runtime supervises for this session, running or already exited."""
        ...

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        """Tombstone summaries for exited session jobs evicted beyond LRU retention."""
        ...
