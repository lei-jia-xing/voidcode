"""Unit tests for Batch 10 exec enhancements and unified wait surfaces."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.exec.background_models import (
    BackgroundProcessExternalBody,
    BackgroundProcessListBody,
    BackgroundProcessWaitBody,
)
from voidcode.capabilities.exec.background_process import create_background_process_tool
from voidcode.capabilities.exec.background_scan import detect_restart_orphan
from voidcode.capabilities.exec.background_state import _identity_record, _write_records
from voidcode.capabilities.exec.background_tool import exec_context_contributor
from voidcode.capabilities.exec.process_reader import read_process_resource
from voidcode.core.plugins import PluginRuntime
from voidcode.core.processes import ProcessHost
from voidcode.core.processes._procfs import process_start_identity
from voidcode.plugins.subagents.args import WaitArgsModel
from voidcode.plugins.subagents.bodies import WaitBody
from voidcode.plugins.subagents.wait_tool import wait_tool
from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import (
    ResourcePage,
    ResourceProcessStatus,
    ResourceReadCaller,
    ResourceReadRequest,
    ResourceUnavailable,
)
from voidcode.sdk.services import (
    ChildOutcome,
    DescendantNode,
    EvictedJob,
    ProcessHandle,
    ProcessOutput,
    ProcessStream,
)
from voidcode.sdk.testing import MemoryResourceReaderServices
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolSuccess


def _python(*lines: str) -> list[str]:
    return [sys.executable, "-c", "\n".join(lines)]


def _wait_entry_exit(host: ProcessHost, process_id: str, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        entry = host.existing(process_id)
        if entry is not None and entry.process.poll() is not None:
            return
        time.sleep(0.02)
    raise AssertionError(f"process {process_id} never exited")


class _ScriptedExecServices(FakeServices):
    """Minimal scripted ProcessServices + StateServices + ResourceReaderServices."""

    def __init__(
        self,
        *,
        handles: list[ProcessHandle] | None = None,
        evicted: list[EvictedJob] | None = None,
        logs: dict[tuple[str, str], bytes] | None = None,
    ) -> None:
        super().__init__()
        self.handles = list(handles or [])
        self.evicted = list(evicted or [])
        self.logs: dict[tuple[str, str], bytes] = dict(logs or {})
        self._stored_state: dict[str, object] = {}
        self.version = 0

    def get_state(self, scope: str = "session", owner: str | None = None) -> tuple[Mapping[str, object] | None, int]:
        _ = (scope, owner)
        return (self._stored_state or None), self.version

    def replace_state(
        self,
        state: Mapping[str, object] | None,
        expected_version: int,
        scope: Literal["session", "workspace"] = "session",
        owner: str | None = None,
    ) -> int:
        _ = (scope, owner)
        if expected_version != self.version:
            raise ValueError("version mismatch")
        self._stored_state = dict(state or {})
        self.version += 1
        return self.version

    def list_processes(self) -> tuple[ProcessHandle, ...]:
        return tuple(self.handles)

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return tuple(self.evicted)

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: ProcessStream = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        raw = self.logs.get((process_id, stream), b"")
        chunk = raw[offset : offset + limit]
        handle = next((item for item in self.handles if item.process_id == process_id), None)
        return ProcessOutput(
            process_id=process_id,
            stream=stream,
            offset=offset,
            total_bytes=len(raw),
            data=chunk,
            eof=offset + len(chunk) >= len(raw),
            running=False if handle is None else handle.running,
        )

    def cancel_process(self, process_id: str, reason: str = "owner cancellation") -> bool:
        _ = (process_id, reason)
        return False


class _ReaderServices(MemoryResourceReaderServices):
    """The narrow ``ResourceReaderServices`` surface a ``proc://`` reader may use, over the scripted fake."""

    def __init__(self, inner: _ScriptedExecServices) -> None:
        super().__init__(owner="exec")
        self._inner = inner

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        return self._inner.get_state(scope)

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        return tuple(
            ResourceProcessStatus(process_id=handle.process_id, running=handle.running, exit_code=handle.exit_code)
            for handle in self._inner.list_processes()
        )

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return self._inner.list_evicted_processes()

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        return self._inner.read_process_output(process_id, stream=stream, offset=offset, limit=limit)


def _exec_ctx(workspace: Path, *, session_id: str = "s1") -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id=session_id,
        run_id="run-test",
        invocation_id="inv-test",
        revision_id="rev-test",
        actor="client",
    )


def test_process_host_lru_eviction_tombstones_and_surfaces(tmp_path: Path) -> None:
    host = ProcessHost(spool_dir=tmp_path / "spool", max_exited_per_session=1)
    runtime = PluginRuntime((), workspace=tmp_path, revision_id="rev-evict", process_host=host)
    try:
        first = runtime.processes.spawn(
            _python("print('line-a'); print('tail-marker-one')"),
            owner="exec",
            session_id="s-evict",
            cwd=tmp_path,
            env=None,
            stdin=False,
            stdout_path=tmp_path / "p1.out",
            stderr_path=tmp_path / "p1.err",
            process_id="proc-evict-1",
        )
        _wait_entry_exit(host, first.process_id)

        second = runtime.processes.spawn(
            _python("print('second-live-then-exit')"),
            owner="exec",
            session_id="s-evict",
            cwd=tmp_path,
            env=None,
            stdin=False,
            stdout_path=tmp_path / "p2.out",
            stderr_path=tmp_path / "p2.err",
            process_id="proc-evict-2",
        )
        _wait_entry_exit(host, second.process_id)

        evicted = host.evicted_background(owner="exec", session_id="s-evict")
        assert len(evicted) == 1
        tomb = evicted[0]
        assert tomb.process_id == "proc-evict-1"
        assert tomb.exit_code == 0
        assert "tail-marker-one" in tomb.tail_preview
        assert len(tomb.tail_preview.encode("utf-8")) <= 512

        services = _ScriptedExecServices(handles=[second], evicted=list(evicted))
        record1 = _identity_record(
            handle=first,
            command="echo one",
            description="first job",
            origin_session_id="s-evict",
        )
        record2 = _identity_record(
            handle=second,
            command="echo two",
            description="second job",
            origin_session_id="s-evict",
        )
        _write_records(services, {"proc-evict-1": record1, "proc-evict-2": record2}, 0)

        tool = create_background_process_tool()
        ps_result = tool.invoke(ToolCall("background_process", {"op": "ps"}), context=_exec_ctx(tmp_path, session_id="s-evict"), services=services)
        assert isinstance(ps_result, ToolSuccess)
        assert isinstance(ps_result.body, BackgroundProcessListBody)
        row_map = {row.process_id: row for row in ps_result.body.processes}
        assert row_map["proc-evict-1"].state == "evicted"
        assert "tail-marker-one" in (row_map["proc-evict-1"].tail_preview or "")

        logs_result = tool.invoke(
            ToolCall("background_process", {"op": "logs", "process_id": "proc-evict-1"}),
            context=_exec_ctx(tmp_path, session_id="s-evict"),
            services=services,
        )
        assert isinstance(logs_result, ToolFailure)
        assert isinstance(logs_result.body, BackgroundProcessExternalBody)
        assert logs_result.body.evicted_job is not None
        assert "tail-marker-one" in str(logs_result.body.evicted_job.get("tail_preview"))

        reader_page = read_process_resource(
            ResourceReadRequest(uri="proc://proc-evict-1"),
            ResourceReadCaller(session_id="s-evict", workspace=tmp_path, revision_id="rev-evict", run_id="run-evict"),
            _ReaderServices(services),
        )
        assert reader_page is not None and reader_page.body is not None
        assert reader_page.body["status"] == "evicted"
        assert "tail-marker-one" in str(reader_page.body["tail_preview"])
        assert "stdout_path" not in reader_page.body
    finally:
        runtime.close()
        host.stop_background()


def test_notify_pattern_wait_wakeup_and_incremental_context_alerts(tmp_path: Path) -> None:
    handle = ProcessHandle(
        process_id="proc-notify",
        pid=99999,
        start_time="1.0",
        stdout_path="/tmp/out",
        stderr_path="/tmp/err",
        running=True,
        exit_code=None,
    )
    services = _ScriptedExecServices(
        handles=[handle],
        logs={("proc-notify", "stdout"): b"booting\nREADY port=8080\nwork\n"},
    )
    record = _identity_record(
        handle=handle,
        command="serve",
        description="server",
        origin_session_id="s-notify",
        notify_pattern="READY|ERROR",
    )
    _write_records(services, {"proc-notify": record}, 0)

    contrib1 = exec_context_contributor(_exec_ctx(tmp_path, session_id="s-notify"), services)
    assert isinstance(contrib1, ContextContribution)
    assert contrib1.role == "user"
    assert "READY port=8080" in contrib1.content

    # Incremental cursor: no new matches -> None
    assert exec_context_contributor(_exec_ctx(tmp_path, session_id="s-notify"), services) is None

    # Appending another matching line wakes background_process(op="wait") cleanly
    services.logs[("proc-notify", "stdout")] += b"ERROR connection reset\n"
    tool = create_background_process_tool()
    waited = tool.invoke(
        ToolCall("background_process", {"op": "wait", "process_id": "proc-notify", "timeout_seconds": 1}),
        context=_exec_ctx(tmp_path, session_id="s-notify"),
        services=services,
    )
    assert isinstance(waited, ToolSuccess)
    assert isinstance(waited.body, BackgroundProcessWaitBody)
    assert waited.body.status == "pattern_matched"
    assert any("ERROR connection reset" in line for line in waited.body.matched_lines)


def test_detect_restart_orphan_uses_psutil_identity_and_session_env() -> None:
    env = {**os.environ, "VOIDCODE_SESSION_EXEC": "session-orphan-test"}
    with subprocess.Popen(
        _python("import sys", "print('ready', flush=True)", "sys.stdin.read()"),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdout is not None and proc.stdout.readline() == "ready\n"
        identity = process_start_identity(proc.pid)
        assert identity != ""
        assert detect_restart_orphan(proc.pid, identity, "session-orphan-test") is True
        assert detect_restart_orphan(proc.pid, "wrong-start", "session-orphan-test") is False
        assert detect_restart_orphan(proc.pid, identity, "other-session") is False
    assert detect_restart_orphan(proc.pid, identity, "session-orphan-test") is False


class _FakeWaitServices(FakeServices):
    def __init__(self, pages: dict[str, list[ResourcePage | None]], *, unavailable: bool = False) -> None:
        super().__init__()
        self.pages = pages
        self.unavailable = unavailable
        self.calls: list[ResourceReadRequest] = []
        self.waited_children: list[tuple[str, ...]] = []
        self._stored_state: dict[str, object] | None = None

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        self.calls.append(request)
        if self.unavailable:
            raise ResourceUnavailable("exec disabled")
        pid = request.uri.removeprefix("proc://")
        if request.byte_offset is not None and pid == "proc-big":
            return ResourcePage(
                output=TextOutput("tail"),
                body={
                    "type": "process_output",
                    "process_id": pid,
                    "running": False,
                    "exit_code": 0,
                    "offset": request.byte_offset,
                    "total_bytes": 9000,
                    "displayed_byte_count": 4096,
                    "next_byte_offset": None,
                    "encoding": "utf-8",
                    "raw_content": "tail-chunk",
                },
            )
        seq = self.pages.get(pid, [])
        if not seq:
            return None
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def get_state(self, scope: str = "session", owner: str | None = None) -> tuple[Mapping[str, object] | None, int]:
        _ = (scope, owner)
        return self._stored_state, 0

    def wait_children(self, child_session_ids: Sequence[str]) -> tuple[ChildOutcome, ...]:
        self.waited_children.append(tuple(child_session_ids))
        return ()

    def list_descendants(self) -> tuple[DescendantNode, ...]:
        return ()


def test_wait_args_validation_and_tail_preview_truncation_notice(tmp_path: Path) -> None:
    args = WaitArgsModel.model_validate({"process_ids": ["proc://abc", "abc", "proc://xyz/"], "timeout_seconds": 5})
    assert args.process_ids == ("abc", "xyz")
    assert args.timeout_seconds == 5.0

    big_first = ResourcePage(
        output=TextOutput("head"),
        body={
            "type": "process_output",
            "process_id": "proc-big",
            "running": False,
            "exit_code": 0,
            "offset": 0,
            "total_bytes": 9000,
            "displayed_byte_count": 4096,
            "next_byte_offset": 4096,
            "encoding": "utf-8",
            "raw_content": "head-chunk",
        },
    )
    fake = _FakeWaitServices({"proc-big": [big_first]})
    tool = wait_tool
    res = tool.invoke(
        ToolCall("wait", {"process_ids": ["proc://proc-big"], "timeout_seconds": 2}),
        context=_exec_ctx(tmp_path),
        services=fake,
    )
    assert isinstance(res, ToolSuccess)
    assert isinstance(res.body, WaitBody)
    assert len(res.body.processes) == 1
    row = res.body.processes[0]
    assert row["truncated"] is True
    assert row["byte_offset"] == 9000 - 4096
    assert row["output_preview"] == "tail-chunk"
    output = res.output
    assert isinstance(output, TextOutput)
    assert "truncated preview from byte_offset=" in output.text

    unavailable_res = tool.invoke(
        ToolCall("wait", {"process_ids": ["proc-big"]}),
        context=_exec_ctx(tmp_path),
        services=_FakeWaitServices({}, unavailable=True),
    )
    assert isinstance(unavailable_res, ToolFailure)
    assert "unavailable" in unavailable_res.error.lower()

    # wait(process_ids=...) skips child subagents unless include_children=True.
    from voidcode.plugins.subagents.constants import SCHEMA_VERSION

    decoupled = _FakeWaitServices({"proc-big": [big_first]})
    decoupled._stored_state = {
        "schema_version": SCHEMA_VERSION,
        "children": {"child-1": {"label": "worker", "group_id": None, "subagent_type": None, "result_schema": None}},
        "groups": {},
    }
    tool.invoke(ToolCall("wait", {"process_ids": ["proc://proc-big"], "timeout_seconds": 2}), context=_exec_ctx(tmp_path), services=decoupled)
    assert decoupled.waited_children == []
    tool.invoke(
        ToolCall("wait", {"process_ids": ["proc://proc-big"], "timeout_seconds": 2, "include_children": True}),
        context=_exec_ctx(tmp_path),
        services=decoupled,
    )
    assert decoupled.waited_children == [("child-1",)]
