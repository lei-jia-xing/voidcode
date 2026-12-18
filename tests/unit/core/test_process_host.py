"""Core-lifetime ProcessHost: shared across generations, bounded, closed only by the owner."""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.fixtures.processes import process_alive, wait_for_exit
from voidcode.core.plugins import PluginRuntime
from voidcode.core.processes import ProcessHost, ProcessLaunch, ProcessRegistry
from voidcode.sdk.services import ProcessFailure, ProcessHandle


def _python(*lines: str) -> list[str]:
    return [sys.executable, "-c", "\n".join(lines)]


def _wait_entry_exit(host: ProcessHost, process_id: str, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        entry = host.existing(process_id)
        assert entry is not None, process_id
        if entry.process.poll() is not None:
            return
        time.sleep(0.02)
    raise AssertionError(f"background process {process_id} never exited")


def _runtime(tmp_path: Path, host: ProcessHost, revision: str) -> PluginRuntime:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return PluginRuntime((), workspace=workspace, revision_id=revision, process_host=host)


def test_generation_close_keeps_background_jobs_on_the_shared_host(tmp_path: Path) -> None:
    host = ProcessHost(spool_dir=tmp_path / "process-spool")
    first = _runtime(tmp_path, host, "gen-1")
    second = _runtime(tmp_path, host, "gen-2")
    handle = first.processes.spawn(
        _python("import time", "time.sleep(120)"),
        owner="exec",
        session_id="session-host",
        cwd=tmp_path,
        env=None,
        stdin=False,
        stdout_path=tmp_path / "shared.out",
        stderr_path=tmp_path / "shared.err",
    )
    try:
        assert first.process_host is host
        assert second.process_host is host
        assert first.processes.list_background(owner="exec", session_id="session-host")[0].process_id == handle.process_id

        first.close()
        assert process_alive(handle.pid), "generation close must not stop a background job"
        assert second.processes.list_background(owner="exec", session_id="session-host")[0].process_id == handle.process_id

        second.close()
        assert process_alive(handle.pid), "a second generation close must not stop the job either"
        assert host.cancel(handle.process_id, owner="exec", session_id="session-host") is True
    finally:
        host.stop_background()
    wait_for_exit(handle.pid)


def test_exited_background_entries_are_bounded_per_owner_session(tmp_path: Path) -> None:
    host = ProcessHost(spool_dir=tmp_path / "process-spool", max_exited_per_session=2)
    runtime = _runtime(tmp_path, host, "gen-retention")
    live = None
    try:
        for index in range(4):
            handle = runtime.processes.spawn(
                _python("pass"),
                owner="exec",
                session_id="session-retention",
                cwd=tmp_path,
                env=None,
                stdin=False,
                stdout_path=tmp_path / f"exited-{index}.out",
                stderr_path=tmp_path / f"exited-{index}.err",
                process_id=f"exited-{index}",
            )
            _wait_entry_exit(host, handle.process_id)

        listed = runtime.processes.list_background(owner="exec", session_id="session-retention")
        assert [handle.process_id for handle in listed] == ["exited-2", "exited-3"]

        live = runtime.processes.spawn(
            _python("import time", "time.sleep(120)"),
            owner="exec",
            session_id="session-retention",
            cwd=tmp_path,
            env=None,
            stdin=False,
            stdout_path=tmp_path / "live.out",
            stderr_path=tmp_path / "live.err",
            process_id="live",
        )
        listed = runtime.processes.list_background(owner="exec", session_id="session-retention")
        assert [handle.process_id for handle in listed] == ["exited-2", "exited-3", "live"]
        assert process_alive(live.pid)
    finally:
        runtime.close()
        host.stop_background()
    if live is not None:
        wait_for_exit(live.pid)


@dataclass
class _TestSandbox:
    prefix: bytes = b""
    malformed: bool = False
    collected: int = 0

    def prepare(self, argv: tuple[str, ...], *, workspace: Path, cwd: Path, env: Mapping[str, str], read_only: bool) -> ProcessLaunch:
        def collect() -> None:
            self.collected += 1
            if self.malformed:
                raise ProcessFailure("sandbox_failed", "invalid report")
            return None

        return ProcessLaunch(argv, cwd, None, self.prefix, collect)


def _spawn(registry: ProcessRegistry, tmp_path: Path, process_id: str, *lines: str, service: bool = False) -> ProcessHandle:
    return registry.spawn(
        _python(*lines),
        owner="exec",
        session_id="session",
        cwd=tmp_path,
        env=None,
        stdin=False,
        stdout_path=tmp_path / f"{process_id}.out",
        stderr_path=tmp_path / f"{process_id}.err",
        process_id=process_id,
        service=service,
    )


@pytest.mark.parametrize("malformed", [False, True])
def test_invalid_job_report_stays_visible_without_blocking_other_jobs(tmp_path: Path, malformed: bool) -> None:
    host = ProcessHost()
    sandbox = _TestSandbox(malformed=malformed)
    registry = ProcessRegistry(host, sandbox=sandbox)
    try:
        _spawn(registry, tmp_path, "exited", "pass")
        _wait_entry_exit(host, "exited")
        live = _spawn(registry, tmp_path, "live", "import time; time.sleep(30)")
        assert len(registry.list_background(owner="exec", session_id="session")) == 2
        for _ in range(2):
            with pytest.raises(ProcessFailure, match="invalid report" if malformed else "without a report") as error:
                registry.process_effects("exited", owner="exec", session_id="session")
            assert error.value.kind == "sandbox_failed"
        assert sandbox.collected == 1
    finally:
        host.stop_background()
    wait_for_exit(live.pid)
    assert sandbox.collected == 2


def test_launch_input_backpressure_is_bounded_and_reaps_the_failed_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("voidcode.core.processes._background._WRITE_DEADLINE_SECONDS", 1)
    pidfile = tmp_path / "child.pid"
    sandbox = _TestSandbox(prefix=b"x" * (4 * 1024 * 1024))
    host = ProcessHost()
    registry = ProcessRegistry(host, sandbox=sandbox)
    try:
        with pytest.raises(ProcessFailure, match="did not accept its launch parameters") as failure:
            _spawn(
                registry, tmp_path, "blocked", "import os, pathlib, time", "pathlib.Path('child.pid').write_text(str(os.getpid()))", "time.sleep(30)"
            )
        assert failure.value.kind == "start_failed"
        assert sandbox.collected == 1
        assert host.existing("blocked") is None
        wait_for_exit(int(pidfile.read_text()))
    finally:
        host.stop_background()


def test_job_and_service_cannot_shadow_one_another_after_exit(tmp_path: Path) -> None:
    host = ProcessHost()
    registry = ProcessRegistry(host)
    try:
        _spawn(registry, tmp_path, "same", "pass")
        _wait_entry_exit(host, "same")
        with pytest.raises(ValueError, match="different process kind"):
            _spawn(registry, tmp_path, "same", "pass", service=True)
    finally:
        registry.stop_services()
        host.stop_background()
