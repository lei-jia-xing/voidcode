"""Behavior tests for the exec plugin's shell tool on the core process lease.

The lease owns the machine, so these tests drive a fake lease: it records the call the tool made
and returns the scripted raw `ProcessResult` the host would have produced. What is under test is
the tool's contract — argv/cwd/timeout/raw mode, byte-identical references, no post-run spill,
and honest aggregate capture/timeout/cancellation flags.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from voidcode.capabilities.exec.shell_exec import ShellExecResultBody
from voidcode.plugins.exec import create_plugin
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactReference, ProcessFailure, ProcessResult, RawStreamCapture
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
    """A scripted lease: records the call it received and returns the result it was given."""

    def __init__(self, result: ProcessResult | None = None) -> None:
        supplied = result if result is not None else ProcessResult(exit_code=0, stdout="", stderr="", duration_ms=1)
        if supplied.raw:
            self.result = supplied
        else:
            captures = tuple(
                RawStreamCapture(
                    stream=stream,
                    bytes_captured=len(payload),
                    bytes_dropped=0,
                    artifact=ArtifactReference(hashlib.sha256(payload).hexdigest(), len(payload), "application/octet-stream"),
                )
                for stream, payload in (("stdout", supplied.stdout.encode()), ("stderr", supplied.stderr.encode()))
            )
            self.result = replace(supplied, stdout="", stderr="", raw=captures)
        self.calls: list[dict[str, object]] = []
        self.spills: list[dict[str, object]] = []

    def run_process(
        self,
        argv: object,
        *,
        cwd: object = None,
        env: object = None,
        stdin: object = None,
        timeout_seconds: object = None,
        max_output_bytes: object = 262144,
        on_output: object = None,
        raw_capture: object = False,
        raw_media_type: object = "application/octet-stream",
    ) -> ProcessResult:
        self.calls.append(
            {
                "argv": argv,
                "cwd": cwd,
                "env": env,
                "stdin": stdin,
                "timeout_seconds": timeout_seconds,
                "max_output_bytes": max_output_bytes,
                "on_output": on_output,
                "raw_capture": raw_capture,
                "raw_media_type": raw_media_type,
            }
        )
        return self.result

    def run_query_process(
        self,
        argv: object,
        *,
        cwd: object = None,
        env: object = None,
        stdin: object = None,
        timeout_seconds: object = None,
        max_output_bytes: object = 262144,
        on_output: object = None,
        raw_capture: object = False,
        raw_media_type: object = "application/octet-stream",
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

    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.spills.append({"data": payload, "media_type": media_type})
        return ArtifactReference(hashlib.sha256(payload).hexdigest(), len(payload), media_type)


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


def _invoke(command: str, tmp_path: Path, lease: _FakeLease, *, timeout: int | None = None, abort_signal: ProviderAbortSignal | None = None):
    # This fake implements only the synchronous run_process surface, so pin
    # auto_background off; the supervised path is covered by integration tests.
    arguments: dict[str, object] = {"command": command, "auto_background": False}
    if timeout is not None:
        arguments["timeout"] = timeout
    return _shell_tool().invoke(
        ToolCall("shell_exec", arguments),
        context=_context(tmp_path, abort_signal),
        services=lease,  # type: ignore[arg-type]
    )


def test_shell_exec_runs_in_the_workspace_and_reports_success(tmp_path: Path) -> None:
    command = '"python" -c "import os; print(os.getcwd())"'
    lease = _FakeLease(ProcessResult(exit_code=0, stdout=f"{tmp_path.resolve()}\n", stderr="", duration_ms=12))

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
    assert lease.spills == []
    assert body.as_payload()["exit_code"] == 0
    call = lease.calls[0]
    assert call["argv"] == [*_SHELL_WRAPPER, command]
    assert call["cwd"] == tmp_path.resolve()
    assert call["timeout_seconds"] == 120.0
    assert call["max_output_bytes"] == 128 * 1024 * 1024
    assert call["raw_capture"] is True
    assert call["raw_media_type"] == "text/plain; charset=utf-8"


def test_shell_exec_preserves_non_utf8_raw_bytes(tmp_path: Path) -> None:
    payload = b"raw\x00\xff\r\n"
    reference = ArtifactReference(hashlib.sha256(payload).hexdigest(), len(payload), "text/plain; charset=utf-8")
    empty = ArtifactReference(hashlib.sha256(b"").hexdigest(), 0, "application/octet-stream")
    lease = _FakeLease(
        ProcessResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=1,
            raw=(
                RawStreamCapture("stdout", len(payload), 0, reference),
                RawStreamCapture("stderr", 0, 0, empty),
            ),
        )
    )

    result = _invoke("emit bytes", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ShellExecResultBody)
    assert result.body.stdout == reference
    assert lease.spills == []


def test_shell_exec_surfaces_raw_capture_failure(tmp_path: Path) -> None:
    empty = ArtifactReference(hashlib.sha256(b"").hexdigest(), 0, "application/octet-stream")
    lease = _FakeLease(
        ProcessResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=1,
            truncated=True,
            raw=(
                RawStreamCapture("stdout", 0, 5, None, capture_error="disk full"),
                RawStreamCapture("stderr", 0, 0, empty),
            ),
        )
    )

    result = _invoke("emit bytes", tmp_path, lease)

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "process_capture_failed"
    assert "disk full" in result.error


def test_shell_exec_nonzero_exit_keeps_streams_apart(tmp_path: Path) -> None:
    lease = _FakeLease(ProcessResult(exit_code=7, stdout="stdout\n", stderr="stderr\n", duration_ms=5))

    result = _invoke("exit 7", tmp_path, lease)

    assert isinstance(result, ToolFailure)
    assert isinstance(result.output, EmptyOutput)
    assert result.output.presentation is not None and "Captured raw stdout:" in result.output.presentation
    assert "Command exited with code 7" in result.error
    assert isinstance(result.body, ShellExecResultBody)
    assert result.body.exit_code == 7
    assert result.body.stdout.sha256 == hashlib.sha256(b"stdout\n").hexdigest()
    assert result.body.stderr.sha256 == hashlib.sha256(b"stderr\n").hexdigest()


def test_shell_exec_reports_a_zero_exit_without_streams(tmp_path: Path) -> None:
    lease = _FakeLease(ProcessResult(exit_code=3, stdout="", stderr="", duration_ms=5))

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
        def run_process(self, argv: object, **kwargs: object) -> ProcessResult:
            raise failure

    result = _invoke("echo ok", tmp_path, FailingLease())

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == reason
    assert text in result.error


def test_shell_exec_timeout_returns_a_partial_body_with_its_artifact(tmp_path: Path) -> None:
    lease = _FakeLease(ProcessResult(exit_code=None, stdout="partial\n", stderr="", duration_ms=1000, timed_out=True))

    result = _invoke("sleep 1", tmp_path, lease, timeout=1)

    assert isinstance(result, ToolFailure)
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.timed_out is True
    assert body.exit_code is None
    assert body.timeout == 1
    assert body.stdout.sha256 == hashlib.sha256(b"partial\n").hexdigest()
    assert result.error == "shell_exec command timed out after 1s"
    assert result.timeout_seconds == 1
    assert lease.calls[0]["timeout_seconds"] == 1.0
    assert body.stderr.bytes == 0
    assert lease.spills == []


def test_shell_exec_cancellation_reports_the_abort_signal(tmp_path: Path) -> None:
    signal = _AbortSignal()
    signal.set_cancelled(True, reason="test abort")
    lease = _FakeLease(ProcessResult(exit_code=None, stdout="started\n", stderr="", duration_ms=20, cancelled=True))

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


def test_shell_exec_reuses_raw_artifacts_without_post_run_spills(tmp_path: Path) -> None:
    full = "x" * (60 * 1024)
    result_value = ProcessResult(exit_code=0, stdout=full, stderr="", duration_ms=8)
    lease = _FakeLease(result_value)

    result = _invoke("generate", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    body = result.body
    assert isinstance(body, ShellExecResultBody)
    assert body.stdout.sha256 == hashlib.sha256(full.encode()).hexdigest()
    assert isinstance(result.output, EmptyOutput)
    assert lease.spills == []
    assert result.output.bounds.reference == body.stdout
    assert result.output.presentation is not None and full not in result.output.presentation


def test_shell_exec_forwards_bounded_progress_chunks(tmp_path: Path) -> None:
    lease = _FakeLease(ProcessResult(exit_code=0, stdout="hi\n", stderr="", duration_ms=2))
    chunks: list[Mapping[str, object]] = []
    context = _context_with_progress(tmp_path, chunks)

    result = _shell_tool().invoke(ToolCall("shell_exec", {"command": "echo hi", "auto_background": False}), context=context, services=lease)  # type: ignore[arg-type]

    assert isinstance(result, ToolSuccess)
    on_output = lease.calls[0]["on_output"]
    assert callable(on_output)
    on_output("stdout", b"hi\r\nthere")
    on_output("stderr", b"y" * 20_000)
    assert chunks == [
        {"stream": "stdout", "text": "hi\nthere", "run_id": "run-test", "invocation_id": "invocation-test"},
        {"stream": "stderr", "text": "y" * 12_000, "run_id": "run-test", "invocation_id": "invocation-test"},
        {"stream": "stderr", "text": "y" * 8_000, "run_id": "run-test", "invocation_id": "invocation-test"},
    ]


def test_shell_exec_without_a_progress_sink_asks_for_no_callback(tmp_path: Path) -> None:
    lease = _FakeLease()

    result = _invoke("echo hi", tmp_path, lease)

    assert isinstance(result, ToolSuccess)
    assert lease.calls[0]["on_output"] is None


def test_expected_failure_boundary_is_shared_and_narrow() -> None:
    import importlib

    from voidcode.capabilities.tool_errors import expected_failures, raise_tool_diagnostic

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("voidcode.capabilities.files.errors")

    @expected_failures
    def invariant(call: ToolCall) -> ToolResult:
        raise ValueError("programmer bug")

    @expected_failures
    def infrastructure(call: ToolCall) -> ToolResult:
        raise OSError("io failure")

    @expected_failures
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
