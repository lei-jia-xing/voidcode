"""The `shell_exec` tool: one workspace command run under the core's process lease.

The lease owns the machine: it bounds each raw stream, stops the group on timeout or lease
cancellation, and stores stdout/stderr byte-identically once. This tool returns those typed
artifact references/status without decoding and re-encoding the full capture. The host projects a
text viewport; neither tool events nor clients receive another copy of a large capture.
"""

from __future__ import annotations

import codecs
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar, Final, final

from pydantic import BaseModel, ConfigDict, Field

from voidcode.capabilities.tool_errors import expected_failures, raise_tool_diagnostic
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactReference, PluginServices, ProcessFailure, ProcessResult, ProcessStream
from voidcode.sdk.tools import (
    EmptyOutput,
    OutputBounds,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from .args import NonEmptyCommand, OptionalDescription

DEFAULT_TIMEOUT_SECONDS = 120
MAX_TIMEOUT_SECONDS = 600

#: Chosen per-stream raw capture policy under the process service's 256 MiB ceiling.
SHELL_CAPTURE_BYTES: Final[int] = 128 * 1024 * 1024
_RAW_ARTIFACT_MIME = "text/plain; charset=utf-8"
_PROGRESS_CHUNK_CHARS = 12_000
#: Progress is observational. Forward every chunk up to this eager prefix, then sample at
#: a bounded rate so a slow event sink cannot backpressure the process pipe reader and
#: truncate the captured result during the host's post-exit drain.
_PROGRESS_EAGER_CHARS: Final[int] = 64 * 1024
_PROGRESS_INTERVAL_SECONDS: Final[float] = 0.25


@dataclass(frozen=True, slots=True)
class ShellExecResultBody:
    command: str
    exit_code: int | None
    stdout: ArtifactReference
    stderr: ArtifactReference
    timeout: int
    truncated: bool = False
    cwd: str | None = None
    output_limit_exceeded: bool = False
    timed_out: bool = False
    cancelled: bool = False
    reason: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout": self.stdout.as_payload(),
            "stderr": self.stderr.as_payload(),
            "timeout": self.timeout,
            "truncated": self.truncated,
        }
        if self.cwd is not None:
            payload["cwd"] = self.cwd
        if self.output_limit_exceeded:
            payload["output_limit_exceeded"] = True
        if self.timed_out:
            payload["timed_out"] = True
        if self.cancelled:
            payload.update(cancelled=True, reason=self.reason)
        return payload


_ARTIFACT_SCHEMA: Mapping[str, object] = {
    "type": "object",
    "required": ["sha256", "bytes", "media_type"],
    "properties": {
        "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "bytes": {"type": "integer", "minimum": 0},
        "media_type": {"type": "string"},
    },
    "additionalProperties": False,
}

#: Declared contract for ``ShellExecResultBody.as_payload``: the base keys are
#: always present, the rest appear only when the capture observed them.
SHELL_EXEC_RESULT_SCHEMA: Mapping[str, object] = {
    "type": "object",
    "required": ["command", "exit_code", "stdout", "stderr", "timeout", "truncated"],
    "properties": {
        "command": {"type": "string"},
        "exit_code": {"type": ["integer", "null"]},
        "stdout": _ARTIFACT_SCHEMA,
        "stderr": _ARTIFACT_SCHEMA,
        "timeout": {"type": "integer", "minimum": 1},
        "truncated": {"type": "boolean"},
        "cwd": {"type": "string"},
        "output_limit_exceeded": {"type": "boolean"},
        "timed_out": {"type": "boolean"},
        "cancelled": {"type": "boolean"},
        "reason": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


class ShellExecArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    timeout: int = Field(default=DEFAULT_TIMEOUT_SECONDS, ge=1, le=MAX_TIMEOUT_SECONDS, description="Timeout in seconds (max 600).")
    command: NonEmptyCommand = Field(description="Shell command to execute in the workspace.")
    description: OptionalDescription = Field(default=None, description="Human-readable description of the command.")


def shell_argv(command: str) -> list[str]:
    """The shell wrapper the lease spawns directly; the lease never interprets a command string."""
    if os.name == "nt":
        return ["cmd.exe", "/c", command]
    return ["/bin/sh", "-c", command]


def _raw_reference(result: ProcessResult, stream: ProcessStream) -> ArtifactReference:
    capture = next(entry for entry in result.raw if entry.stream == stream)
    if capture.artifact is None:
        raise_tool_diagnostic(
            message=f"shell_exec failed while capturing raw {stream}: {capture.capture_error}",
            error_kind="tool_execution_error",
            reason="process_capture_failed",
            retry_guidance="The command may have run; inspect the workspace before retrying with a narrower command.",
            details={"stream": stream, "error": capture.capture_error},
        )
    reference = capture.artifact
    return ArtifactReference(sha256=reference.sha256, bytes=reference.bytes, media_type=_RAW_ARTIFACT_MIME)


def _progress_sink(context: ToolContext) -> Callable[[ProcessStream, bytes], None] | None:
    """Forward bounded, rate-limited observational chunks to the context's progress sink.

    The lease swallows sink failures, so a broken sink never changes the command result. The
    rate limit is equally load-bearing: the callback runs on the pipe reader thread, and a slow
    event commit must not stop that reader before the host's post-exit drain finishes. Dropped
    progress is observational only; the complete captured stream is unaffected.
    """
    emit = context.emit_tool_progress
    if emit is None:
        return None
    run_id = context.run_id
    invocation_id = context.invocation_id
    decoders: dict[ProcessStream, codecs.IncrementalDecoder] = {
        "stdout": codecs.getincrementaldecoder("utf-8")(errors="replace"),
        "stderr": codecs.getincrementaldecoder("utf-8")(errors="replace"),
    }
    last_emit: dict[ProcessStream, float] = {"stdout": float("-inf"), "stderr": float("-inf")}
    seen_chars: dict[ProcessStream, int] = {"stdout": 0, "stderr": 0}

    def on_output(stream_name: ProcessStream, chunk: bytes) -> None:
        text = decoders[stream_name].decode(chunk).replace("\r\n", "\n")
        seen_chars[stream_name] += len(text)
        now = time.monotonic()
        if seen_chars[stream_name] > _PROGRESS_EAGER_CHARS and now - last_emit[stream_name] < _PROGRESS_INTERVAL_SECONDS:
            return
        last_emit[stream_name] = now
        for start in range(0, len(text), _PROGRESS_CHUNK_CHARS):
            payload: dict[str, object] = {"stream": stream_name, "text": text[start : start + _PROGRESS_CHUNK_CHARS]}
            if run_id:
                payload["run_id"] = run_id
            if invocation_id:
                payload["invocation_id"] = invocation_id
            emit(payload)

    return on_output


@final
class ShellExecTool:
    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="shell_exec",
        icon=Icon(glyph="⌁"),
        description="Execute a command inside the current workspace.",
        input_schema=ShellExecArgs.model_json_schema(),
        effects=frozenset({ToolEffect.EXECUTE}),
        output_schema=SHELL_EXEC_RESULT_SCHEMA,
    )

    @expected_failures
    def invoke(self, call: ToolCall, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace = context.require_workspace()
        args = ShellExecArgs.model_validate(dict(call.arguments))
        command_text = args.command
        workspace_root = Path(workspace).resolve()
        if not workspace_root.is_dir():
            raise_tool_diagnostic(
                message=f"shell_exec workspace is not an existing directory: {workspace_root}",
                error_kind="tool_environment_error",
                reason="invalid_workspace",
                retry_guidance="Retry from an existing workspace directory.",
            )
        timeout_seconds = args.timeout

        try:
            result = services.run_process(
                shell_argv(command_text),
                cwd=workspace_root,
                timeout_seconds=float(timeout_seconds),
                max_output_bytes=SHELL_CAPTURE_BYTES,
                on_output=_progress_sink(context),
                raw_capture=True,
                raw_media_type=_RAW_ARTIFACT_MIME,
            )
        except ProcessFailure as exc:
            failure = str(exc)
            if exc.kind == "capture_failed":
                raise_tool_diagnostic(
                    message=f"shell_exec failed while capturing process output: {exc}",
                    error_kind="tool_execution_error",
                    reason="process_capture_failed",
                    retry_guidance="The command may have run; inspect the workspace before retrying with a narrower command.",
                    details={"error": failure},
                )
            if exc.kind == "sandbox_failed":
                raise_tool_diagnostic(
                    message=f"shell_exec sandbox helper failed after the command ran: {exc}",
                    error_kind="tool_execution_error",
                    reason="sandbox_helper_failed",
                    retry_guidance="The command may have run; inspect the workspace before retrying.",
                    details={"error": failure},
                )
            raise_tool_diagnostic(
                message=f"shell_exec could not start the command: {exc}",
                error_kind="tool_execution_error",
                reason="process_start_failed",
                retry_guidance="Check the command and workspace permissions, then retry.",
                details={"error": failure},
            )
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"shell_exec could not start the command: {exc}",
                error_kind="tool_execution_error",
                reason="process_start_failed",
                retry_guidance="Check the command and workspace permissions, then retry.",
                details={"error": str(exc)},
            )
        stdout = _raw_reference(result, "stdout")
        stderr = _raw_reference(result, "stderr")
        output_limit_exceeded = result.truncated
        primary = stderr if result.exit_code != 0 and stderr.bytes else stdout
        output = f"Captured raw stdout: {stdout.uri}; stderr: {stderr.uri}. Read the referenced captured bytes for full output."
        body = ShellExecResultBody(
            command=command_text,
            cwd=str(workspace_root),
            exit_code=result.exit_code,
            stdout=stdout,
            stderr=stderr,
            timeout=timeout_seconds,
            truncated=output_limit_exceeded,
            output_limit_exceeded=output_limit_exceeded,
        )
        bounds = OutputBounds(truncated=output_limit_exceeded, reference=primary)
        partial_bounds = replace(bounds, partial=True)

        if result.timed_out:
            # The host reports timeout separately from a natural child exit code.
            stopped_body = replace(body, timed_out=True)
            return ToolFailure(
                tool_name=self.definition.name,
                error=f"shell_exec command timed out after {timeout_seconds}s",
                output=EmptyOutput(presentation=output, bounds=partial_bounds),
                body=stopped_body,
                timeout_seconds=timeout_seconds,
            )

        if result.cancelled:
            reason = context.abort_signal.reason if context.abort_signal is not None else None
            content = "User aborted the command."
            return ToolFailure(
                tool_name=self.definition.name,
                error=content,
                output=EmptyOutput(presentation=f"{content}\n\n{output}", bounds=partial_bounds),
                body=replace(body, cancelled=True, reason=reason),
                timeout_seconds=timeout_seconds,
            )

        if output_limit_exceeded:
            return ToolFailure(
                tool_name=self.definition.name,
                error="shell_exec output exceeded the 128 MiB capture limit; partial output is attached.",
                output=EmptyOutput(presentation=output, bounds=bounds),
                body=body,
            )
        if result.exit_code != 0:
            return ToolFailure(
                tool_name=self.definition.name,
                error=f"Command exited with code {result.exit_code}; captured stderr: {stderr.uri}.",
                output=EmptyOutput(presentation=output, bounds=bounds),
                body=body,
            )
        return ToolSuccess(
            tool_name=self.definition.name,
            output=EmptyOutput(presentation=output, bounds=bounds),
            body=body,
        )
