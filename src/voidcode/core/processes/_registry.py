"""One runtime generation's process registry: runs, services, and cleanup."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from voidcode.sdk.observed_effects import ObservedEffects
from voidcode.sdk.services import EvictedJob, ProcessAlreadyRunningError, ProcessFailure, ProcessHandle, ProcessResult, ProcessStream

from ._background import (
    _Background,
    _cancel_entry,
    _close_entry_input,
    _drain_bucket,
    _entry_settled,
    _read_entry_output,
    _refresh_tree,
    _write_entry,
)
from ._capture import _RawCaptureSpec
from ._exec import _GroupTable, run_oneshot
from ._host import ProcessHost
from ._launch import ProcessLaunch, Sandbox, prepare_launch
from ._procfs import process_start_identity, stop_process
from ._timing import _READER_GRACE_SECONDS
from ._transport import _LiveStdio, _ServiceProcessTransport


class ProcessRegistry:
    """One runtime generation's processes: one-shot runs, services, and the shared host delegate."""

    def __init__(self, host: ProcessHost | None = None, *, sandbox: Sandbox | None = None) -> None:
        self.sandbox = sandbox
        # One-shot `run()` children only: detached background jobs are owned by the core-lifetime
        # host (they survive a generation swap), and service children live in their own sessions so
        # a generation retire stops exactly its tree without touching the shared core group.
        self._groups = _GroupTable()
        self._services: dict[str, _Background] = {}
        self._lock = threading.Lock()
        self._host = host if host is not None else ProcessHost()

    def live_group_count(self) -> int:
        return self._groups.count()

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None,
        env: Mapping[str, str] | None,
        stdin: bytes | str | None,
        timeout_seconds: float | None,
        max_output_bytes: int,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[ProcessStream, bytes], None] | None = None,
        workspace: Path | None = None,
        read_only: bool = False,
        raw_capture: _RawCaptureSpec | None = None,
    ) -> ProcessResult:
        """Run one command to completion, a timeout, or a lease cancellation."""
        return run_oneshot(
            self._groups,
            prepare_launch(
                argv,
                workspace=workspace,
                caller="run_query_process" if read_only else "run_process",
                cwd=cwd,
                env=env,
                sandbox=self.sandbox,
                read_only=read_only,
            ),
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            cancel_event=cancel_event,
            on_output=on_output,
            raw_capture=raw_capture,
        )

    def reap_all(self) -> None:
        """Kill and reap every one-shot `run()` group; other supervisors own their children.

        Detached background jobs live in the core-lifetime ``ProcessHost`` (stopped only by an
        explicit owner shutdown), and service children are stopped by `stop_services` per owned
        tree. This registry still leaves no *one-shot* child behind.
        """
        processes = self._groups.take_all()
        drain_until = time.monotonic() + _READER_GRACE_SECONDS
        for process in processes:
            if process.poll() is None:
                stop_process(process, drain_until=drain_until)

    # ---- background processes -----------------------------------------------------------------
    # A background process outlives the invocation that started it, so it is supervised instead of
    # awaited: the core owns the live process and its group, the caller owns the identity it
    # persists (`ProcessHandle`) and the log paths it asked for.

    def spawn(
        self,
        argv: Sequence[str],
        *,
        owner: str,
        session_id: str,
        cwd: Path | None,
        env: Mapping[str, str] | None,
        stdin: bool,
        stdout_path: Path,
        stderr_path: Path,
        process_id: str | None = None,
        service: bool = False,
        query_service: bool = False,
        live_stdio: bool = False,
        persist_stdout: bool = True,
        workspace: Path | None = None,
        spawn_sequence: int | None = None,
    ) -> ProcessHandle:
        """Start one supervised process, streaming its output into the caller's paths.

        Detached background jobs are delegated to the shared core-lifetime ``ProcessHost`` so
        they survive a generation swap. ``service=True`` starts a generation-owned helper in its
        own session; a generation retire stops exactly that service tree.
        """
        if query_service and not service:
            raise ValueError("query_service requires service=True")
        if type(live_stdio) is not bool:
            raise ValueError("live_stdio must be a boolean")
        if live_stdio and not service:
            raise ValueError("live_stdio requires a generation-owned service process")
        if type(persist_stdout) is not bool:
            raise ValueError("persist_stdout must be a boolean")
        if not persist_stdout and not live_stdio:
            raise ValueError("persist_stdout=False requires live_stdio=True")
        identifier = process_id or f"{'svc' if service else 'proc'}-{uuid4().hex[:16]}"
        launch = prepare_launch(
            argv,
            workspace=workspace,
            caller="spawn_service_process" if service else "spawn_process",
            cwd=cwd,
            env=env if service else {"VOIDCODE_SESSION_EXEC": session_id, **(env or {})},
            sandbox=self.sandbox,
            read_only=query_service,
        )
        # Registration and the duplicate check share the host across generations.
        with self._host.spawn_lock:
            self._ensure_identifier_available(identifier, owner=owner, session_id=session_id, service=service)
            entry = self._start(
                launch,
                identifier=identifier,
                owner=owner,
                session_id=session_id,
                stdin=stdin or service,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                query_service=query_service,
                live_stdio=live_stdio,
                persist_stdout=persist_stdout,
                spawn_sequence=spawn_sequence,
            )
            if service:
                with self._lock:
                    self._services[identifier] = entry
                _refresh_tree(entry)
            else:
                self._host.register(entry)
        return entry.handle()

    def _ensure_identifier_available(self, identifier: str, *, owner: str, session_id: str, service: bool) -> None:
        """Refuse an id that another owner/session holds or that is already running."""
        background = self._host.existing(identifier)
        with self._lock:
            service_entry = self._services.get(identifier)
        for existing in (background, service_entry):
            if existing is None:
                continue
            if existing.owner != owner or existing.session_id != session_id:
                raise ValueError(f"background process id {identifier!r} belongs to another owner or session")
            if not _entry_settled(existing):
                raise ProcessAlreadyRunningError(identifier)
            if service != (existing is service_entry):
                raise ValueError(f"process id {identifier!r} belongs to a different process kind")

    def _start(
        self,
        launch: ProcessLaunch,
        *,
        identifier: str,
        owner: str,
        session_id: str,
        stdin: bool,
        stdout_path: Path,
        stderr_path: Path,
        query_service: bool,
        live_stdio: bool,
        persist_stdout: bool,
        spawn_sequence: int | None,
    ) -> _Background:
        for path in (stdout_path, stderr_path):
            path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as resources:
            try:
                out = resources.enter_context(self._host._open_log(stdout_path))
                with self._host._open_log(stderr_path) as err:
                    self._host._mark_spool(identifier, stdout_path, stderr_path)
                    process = subprocess.Popen(
                        launch.argv,
                        cwd=launch.cwd,
                        env=launch.env,
                        stdin=subprocess.PIPE if stdin or launch.stdin_prefix else subprocess.DEVNULL,
                        stdout=subprocess.PIPE if live_stdio else out,
                        stderr=err,
                        start_new_session=True,
                        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                    )
            except OSError as exc:
                raise ProcessFailure("start_failed", f"failed to start supervised process: {exc}") from exc
            entry = _Background(
                process_id=identifier,
                owner=owner,
                session_id=session_id,
                pid=process.pid,
                start_time=process_start_identity(process.pid),
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                process=process,
                query_service=query_service,
                collect=launch.collect,
                spawn_sequence=spawn_sequence,
            )
            try:
                if launch.stdin_prefix:
                    size = _write_entry(identifier, entry, launch.stdin_prefix, deadline=None, cancel_event=None)
                    if size != len(launch.stdin_prefix):
                        raise ProcessFailure("start_failed", f"process {identifier!r} did not accept its launch parameters")
                    if not stdin:
                        _close_entry_input(entry)
                if live_stdio:
                    entry.live = _LiveStdio(
                        process,
                        out if persist_stdout else None,
                        lambda data, cancel_event: _write_entry(identifier, entry, data, deadline=None, cancel_event=cancel_event),
                        lambda: _close_entry_input(entry),
                    )
                    if persist_stdout:
                        resources.pop_all()  # The stdout reader now owns the log.
            except BaseException:
                _cancel_entry(entry, drain_until=time.monotonic() + _READER_GRACE_SECONDS)
                raise
        return entry

    def process_effects(self, process_id: str, *, owner: str, session_id: str) -> ObservedEffects | None:
        """Return the launch-time supervisor report for this process, if available."""
        service = self.service_entry(process_id, owner=owner, session_id=session_id)
        if service is not None:
            return service.effects()
        return self._host.process_effects(process_id, owner=owner, session_id=session_id)

    def service_entry(self, process_id: str, *, owner: str, session_id: str) -> _Background | None:
        """One generation service entry, or None when not owned by this owner and session."""
        with self._lock:
            entry = self._services.get(process_id)
        if entry is None or entry.owner != owner or entry.session_id != session_id:
            return None
        return entry

    def open_transport(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        cancel_event: threading.Event | None,
    ) -> _ServiceProcessTransport:
        entry = self.service_entry(process_id, owner=owner, session_id=session_id)
        if entry is None or entry.live is None:
            raise ValueError(f"service process {process_id!r} has no live stdio transport for this owner/session")
        if entry.process.poll() is not None:
            raise ValueError(f"service process {process_id!r} has exited; read its spool instead")
        entry.live.bind_cancel_event(cancel_event)
        return _ServiceProcessTransport(handle=entry.handle(), _live=entry.live)

    def is_query_service(self, process_id: str, *, owner: str, session_id: str) -> bool:
        """Whether `process_id` names a read-only query service owned by `(owner, session_id)`."""
        entry = self.service_entry(process_id, owner=owner, session_id=session_id)
        return entry is not None and entry.query_service

    def list_background(self, *, owner: str, session_id: str) -> tuple[ProcessHandle, ...]:
        with self._lock:
            services = [entry for entry in self._services.values() if entry.owner == owner and entry.session_id == session_id]
        return (*self._host.list_background(owner=owner, session_id=session_id), *(entry.handle() for entry in services))

    def evicted_background(self, *, owner: str, session_id: str) -> tuple[EvictedJob, ...]:
        return self._host.evicted_background(owner=owner, session_id=session_id)

    def write(
        self,
        process_id: str,
        data: bytes,
        *,
        owner: str,
        session_id: str,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> int:
        """Write stdin without ever blocking this thread past the deadline or cancellation.

        A generation-owned service is written here; any other id is delegated to the shared
        background host. The returned count is the exact bytes accepted.
        """
        service = self.service_entry(process_id, owner=owner, session_id=session_id)
        if service is None:
            return self._host.write(
                process_id,
                data,
                owner=owner,
                session_id=session_id,
                deadline=deadline,
                cancel_event=cancel_event,
            )
        return _write_entry(process_id, service, data, deadline=deadline, cancel_event=cancel_event)

    def read_output(
        self,
        process_id: str,
        *,
        stream: str,
        offset: int,
        limit: int,
        owner: str,
        session_id: str,
    ) -> tuple[bytes, int, bool, bool]:
        service = self.service_entry(process_id, owner=owner, session_id=session_id)
        if service is None:
            return self._host.read_output(
                process_id,
                stream=stream,
                offset=offset,
                limit=limit,
                owner=owner,
                session_id=session_id,
            )
        return _read_entry_output(process_id, service, stream=stream, offset=offset, limit=limit)

    def cancel(self, process_id: str, *, owner: str, session_id: str) -> bool:
        """Stop one owner- and session-scoped process and its owned descendants."""
        service = self.service_entry(process_id, owner=owner, session_id=session_id)
        if service is None:
            return self._host.cancel(process_id, owner=owner, session_id=session_id)
        return _cancel_entry(service)

    def running_session_processes(
        self,
        session_id: str,
        *,
        after_sequence: int | None = None,
        include_services: bool = True,
    ) -> tuple[str, ...]:
        """Ids of active non-query processes bound to ``session_id`` (optionally past ``after_sequence``)."""
        background = self._host.running_session_processes(session_id, after_sequence=after_sequence)
        if not include_services:
            return background
        with self._lock:
            svc_ids = tuple(
                entry.process_id
                for entry in self._services.values()
                if entry.session_id == session_id
                and not entry.query_service
                and entry.running()
                and (after_sequence is None or entry.spawn_sequence is None or entry.spawn_sequence > after_sequence)
            )
        return (*background, *svc_ids)

    def cancel_session_processes(self, session_id: str, *, after_sequence: int | None = None) -> tuple[str, ...]:
        """Stop active non-query processes bound to ``session_id`` started after ``after_sequence``."""
        cancelled = list(self._host.cancel_session_processes(session_id, after_sequence=after_sequence))
        with self._lock:
            svc_targets = [
                entry
                for entry in self._services.values()
                if entry.session_id == session_id
                and not entry.query_service
                and entry.running()
                and (after_sequence is None or entry.spawn_sequence is None or entry.spawn_sequence > after_sequence)
            ]
        for entry in svc_targets:
            if _cancel_entry(entry):
                cancelled.append(entry.process_id)
        return tuple(cancelled)

    def stop_services(self) -> None:
        """Stop every service process this generation started, plus its recorded descendants.

        Called by the runtime's own cleanup on retire/reload/owner-shutdown. Each service owns
        its session, so the stop sweeps exactly its group plus the recorded tree — never the
        shared core group. Detached background jobs belong to the core-lifetime host and are
        never touched here.
        """
        entries = _drain_bucket(self._lock, self._services)
        drain_until = time.monotonic() + _READER_GRACE_SECONDS
        for entry in entries:
            _cancel_entry(entry, drain_until=drain_until)
