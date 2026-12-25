"""Behavior tests for the exec plugin's shell tool on the core process lease.

The lease owns the machine, so these tests drive a fake supervised lease: it
records the spawn the tool made and pages scripted spool bytes back through
read_process_output. What is under test is the tool's contract — argv/cwd,
byte-identical artifact spills, honest capture/timeout/cancellation flags,
and failure classification by typed kind.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from voidcode.capabilities.exec.shell_exec import ShellExecResultBody
from voidcode.plugins.exec import create_plugin
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactReference, ProcessFailure, ProcessHandle, ProcessOutput
from voidcode.sdk.tools import EmptyOutput, ToolCall, ToolFailure, ToolResult, ToolSuccess

_SHELL_WRAPPER = ["cmd.exe", "/c"] if os.name == "nt" else ["/bin/sh", "-c"]


class _AbortSignal:
    def __init__(self) -> None:
        self._cancelled = False
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self._cancelled = value
        self._reason = reason


class _FakeLease:
    """A scripted supervised-process lease: spawn/read/list/cancel/spill/state.

    ``stdout``/``stderr`` are the spool bytes read_process_output pages over;
    a ``running`` handle never exits on its own (timeout/cancel tests drive
    the tool's deadline/abort paths, which then cancel it)."""

    def __init__(
        self,
        *,
        stdout: bytes | str = b"",
        stderr: bytes | str = b"",
        exit_code: int | None = 0,
        running: bool = False,
        spawn_error: Exception | None = None,
        spill_error: Exception | None = None,
    ) -> None:
        self._stdout = stdout.encode() if isinstance(stdout, str) else bytes(stdout)
        self._stderr = stderr.encode() if isinstance(stderr, str) else bytes(stderr)
        self._exit_code = exit_code
        self._running = running
        self._spawn_error = spawn_error
        self._spill_error = spill_error
        self.calls: list[dict[str, object]] = []
        self.spills: list[dict[str, object]] = []
        self.cancelled: list[str] = []
        self._handle: ProcessHandle | None = None
        self._state: dict[str, object] = {}
        self._version = 0

    def spawn_process(
        self,
        argv: object,
        *,
        cwd: object = None,
        env: object = None,
        stdin: object = False,
        stdout_path: object = None,
        stderr_path: object = None,
        process_id: object = None,
    ) -> ProcessHandle:
        self.calls.append(
            {"argv": list(argv), "cwd": cwd, "env": env, "stdin": stdin, "process_id": process_id}  # ty: ignore[invalid-argument-type]
        )
        if self._spawn_error is not None:
            raise self._spawn_error
        self._handle = ProcessHandle(
            process_id=str(process_id),
            pid=4242,
            start_time="t0",
            stdout_path="/spool/stdout.log",
            stderr_path="/spool/stderr.log",
            running=self._running,
            exit_code=None if self._running else self._exit_code,
        )
        return self._handle

    def read_process_output(self, process_id: str, *, stream: str = "stdout", offset: int = 0, limit: int = 65536) -> ProcessOutput:
        data = self._stdout if stream == "stdout" else self._stderr
        page = data[offset : offset + limit]
        return ProcessOutput(
            process_id=process_id,
            stream=stream,  # ty: ignore[invalid-argument-type]
            offset=offset,
            total_bytes=len(data),
            data=page,
            eof=offset + len(page) >= len(data),
            running=self._handle.running if self._handle is not None else False,
        )

    def list_processes(self) -> tuple[ProcessHandle, ...]:
        return (self._handle,) if self._handle is not None else ()

    def cancel_process(self, process_id: str, reason: str = "owner cancellation") -> bool:
        self.cancelled.append(process_id)
        if self._handle is not None and self._handle.process_id == process_id:
            self._handle = replace(self._handle, running=False, exit_code=-15)
        return True

    def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
        if self._spill_error is not None:
            raise self._spill_error
        payload = b"".join(chunks)
        self.spills.append({"data": payload, "media_type": media_type})
        return ArtifactReference(hashlib.sha256(payload).hexdigest(), len(payload), media_type)

    def get_state(self, scope: str = "session") -> tuple[Mapping[str, object] | None, int]:
        return (dict(self._state) or None, self._version)

    def replace_state(self, state: Mapping[str, object], expected_version: int, scope: str = "session") -> int:
        self._state = dict(state)
        self._version = expected_version + 1
        return self._version


def _context_with_progress(workspace: Path, chunks: list[Mapping[str, object]]) -> ToolContext:
    """The SDK context carries the progress sink as a field; append to a list to observe it."""
    return ToolContext(
        workspace=workspace,
        session_id="session-test",
        run_id="run-test",
        invocation_id="invocation-test",
        revision_id="rev-test",
        actor="model",
        emit_tool_progress=chunks.append,
    )


def _shell_tool():
    return create_plugin({}).tools[0]


def _context(workspace: Path, abort_signal: ProviderAbortSignal | None = None) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="session-test",
        run_id="run-test",
        invocation_id="invocation-test",
        revision_id="rev-test",
        actor="model",
        abort_signal=abort_signal,
    )


def _invoke(
    command: str,
    tmp_path: Path,
    lease: _FakeLease,
    *,
    timeout: int | None = None,
    abort_signal: ProviderAbortSignal | None = None,
    auto_background: bool = False,
):
    arguments: dict[str, object] = {"command": command, "auto_background": auto_background}
    if timeout is not None:
        arguments["timeout"] = timeout
    return _shell_tool().invoke(
        ToolCall("shell_exec", arguments),
        context=_context(tmp_path, abort_signal),
        services=lease,  # type: ignore[arg-type]
    )


def test_shell_exec_runs_in_the_workspace_and_reports_success(tmp_path: Path) -> None:
    command = '"python" -c "import os; print(os.getcwd())"'
    lease = _FakeLease(stdout=f"{tmp_path.resolve()}\n", exit_code=0)

    result = _invoke(command, tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.output, EmptyOutput)
    assert result.output.presentation is not None and "Captured raw stdout:" in result.output.presentation
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.command == command
    assert body.cwd == str(tmp_path.resolve())
    assert body.exit_code == 0
    assert body.timeout == 120
    assert body.truncated is False
    assert body.stdout.sha256 == hashlib.sha256(f"{tmp_path.resolve()}\n".encode()).hexdigest()
    assert body.stderr.bytes == 0
    assert [s["data"] for s in lease.spills] == [f"{tmp_path.resolve()}\n".encode(), b""]
    assert body.as_payload()["exit_code"] == 0
    call = lease.calls[0]
    assert call["argv"] == [*_SHELL_WRAPPER, command]
    assert call["cwd"] == tmp_path.resolve()
    assert call["stdin"] is False
    assert str(call["process_id"]).startswith("proc-")


def test_shell_exec_preserves_non_utf8_raw_bytes(tmp_path: Path) -> None:
    payload = b"raw\x00\xff\r\n"
    lease = _FakeLease(stdout=payload, exit_code=0)

    result = _invoke("emit bytes", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ShellExecResultBody)
    assert result.body.stdout == ArtifactReference(hashlib.sha256(payload).hexdigest(), len(payload), "text/plain; charset=utf-8")
    assert lease.spills[0]["data"] == payload


def test_shell_exec_surfaces_capture_failure_as_diagnostic(tmp_path: Path) -> None:
    lease = _FakeLease(spill_error=ProcessFailure("capture_failed", "disk full"))

    result = _invoke("emit bytes", tmp_path, lease)

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "process_capture_failed"
    assert "disk full" in result.error


def test_shell_exec_nonzero_exit_keeps_streams_apart(tmp_path: Path) -> None:
    lease = _FakeLease(stdout="stdout\n", stderr="stderr\n", exit_code=7)

    result = _invoke("exit 7", tmp_path, lease)

    assert isinstance(result, ToolFailure)
    assert isinstance(result.output, EmptyOutput)
    assert result.output.presentation is not None and "Captured raw stdout:" in result.output.presentation
    assert "[stdout]\nstdout" in result.output.presentation
    assert "[stderr]" not in result.output.presentation
    assert "Command exited with code 7" in result.error
    assert "[stdout tail] stdout" in result.error
    assert "[stderr tail] stderr" in result.error
    assert isinstance(result.body, ShellExecResultBody)
    assert result.body.exit_code == 7
    assert result.output.bounds.reference == result.body.stderr
    assert result.body.stdout.sha256 == hashlib.sha256(b"stdout\n").hexdigest()
    assert result.body.stderr.sha256 == hashlib.sha256(b"stderr\n").hexdigest()


def test_shell_exec_exit_zero_with_stderr_surfaces_bounded_stderr_tail(tmp_path: Path) -> None:
    noisy_stderr = "w" * 3000 + "\nfinal warning\n"
    lease = _FakeLease(stdout="ok\n", stderr=noisy_stderr, exit_code=0)

    result = _invoke("warn", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ShellExecResultBody)
    assert isinstance(result.output, EmptyOutput)
    assert result.output.bounds.reference == result.body.stdout
    presentation = result.output.presentation or ""
    assert "Captured raw stdout:" in presentation
    assert "\n[stderr]\n" in presentation
    stderr_section = presentation.split("\n[stderr]\n", 1)[1]
    assert "final warning" in stderr_section
    assert len(stderr_section.encode("utf-8")) <= 2048


def test_shell_exec_exit_zero_with_whitespace_stderr_omits_empty_header(tmp_path: Path) -> None:
    lease = _FakeLease(stdout="ok\n", stderr="   \n", exit_code=0)
    result = _invoke("quiet", tmp_path, lease)
    assert isinstance(result, ToolSuccess) and isinstance(result.output, EmptyOutput)
    assert "[stderr]" not in (result.output.presentation or "")


def test_shell_exec_none_exit_code_with_stderr_keeps_stderr_visible(tmp_path: Path) -> None:
    lease = _FakeLease(stdout="out\n", stderr="err\n", exit_code=None)
    result = _invoke("unknown-exit", tmp_path, lease)
    assert isinstance(result, ToolFailure) and isinstance(result.output, EmptyOutput)
    assert isinstance(result.body, ShellExecResultBody)
    assert result.output.bounds.reference == result.body.stdout
    assert "[stderr]\nerr" in (result.output.presentation or "")


def test_shell_exec_reports_a_zero_exit_without_streams(tmp_path: Path) -> None:
    lease = _FakeLease(exit_code=3)

    result = _invoke("false", tmp_path, lease)

    assert isinstance(result, ToolFailure)
    assert result.error.startswith("Command exited with code 3; captured stderr:")


@pytest.mark.parametrize("command", ["cat file.txt", "grep foo file.txt", "sed -i 's/a/b/' file.txt", "find . -name x"])
def test_shell_exec_passes_commands_to_the_lease(tmp_path: Path, command: str) -> None:
    lease = _FakeLease()

    result = _invoke(command, tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert lease.calls[0]["argv"] == [*_SHELL_WRAPPER, command]


def test_shell_exec_requires_a_command(tmp_path: Path) -> None:
    result = _shell_tool().invoke(ToolCall("shell_exec", {}), context=_context(tmp_path), services=_FakeLease())  # type: ignore[arg-type]

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "tool_input_validation"


def test_shell_exec_rejects_an_invalid_workspace_as_a_typed_failure(tmp_path: Path) -> None:
    lease = _FakeLease()

    result = _shell_tool().invoke(
        ToolCall("shell_exec", {"command": "echo ok"}),
        context=_context(tmp_path / "missing"),
        services=lease,  # type: ignore[arg-type]
    )

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "invalid_workspace"
    assert not lease.calls


@pytest.mark.parametrize(
    ("failure", "reason", "text"),
    [
        # Deliberately misleading text proves classification uses only the typed kind.
        (ProcessFailure("start_failed", "sandbox helper failed"), "process_start_failed", "could not start the command"),
        (
            ProcessFailure("capture_failed", "failed to start process"),
            "process_capture_failed",
            "failed while capturing process output",
        ),
        (
            ProcessFailure("sandbox_failed", "while reading process output"),
            "sandbox_helper_failed",
            "sandbox helper failed after the command ran",
        ),
    ],
)
def test_shell_exec_classifies_expected_service_failures(tmp_path: Path, failure: ProcessFailure, reason: str, text: str) -> None:
    class FailingLease(_FakeLease):
        def spawn_process(self, argv: object, **kwargs: object) -> ProcessHandle:
            raise failure

    result = _invoke("echo ok", tmp_path, FailingLease())

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == reason
    assert text in result.error


def test_shell_exec_timeout_returns_a_partial_body_with_its_artifact(tmp_path: Path) -> None:
    lease = _FakeLease(stdout="partial\n", running=True)

    result = _invoke("sleep 1", tmp_path, lease, timeout=1)

    assert isinstance(result, ToolFailure)
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.timed_out is True
    assert body.exit_code == -15
    assert body.timeout == 1
    assert body.stdout.sha256 == hashlib.sha256(b"partial\n").hexdigest()
    assert result.error == "shell_exec command timed out after 1s"
    assert result.timeout_seconds == 1
    assert lease.cancelled == [lease.calls[0]["process_id"]]
    assert body.stderr.bytes == 0


def test_shell_exec_cancellation_reports_the_abort_signal(tmp_path: Path) -> None:
    signal = _AbortSignal()
    signal.set_cancelled(True, reason="test abort")
    lease = _FakeLease(stdout="started\n", running=True)

    result = _invoke("sleep 1", tmp_path, lease, abort_signal=signal)

    assert isinstance(result, ToolFailure)
    assert result.error == "User aborted the command."
    assert isinstance(result.output, EmptyOutput)
    assert result.output.presentation is not None and result.output.presentation.startswith("User aborted the command.\n\nCaptured raw stdout:")
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.cancelled is True
    assert body.reason == "test abort"
    assert body.timed_out is False
    assert body.stdout.sha256 == hashlib.sha256(b"started\n").hexdigest()
    assert body.as_payload()["reason"] == "test abort"
    assert result.execution is not None and result.execution.cancellation_signalled is True
    assert len(lease.cancelled) == 1


@pytest.mark.parametrize("timeout", [0, -1, 601, True, "5", 1.5])
def test_shell_exec_rejects_invalid_timeout_before_process_start(tmp_path: Path, timeout: object) -> None:
    lease = _FakeLease()
    result = _shell_tool().invoke(
        ToolCall("shell_exec", {"command": "echo ok", "timeout": timeout}),
        context=_context(tmp_path),
        services=lease,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"
    assert not lease.calls


def test_shell_exec_rejects_unknown_arguments(tmp_path: Path) -> None:
    lease = _FakeLease()
    result = _shell_tool().invoke(
        ToolCall("shell_exec", {"command": "echo ok", "typo": True}),
        context=_context(tmp_path),
        services=lease,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"
    assert not lease.calls


def test_shell_exec_spills_full_capture_to_artifacts(tmp_path: Path) -> None:
    full = "x" * (60 * 1024)
    lease = _FakeLease(stdout=full, exit_code=0)

    result = _invoke("generate", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.stdout.sha256 == hashlib.sha256(full.encode()).hexdigest()
    assert isinstance(result.output, EmptyOutput)
    assert lease.spills[0]["data"] == full.encode()
    assert result.output.bounds.reference == body.stdout
    assert result.output.presentation is not None and full not in result.output.presentation


def test_progress_sink_bounds_and_splits_chunks(tmp_path: Path) -> None:
    from voidcode.capabilities.exec.shell_exec import _progress_sink

    chunks: list[Mapping[str, object]] = []
    context = _context_with_progress(tmp_path, chunks)
    sink = _progress_sink(context)
    assert sink is not None
    sink("stdout", b"hi\r\nthere")
    sink("stderr", b"y" * 20_000)
    assert chunks == [
        {"stream": "stdout", "text": "hi\nthere", "run_id": "run-test", "invocation_id": "invocation-test"},
        {"stream": "stderr", "text": "y" * 12_000, "run_id": "run-test", "invocation_id": "invocation-test"},
        {"stream": "stderr", "text": "y" * 8_000, "run_id": "run-test", "invocation_id": "invocation-test"},
    ]


def test_shell_exec_forwards_drained_output_to_progress_sink(tmp_path: Path) -> None:
    lease = _FakeLease(stdout="hi\n", exit_code=0)
    chunks: list[Mapping[str, object]] = []
    context = _context_with_progress(tmp_path, chunks)

    result = _shell_tool().invoke(ToolCall("shell_exec", {"command": "echo hi", "auto_background": False}), context=context, services=lease)  # type: ignore[arg-type]

    assert isinstance(result, ToolSuccess)
    assert chunks == [{"stream": "stdout", "text": "hi\n", "run_id": "run-test", "invocation_id": "invocation-test"}]


def test_expected_failure_boundary_is_shared_and_narrow() -> None:
    import importlib

    from voidcode.capabilities.tool_errors import expected_failures, raise_tool_diagnostic

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("voidcode.capabilities.files.errors")

    @expected_failures(tool_name="invariant")
    def invariant(call: ToolCall) -> ToolResult:
        raise ValueError("programmer bug")

    @expected_failures(tool_name="infrastructure")
    def infrastructure(call: ToolCall) -> ToolResult:
        raise OSError("io failure")

    @expected_failures(tool_name="expected")
    def expected(call: ToolCall) -> ToolResult:
        raise_tool_diagnostic(
            message="expected failure",
            error_kind="tool_execution_error",
            reason="expected_failure",  # ty: ignore[invalid-argument-type]  # deliberate invalid reason; wire details stay open
        )

    with pytest.raises(ValueError, match="programmer bug"):
        invariant(ToolCall("probe", {}))
    with pytest.raises(OSError, match="io failure"):
        infrastructure(ToolCall("probe", {}))
    result = expected(ToolCall("probe", {}))
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "tool_execution_error"
    assert result.diagnostics.details["reason"] == "expected_failure"


def test_exec_plugin_config_auto_background_override(tmp_path: Path) -> None:
    from voidcode.capabilities.exec import create_plugin as create_exec_plugin

    with pytest.raises(ValueError, match="unsupported keys"):
        create_exec_plugin({"unknown_key": True})
    with pytest.raises(ValueError, match="bool"):
        create_exec_plugin({"auto_background": "false"})

    plugin = create_exec_plugin({"auto_background": False})
    tool = next(t for t in plugin.tools if t.definition.name == "shell_exec")
    lease = _FakeLease(running=True, stdout="partial\n")
    result = tool.invoke(
        ToolCall("shell_exec", {"command": "sleep 10", "timeout": 1, "auto_background": True}),
        context=_context(tmp_path),
        services=lease,  # type: ignore[arg-type]
    )
    assert isinstance(result, ToolFailure)
    assert "timed out" in result.error
    assert len(lease.cancelled) == 1
