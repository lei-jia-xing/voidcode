"""Bounded output, stable failures, and cancellation behavior for the ``!`` command."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.exec.shell_exec import SHELL_CAPTURE_BYTES, shell_argv
from voidcode.plugins.user_shell.user_shell import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_SHELL_EVENT_BYTES,
    PREVIEW_BYTES,
    ShellErrorCode,
    clip_text,
    event_payload_size,
)
from voidcode.plugins.user_shell.user_shell_plugin import ShellCommand
from voidcode.sdk.commands import CommandInvocation, PrefixEntry
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import (
    ArtifactPage,
    ArtifactReference,
    ProcessFailure,
    ProcessResult,
    ProcessStream,
    RawStreamCapture,
)
from voidcode.sdk.tools import ToolEffect


class _Abort:
    def __init__(self, cancelled: bool = False) -> None:
        self._cancelled = cancelled

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return "test cancel" if self._cancelled else None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        _ = reason
        self._cancelled = value


class ProcessServices(FakeServices):
    def __init__(
        self,
        result: ProcessResult | None = None,
        *,
        error: BaseException | None = None,
        capture_error: BaseException | None = None,
        capture_error_stream: ProcessStream = "stdout",
        raw_output: tuple[bytes, bytes] | None = None,
    ) -> None:
        super().__init__()
        self.result = result or ProcessResult(exit_code=0, stdout="", stderr="", duration_ms=0)
        self.error = error
        self.capture_error = capture_error
        self.capture_error_stream = capture_error_stream
        self.raw_output = raw_output
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.recorded_events: list[tuple[str, Mapping[str, object]]] = []
        self.artifacts: dict[str, bytes] = {}
        self.references: dict[str, ArtifactReference] = {}
        self.reads: list[tuple[str, int, int]] = []
        self.raw_result: ProcessResult | None = None

    def run_process(self, argv: Sequence[str], **kwargs: object) -> ProcessResult:
        self.calls.append((list(argv), dict(kwargs)))
        if self.error is not None:
            raise self.error
        assert kwargs.get("raw_capture") is True
        media_type = kwargs.get("raw_media_type")
        assert isinstance(media_type, str)
        raw_output = self.raw_output if self.raw_output is not None else (self.result.stdout.encode("utf-8"), self.result.stderr.encode("utf-8"))
        streams: tuple[tuple[ProcessStream, bytes], tuple[ProcessStream, bytes]] = (
            ("stdout", raw_output[0]),
            ("stderr", raw_output[1]),
        )
        callback = kwargs.get("on_output")
        captures: list[RawStreamCapture] = []
        for stream, data in streams:
            if callable(callback):
                callback(stream, data)
            if self.capture_error is not None and stream == self.capture_error_stream:
                capture_error = f"{type(self.capture_error).__name__}: {self.capture_error}"
                captures.append(RawStreamCapture(stream, 0, len(data), None, capture_error))
                continue
            digest = hashlib.sha256(data).hexdigest()
            reference = ArtifactReference(sha256=digest, bytes=len(data), media_type=media_type)
            self.artifacts[digest] = data
            self.references[digest] = reference
            dropped = 1 if self.result.truncated and stream == "stdout" else 0
            captures.append(RawStreamCapture(stream, len(data), dropped, reference))
        self.raw_result = ProcessResult(
            exit_code=self.result.exit_code,
            stdout="",
            stderr="",
            duration_ms=self.result.duration_ms,
            truncated=self.result.truncated or any(capture.bytes_dropped > 0 for capture in captures),
            timed_out=self.result.timed_out,
            cancelled=self.result.cancelled,
            effects=self.result.effects,
            raw=tuple(captures),
            capture_issue=self.result.capture_issue,
        )
        return self.raw_result

    def run_query_process(self, argv: Sequence[str], **kwargs: object) -> ProcessResult:
        return self.run_process(argv, **kwargs)

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        self.reads.append((sha256, offset, limit))
        data = self.artifacts[sha256]
        page_data = data[offset : offset + limit]
        return ArtifactPage(
            artifact=self.references[sha256],
            offset=offset,
            data=page_data,
            eof=offset + len(page_data) >= len(data),
        )

    def stage_event(self, event_type: str, payload: Mapping[str, object]) -> None:
        self.recorded_events.append((event_type, payload))


def _invoke(
    tmp_path: Path,
    services: ProcessServices,
    command: str = "echo hi",
    *,
    timeout: object = None,
    abort: _Abort | None = None,
):
    arguments: dict[str, object] = {"command": command}
    if timeout is not None:
        arguments["timeout"] = timeout
    context = ToolContext(
        workspace=tmp_path,
        session_id="session",
        run_id="run",
        invocation_id="invocation",
        revision_id="revision",
        actor="user",
        logical_turn="turn",
        abort_signal=abort,  # type: ignore[arg-type]
    )
    return ShellCommand().invoke(CommandInvocation(context=context, name="shell", arguments=arguments), services)


def _sha(value: str | bytes) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


def _event(services: ProcessServices) -> Mapping[str, object]:
    assert len(services.recorded_events) == 1
    event_type, payload = services.recorded_events[0]
    assert event_type == "shell_executed"
    return payload


def test_definition_declares_execute_timeout_and_cancellation_opt_in() -> None:
    definition = ShellCommand.definition

    assert definition.effects == frozenset({ToolEffect.EXECUTE})
    assert definition.busy_gate is False
    assert definition.entry == PrefixEntry("!", "command", "Shell", dialect="cmd" if os.name == "nt" else "posix")
    assert definition.preserve_cancelled_result is True
    schema = ShellCommand.args_model.model_json_schema()
    assert schema["properties"]["timeout"]["maximum"] == 600
    assert schema["properties"]["timeout"]["default"] == DEFAULT_TIMEOUT_SECONDS


def test_shell_argv_is_non_login_and_does_not_read_profiles() -> None:
    if os.name == "nt":
        pytest.skip("POSIX shell assertion")
    argv = shell_argv("echo hi")

    assert argv == ["/bin/sh", "-c", "echo hi"]
    assert "-l" not in argv
    assert "-lc" not in argv


def test_run_process_contract_uses_raw_capture_and_core_ceiling(tmp_path: Path) -> None:
    services = ProcessServices()
    result = _invoke(tmp_path, services, "printf hi", timeout=5)

    assert result.status == "ok"
    argv, kwargs = services.calls[0]
    assert argv == ["/bin/sh", "-c", "printf hi"]
    assert kwargs["cwd"] == tmp_path
    assert kwargs["timeout_seconds"] == 5
    assert kwargs["max_output_bytes"] == SHELL_CAPTURE_BYTES
    assert kwargs["raw_capture"] is True
    assert kwargs["raw_media_type"] == "text/plain; charset=utf-8"


def test_command_is_passed_verbatim() -> None:
    # Direct command invocation is not the TUI `!` route: no prefix stripping happens here.
    services = ProcessServices(ProcessResult(0, "ok", "", 1))
    _invoke(Path("/tmp"), services, "  printf '  x  '  ")

    assert services.calls[0][0][2] == "  printf '  x  '  "


@pytest.mark.parametrize("command", ["", " ", "!", "!  "])
def test_empty_command_never_starts_a_process(tmp_path: Path, command: str) -> None:
    services = ProcessServices()
    result = _invoke(tmp_path, services, command)

    assert result.status == "error"
    assert result.data is not None and result.data["error"] == ShellErrorCode.EMPTY_COMMAND.value
    assert services.calls == []
    assert services.recorded_events == []


@pytest.mark.parametrize("timeout", [0, -1, 601, True, 1.5, "5"])
def test_invalid_timeout_is_a_stable_error(tmp_path: Path, timeout: object) -> None:
    services = ProcessServices()
    result = _invoke(tmp_path, services, "true", timeout=timeout)

    assert result.status == "error"
    assert result.data is not None and result.data["error"] == ShellErrorCode.INVALID_TIMEOUT.value
    assert "guidance" in result.data
    assert services.calls == []
    assert services.recorded_events == []


def test_default_timeout_is_600(tmp_path: Path) -> None:
    services = ProcessServices()
    _invoke(tmp_path, services, "true")
    assert services.calls[0][1]["timeout_seconds"] == 600


def test_success_uses_raw_artifacts_and_bounds_preview(tmp_path: Path) -> None:
    stdout = "o" * (PREVIEW_BYTES + 500)
    stderr = "e" * 100
    services = ProcessServices(ProcessResult(0, stdout, stderr, 12))
    result = _invoke(tmp_path, services, "echo big")

    assert result.status == "ok"
    assert result.data is not None
    assert result.data["status"] == "completed"
    assert result.data["capture_truncated"] is False
    assert result.data["preview_truncated"] is True
    assert result.data["stdout_artifact"] == {
        "sha256": _sha(stdout),
        "bytes": len(stdout.encode("utf-8")),
        "media_type": "text/plain; charset=utf-8",
    }
    assert result.data["stderr_artifact"] == {
        "sha256": _sha(stderr),
        "bytes": len(stderr.encode("utf-8")),
        "media_type": "text/plain; charset=utf-8",
    }
    assert result.data["stdout_uri"] == f"artifact://{_sha(stdout)}"
    assert result.output is not None
    assert "preview truncated" in result.output
    assert f"stdout artifact://{_sha(stdout)}" in result.output
    assert result.data["command"] == "echo big"
    assert services.artifacts[_sha(stdout)] == stdout.encode("utf-8")
    assert services.artifacts[_sha(stderr)] == stderr.encode("utf-8")

    event = _event(services)
    assert event["status"] == "completed"
    assert event["capture_truncated"] is False
    assert event["stdout_artifact"] == result.data["stdout_artifact"]
    assert "stdout" not in event and "stderr" not in event
    assert "record" not in event and "preview" not in event
    assert services.reads == []
    assert event_payload_size(dict(event)) <= MAX_SHELL_EVENT_BYTES


def test_raw_artifacts_preserve_bytes_and_preview_text_semantics(tmp_path: Path) -> None:
    stdout = b"out\x00\xff\r\n"
    stderr = b"err\x80\r\n"
    services = ProcessServices(raw_output=(stdout, stderr))
    result = _invoke(tmp_path, services)

    assert result.status == "ok"
    assert result.output is not None
    assert result.output == "out\x00\ufffd\nerr\ufffd\n"
    assert services.reads == []
    for stream, raw in (("stdout", stdout), ("stderr", stderr)):
        reference = result.data[f"{stream}_artifact"]
        assert reference == {
            "sha256": _sha(raw),
            "bytes": len(raw),
            "media_type": "text/plain; charset=utf-8",
        }
        page = services.read_artifact(_sha(raw), limit=PREVIEW_BYTES * 2 + 4)
        assert page.data == raw


def test_empty_streams_are_still_recoverable_artifacts(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "", "", 1))
    result = _invoke(tmp_path, services, "true")

    assert result.status == "ok"
    assert result.data is not None
    empty_sha = _sha("")
    assert result.data["stdout_artifact"] == {"sha256": empty_sha, "bytes": 0, "media_type": "text/plain; charset=utf-8"}
    assert result.data["stderr_artifact"] == {"sha256": empty_sha, "bytes": 0, "media_type": "text/plain; charset=utf-8"}
    assert result.output == "(no output; exit code 0)"
    assert services.artifacts[empty_sha] == b""


def test_capture_truncation_is_separate_from_artifact(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "retained", "", 0, truncated=True))
    result = _invoke(tmp_path, services)

    assert result.status == "ok"
    assert result.data is not None
    assert result.data["capture_truncated"] is True
    assert result.data["preview_truncated"] is False
    assert result.data["stdout_artifact"] is not None
    assert result.output is not None and "capture limit" in result.output
    event = _event(services)
    assert event["capture_truncated"] is True
    assert event["stdout_artifact"] is not None


def test_nonzero_exit_is_a_command_error_with_recoverable_output(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(7, "stdout\n", "stderr\n", 25))
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert result.error is not None
    assert result.error.startswith("shell command exited with code 7; full output: stdout artifact://")
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.NONZERO_EXIT.value
    assert result.data["status"] == "failed"
    assert result.data["exit_code"] == 7
    assert result.data["guidance"]
    assert result.output == "stdout\nstderr\n"
    assert services.recorded_events and services.artifacts


def test_timeout_is_a_command_error_with_captured_prefix(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(None, "partial\n", "", 25, timed_out=True))
    result = _invoke(tmp_path, services, timeout=2)

    assert result.status == "error"
    assert result.error is not None
    assert result.error.startswith("shell command timed out after 2s; captured prefix: stdout artifact://")
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.TIMED_OUT.value
    assert result.data["status"] == "timed_out"
    assert result.data["timed_out"] is True
    assert result.data["exit_code"] is None
    assert result.output is not None and result.output.startswith("command timed out\npartial")
    assert result.data["stdout_artifact"] is not None
    assert _event(services)["timed_out"] is True


def test_cancelled_result_keeps_partial_preview_without_artifacts(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(None, "partial\n", "", 25, cancelled=True))
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert "cancelled" in (result.error or "")
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.CANCELLED.value
    assert result.data["status"] == "cancelled"
    assert result.data["cancelled"] is True
    assert result.data["stdout_artifact"] is None
    assert result.data["stderr_artifact"] is None
    assert result.output is not None and result.output.startswith("command cancelled\npartial")
    assert _event(services)["cancelled"] is True
    assert "stdout" not in _event(services)
    assert services.raw_result is not None
    assert all(capture.artifact is not None for capture in services.raw_result.raw)
    assert services.artifacts[_sha("partial\n")] == b"partial\n"
    assert services.reads == []
    assert result.data["stdout_uri"] is None
    assert result.data["stderr_uri"] is None
    assert _event(services)["stdout_artifact"] is None
    assert _event(services)["stderr_artifact"] is None


def test_cancellation_precedes_raw_capture_error(tmp_path: Path) -> None:
    services = ProcessServices(
        ProcessResult(None, "partial\n", "", 25, cancelled=True),
        capture_error=OSError("disk full"),
    )
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.CANCELLED.value
    assert result.data["stdout_artifact"] is None
    assert result.data["stderr_artifact"] is None
    assert result.output is not None and result.output.startswith("command cancelled\npartial")
    assert services.raw_result is not None
    assert services.raw_result.raw[0].capture_error is not None
    assert _event(services)["error"] == ShellErrorCode.CANCELLED.value


def test_abort_signal_after_process_completion_is_cancelled(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "done\n", "", 1))
    result = _invoke(tmp_path, services, abort=_Abort(cancelled=True))

    assert result.status == "error"
    assert result.data is not None and result.data["error"] == ShellErrorCode.CANCELLED.value
    assert result.data["stdout_artifact"] is None
    assert _event(services)["cancelled"] is True


@pytest.mark.parametrize(
    ("error", "code"),
    [
        # Deliberately misleading text proves classification uses only the typed kind.
        (ProcessFailure("start_failed", "sandbox helper failed and while reading output"), ShellErrorCode.START_FAILED),
        (ProcessFailure("capture_failed", "failed to start process"), ShellErrorCode.CAPTURE_FAILED),
        (ProcessFailure("sandbox_failed", "failed while reading process output"), ShellErrorCode.SANDBOX_FAILED),
        (ProcessFailure("process_failed", "sandbox helper failed"), ShellErrorCode.PROCESS_FAILED),
        (ValueError("failed to start process: boom"), ShellErrorCode.PROCESS_FAILED),
        (RuntimeError("unexpected"), ShellErrorCode.PROCESS_FAILED),
    ],
)
def test_process_errors_have_stable_codes(tmp_path: Path, error: BaseException, code: ShellErrorCode) -> None:
    services = ProcessServices(error=error)
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert result.error == (
        "shell command could not start"
        if code is ShellErrorCode.START_FAILED
        else "shell command failed while capturing its output"
        if code is ShellErrorCode.CAPTURE_FAILED
        else "shell command sandbox failed"
        if code is ShellErrorCode.SANDBOX_FAILED
        else "shell command failed before producing a result"
    )
    assert result.data is not None
    assert result.data["error"] == code.value
    assert result.data["guidance"]
    assert result.data["detail"]
    assert services.recorded_events == []


def test_artifact_failure_keeps_bounded_preview_and_reports_code(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "visible\n", "", 2), capture_error=OSError("disk full"))
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert result.error == "shell command finished but its output artifact could not be stored"
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.ARTIFACT_FAILED.value
    assert result.data["status"] == "failed"
    assert result.data["stdout_artifact"] is None
    assert result.data["stderr_artifact"] == {
        "sha256": _sha(""),
        "bytes": 0,
        "media_type": "text/plain; charset=utf-8",
    }
    assert result.data["capture_truncated"] is True
    assert result.data["detail"] == "disk full"
    assert result.output == "visible\n"
    assert services.reads == []
    event = _event(services)
    assert event["error"] == ShellErrorCode.ARTIFACT_FAILED.value
    assert event["capture_truncated"] is True


def test_stderr_artifact_failure_keeps_captured_stdout_reference(tmp_path: Path) -> None:
    services = ProcessServices(
        ProcessResult(0, "stdout\n", "stderr\n", 2),
        capture_error=OSError("disk full"),
        capture_error_stream="stderr",
    )
    result = _invoke(tmp_path, services)

    assert result.status == "error"
    assert result.data is not None
    assert result.data["error"] == ShellErrorCode.ARTIFACT_FAILED.value
    assert result.data["stdout_artifact"] == {
        "sha256": _sha("stdout\n"),
        "bytes": len("stdout\n"),
        "media_type": "text/plain; charset=utf-8",
    }
    assert result.data["stderr_artifact"] is None
    assert result.data["capture_truncated"] is True
    assert result.output == "stdout\nstderr\n"
    assert services.reads == []


def test_event_payload_is_bounded_and_command_metadata_truncated(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "ok", "", 1))
    result = _invoke(Path("/tmp"), services, "\x00" * 5000)

    assert result.status == "ok"
    event = _event(services)
    assert event["command_truncated"] is True
    assert len(str(event["command"]).encode("utf-8")) <= 4096
    assert event_payload_size(dict(event)) <= MAX_SHELL_EVENT_BYTES
    assert event_payload_size(result.as_payload()) <= MAX_SHELL_EVENT_BYTES


def test_control_heavy_preview_and_result_stay_under_the_plugin_bound(tmp_path: Path) -> None:
    services = ProcessServices(ProcessResult(0, "\x00" * (PREVIEW_BYTES + 100), "", 1))
    result = _invoke(tmp_path, services)

    assert result.status == "ok"
    assert result.data is not None and result.data["preview_truncated"] is True
    assert event_payload_size(result.as_payload()) <= MAX_SHELL_EVENT_BYTES
    assert event_payload_size(dict(_event(services))) <= MAX_SHELL_EVENT_BYTES
    assert result.data["stdout_artifact"]["bytes"] == PREVIEW_BYTES + 100


def test_clip_text_never_splits_utf8() -> None:
    text = "é" * 10
    clipped, truncated = clip_text(text, 5)

    assert truncated is True
    assert len(clipped.encode("utf-8")) <= 5
    assert clipped == "éé"
