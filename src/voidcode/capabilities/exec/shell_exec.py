"""The `shell_exec` tool: one workspace command under core process supervision.

The command runs as a supervised process whose stdout/stderr spool is drained
incrementally and spilled byte-identically to artifacts once. Timeout or user
steering either promotes the still-running process to ``proc://<id>`` in the
background (``auto_background``) or terminates it and reports the partial
capture — one execution path, two dispositions. Neither tool events nor
clients receive another copy of a large capture; the host projects a viewport.
"""

from __future__ import annotations

import codecs
import os
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar, Final, Literal, NoReturn, Protocol, final
from uuid import uuid4

from pydantic import Field

from voidcode.capabilities.tool_errors import expected_failures, raise_tool_diagnostic
from voidcode.sdk import ui
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import (
    ArtifactReference,
    ArtifactServices,
    PluginServices,
    ProcessFailure,
    ProcessHandle,
    ProcessServices,
    ProcessStream,
    StateServices,
)
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    EmptyOutput,
    OutputBounds,
    PydanticTool,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)
from voidcode.sdk.ui import HighlightGroup, UiViewData

from .args import NonEmptyCommand, OptionalDescription
from .background_state import _identity_record, _read_records, _write_records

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
_SECONDARY_STREAM_TAIL_BYTES: Final[int] = 2 * 1024


@dataclass(frozen=True, slots=True)
class ShellExecResultBody:
    command: str
    exit_code: int | None
    stdout: ArtifactReference | None
    stderr: ArtifactReference | None
    timeout: int
    truncated: bool = False
    cwd: str | None = None
    output_limit_exceeded: bool = False
    timed_out: bool = False
    cancelled: bool = False
    reason: str | None = None
    backgrounded: bool = False
    process_id: str | None = None
    resource_uri: str | None = None
    background_reason: Literal["timeout", "steering"] | None = None
    duration_ms: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "command": self.command,
            "exit_code": self.exit_code,
            "timeout": self.timeout,
            "truncated": self.truncated,
        }
        if self.stdout is not None:
            payload["stdout"] = self.stdout.as_payload()
        if self.stderr is not None:
            payload["stderr"] = self.stderr.as_payload()
        if self.cwd is not None:
            payload["cwd"] = self.cwd
        if self.output_limit_exceeded:
            payload["output_limit_exceeded"] = True
        if self.timed_out:
            payload["timed_out"] = True
        if self.cancelled:
            payload.update(cancelled=True, reason=self.reason)
        if self.backgrounded:
            payload["backgrounded"] = True
            payload["process_id"] = self.process_id
            payload["resource_uri"] = self.resource_uri
            payload["background_reason"] = self.background_reason
        if self.duration_ms is not None:
            payload["duration_ms"] = self.duration_ms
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
        "backgrounded": {"type": "boolean"},
        "process_id": {"type": ["string", "null"]},
        "resource_uri": {"type": ["string", "null"]},
        "background_reason": {"type": ["string", "null"], "enum": ["timeout", "steering", None]},
        "duration_ms": {"type": ["integer", "null"], "minimum": 0},
    },
    "additionalProperties": False,
}


def _format_duration_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    secs = ms // 1000
    mins, rem = divmod(secs, 60)
    return f"{mins}m{rem:02d}s"


def _format_byte_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KiB"
    return f"{num / (1024 * 1024):.1f} MiB"


def build_shell_exec_display(body: ShellExecResultBody, preview: str = "") -> UiViewData:
    """Build a compact declarative status badge for one foreground ``shell_exec`` result."""
    if body.cancelled:
        badge_text, badge_highlight, badge_bold = "interrupted", "dim", False
    elif body.timed_out:
        badge_text, badge_highlight, badge_bold = "timed out", "error", True
    elif body.exit_code == 0:
        badge_text, badge_highlight, badge_bold = "exit 0", "success", True
    elif type(body.exit_code) is int:
        badge_text, badge_highlight, badge_bold = f"exit {body.exit_code}", "error", True
    else:
        badge_text, badge_highlight, badge_bold = "failed", "error", True

    meta_parts: list[str] = []
    if body.duration_ms is not None and body.duration_ms >= 0:
        meta_parts.append(_format_duration_ms(body.duration_ms))
    stdout_bytes = body.stdout.bytes if body.stdout is not None else None
    stderr_bytes = body.stderr.bytes if body.stderr is not None else None
    stream_bits: list[str] = []
    if stdout_bytes is not None and stdout_bytes > 0:
        stream_bits.append(f"stdout {_format_byte_size(stdout_bytes)}")
    if stderr_bytes is not None and stderr_bytes > 0:
        stream_bits.append(f"stderr {_format_byte_size(stderr_bytes)}")
    if stream_bits:
        meta_parts.extend(stream_bits)
    elif stdout_bytes == 0 and stderr_bytes == 0:
        meta_parts.append("empty")
    if body.output_limit_exceeded:
        meta_parts.append("truncated")

    rail_highlight: HighlightGroup = "accent" if body.exit_code == 0 and not body.cancelled else "dim"
    badge_hl: HighlightGroup = badge_highlight
    spans = [
        ui.span("▎ ", highlight=rail_highlight),
        ui.span(badge_text, highlight=badge_hl, bold=badge_bold or None),
    ]
    if meta_parts:
        spans.append(ui.span(" · " + " · ".join(meta_parts), highlight="dim"))
    status = ui.text(*spans)
    return UiViewData(root=ui.col(status, ui.text(preview, wrap="ellipsis")) if preview else status)


class _ShellExecServices(ProcessServices, StateServices, ArtifactServices, Protocol):
    """The services slice shell_exec actually uses; the runtime composes the full union."""


def _process_failure_diagnostic(failure: ProcessFailure) -> NoReturn:
    """Map one typed host process failure onto its shell_exec diagnostic (kind only)."""
    if failure.kind == "capture_failed":
        raise_tool_diagnostic(
            message=f"shell_exec failed while capturing process output: {failure}",
            error_kind="tool_execution_error",
            reason="process_capture_failed",
            retry_guidance="The command may have run; inspect the workspace before retrying with a narrower command.",
            details={"error": str(failure)},
        )
    if failure.kind == "sandbox_failed":
        raise_tool_diagnostic(
            message=f"shell_exec sandbox helper failed after the command ran: {failure}",
            error_kind="tool_execution_error",
            reason="sandbox_helper_failed",
            retry_guidance="The command may have run; inspect the workspace before retrying.",
            details={"error": str(failure)},
        )
    raise_tool_diagnostic(
        message=f"shell_exec could not start the command: {failure}",
        error_kind="tool_execution_error",
        reason="process_start_failed",
        retry_guidance="Check the command and workspace permissions, then retry.",
        details={"error": str(failure)},
    )


class ShellExecArgs(Arguments):
    timeout: int = Field(default=DEFAULT_TIMEOUT_SECONDS, ge=1, le=MAX_TIMEOUT_SECONDS, description="Timeout in seconds (max 600).")
    command: NonEmptyCommand = Field(description="Shell command to execute in the workspace.")
    description: OptionalDescription = Field(default=None, description="Human-readable description of the command.")
    auto_background: bool = Field(
        default=True,
        description=(
            "On timeout or steering cancellation, move the running command to proc://<id>; when false, terminate it and report the partial capture."
        ),
    )


def shell_argv(command: str) -> list[str]:
    """The shell wrapper the lease spawns directly; the lease never interprets a command string."""
    if sys.platform == "win32" or os.name == "nt":
        return [os.environ.get("COMSPEC") or "cmd.exe", "/c", command]
    return ["/bin/sh", "-c", command]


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
class ShellExecTool(PydanticTool[ShellExecArgs]):
    args_model = ShellExecArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="shell_exec",
        icon=Icon(glyph="⌁"),
        description="Execute a command inside the current workspace.",
        effects=frozenset({ToolEffect.EXECUTE}),
        output_schema=SHELL_EXEC_RESULT_SCHEMA,
    )

    def __init__(self, *, allow_auto_background: bool = True) -> None:
        self._allow_auto_background = allow_auto_background

    @expected_failures
    def invoke_args(self, args: ShellExecArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace = context.require_workspace()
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

        return self._run_supervised_foreground(
            command_text=command_text,
            description=args.description or "",
            workspace_root=workspace_root,
            timeout_seconds=timeout_seconds,
            auto_background=args.auto_background and self._allow_auto_background,
            context=context,
            services=services,
        )

    def _run_supervised_foreground(
        self,
        *,
        command_text: str,
        description: str,
        workspace_root: Path,
        timeout_seconds: int,
        auto_background: bool,
        context: ToolContext,
        services: _ShellExecServices,
    ) -> ToolResult:
        """The one execution path: supervised spawn, incremental drain, artifact spill.

        Timeout/steering disposition differs only at the end: promote to
        ``proc://<id>`` when ``auto_background``, else terminate the group and
        report the partial capture as a timed-out/cancelled failure.
        """
        process_id = f"proc-{uuid4().hex}"
        started_at = time.monotonic()
        try:
            handle = services.spawn_process(
                shell_argv(command_text),
                cwd=workspace_root,
                stdin=False,
                process_id=process_id,
            )
        except ProcessFailure as exc:
            _process_failure_diagnostic(exc)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"shell_exec could not start the command: {exc}",
                error_kind="tool_execution_error",
                reason="process_start_failed",
                retry_guidance="Check the command and workspace permissions, then retry.",
                details={"error": str(exc)},
            )

        offsets: dict[ProcessStream, int] = {"stdout": 0, "stderr": 0}
        captured: dict[ProcessStream, list[bytes]] = {"stdout": [], "stderr": []}
        byte_counts: dict[ProcessStream, int] = {"stdout": 0, "stderr": 0}
        truncated = False
        sink = _progress_sink(context)

        def _drain_stream(stream: ProcessStream) -> None:
            nonlocal truncated
            while True:
                page = services.read_process_output(process_id, stream=stream, offset=offsets[stream], limit=65536)
                if page.data:
                    offsets[stream] += len(page.data)
                    if sink is not None:
                        sink(stream, page.data)
                    remaining_cap = SHELL_CAPTURE_BYTES - byte_counts[stream]
                    if remaining_cap > 0:
                        kept = page.data[:remaining_cap]
                        captured[stream].append(kept)
                        byte_counts[stream] += len(kept)
                        if len(kept) < len(page.data):
                            truncated = True
                    else:
                        truncated = True
                if page.eof or not page.data:
                    break

        def _drain_all() -> None:
            _drain_stream("stdout")
            _drain_stream("stderr")

        deadline = time.monotonic() + float(timeout_seconds)
        poll_delay = 0.005
        current: ProcessHandle = handle
        timed_out = False
        cancelled = False

        try:
            while True:
                _drain_all()
                current = next((item for item in services.list_processes() if item.process_id == process_id), current)
                if not current.running:
                    break
                if context.abort_signal is not None and context.abort_signal.cancelled:
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                time.sleep(min(poll_delay, remaining))
                poll_delay = min(0.05, poll_delay * 2.0)

            _drain_all()
        except ProcessFailure as exc:
            _process_failure_diagnostic(exc)
        stdout: ArtifactReference | None = None
        stderr: ArtifactReference | None = None
        try:
            stdout = services.spill_artifact_stream(iter(captured["stdout"]), media_type=_RAW_ARTIFACT_MIME)
            stderr = services.spill_artifact_stream(iter(captured["stderr"]), media_type=_RAW_ARTIFACT_MIME)
        except ProcessFailure as exc:
            _process_failure_diagnostic(exc)
        except CancelledError:
            if not cancelled:
                raise
        primary = stderr if (stderr is not None and current.exit_code not in (None, 0) and stderr.bytes) else stdout
        bounds = OutputBounds(truncated=truncated, reference=primary)
        partial_bounds = replace(bounds, partial=True)

        if (timed_out or cancelled) and not auto_background:
            # Terminate the group ourselves, drain the final spool pages, and
            # report the partial capture — the sync path's old result shape.
            confirmed = services.cancel_process(process_id, reason="shell_exec timeout" if timed_out else "owner cancellation")
            try:
                _drain_all()
                current = next((item for item in services.list_processes() if item.process_id == process_id), current)
            except ProcessFailure as exc:
                _process_failure_diagnostic(exc)
            duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
            refs_text = (
                f"Captured raw stdout: {stdout.uri if stdout is not None else '<unavailable>'}; "
                f"stderr: {stderr.uri if stderr is not None else '<unavailable>'}. "
                "Read the referenced captured bytes for full output."
            )
            if timed_out:
                stopped_body = ShellExecResultBody(
                    command=command_text,
                    cwd=str(workspace_root),
                    exit_code=current.exit_code,
                    stdout=stdout,
                    stderr=stderr,
                    timeout=timeout_seconds,
                    truncated=truncated,
                    output_limit_exceeded=truncated,
                    timed_out=True,
                    duration_ms=duration_ms,
                )
                return ToolFailure(
                    tool_name=self.definition.name,
                    error=f"shell_exec command timed out after {timeout_seconds}s",
                    output=EmptyOutput(presentation=refs_text, bounds=partial_bounds),
                    body=stopped_body,
                    timeout_seconds=timeout_seconds,
                    display=build_shell_exec_display(stopped_body),
                )
            reason = context.abort_signal.reason if context.abort_signal is not None else None
            stopped_body = ShellExecResultBody(
                command=command_text,
                cwd=str(workspace_root),
                exit_code=current.exit_code,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout_seconds,
                truncated=truncated,
                output_limit_exceeded=truncated,
                cancelled=True,
                reason=reason,
                duration_ms=duration_ms,
            )
            return ToolFailure(
                tool_name=self.definition.name,
                error="User aborted the command.",
                output=EmptyOutput(presentation=f"User aborted the command.\n\n{refs_text}", bounds=partial_bounds),
                body=stopped_body,
                execution=CONFIRMED_CANCELLED_STOP if confirmed else None,
                timeout_seconds=timeout_seconds,
                display=build_shell_exec_display(stopped_body),
            )

        if not timed_out and not cancelled:
            assert stdout is not None and stderr is not None
            duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
            output = f"Captured raw stdout: {stdout.uri}; stderr: {stderr.uri}. Read the referenced captured bytes for full output."
            body = ShellExecResultBody(
                command=command_text,
                cwd=str(workspace_root),
                exit_code=current.exit_code,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout_seconds,
                truncated=truncated,
                output_limit_exceeded=truncated,
                duration_ms=duration_ms,
            )
            preview = ""
            if current.exit_code == 0 and not truncated:
                for name, stream in (("stdout", stdout), ("stderr", stderr)):
                    if stream.bytes:
                        tail = _format_stream_tail(captured[name], max_bytes=240)
                        if tail and "\x00" not in tail:
                            lines = tail.splitlines()
                            prefix = "… " if stream.bytes > 240 or len(lines) > 2 else ""
                            preview += f"{name}: {prefix}" + "\n".join(lines[-2:]) + "\n"
            badge = build_shell_exec_display(body, preview.rstrip())
            if truncated:
                return ToolFailure(
                    tool_name=self.definition.name,
                    error="shell_exec output exceeded the 128 MiB capture limit; partial output is attached.",
                    output=EmptyOutput(presentation=output, bounds=bounds),
                    body=body,
                    display=badge,
                )
            if current.exit_code != 0:
                if primary is stderr and stdout.bytes:
                    stdout_tail = _format_stream_tail(captured["stdout"], max_bytes=_SECONDARY_STREAM_TAIL_BYTES)
                    if stdout_tail:
                        output = f"{output}\n[stdout]\n{stdout_tail}"
                elif primary is stdout and stderr.bytes:
                    stderr_tail = _format_stream_tail(captured["stderr"], max_bytes=_SECONDARY_STREAM_TAIL_BYTES)
                    if stderr_tail:
                        output = f"{output}\n[stderr]\n{stderr_tail}"
                preview = _format_tail_preview(captured["stdout"], captured["stderr"])
                err_msg = f"Command exited with code {current.exit_code}; captured stderr: {stderr.uri}."
                if preview:
                    err_msg = f"{err_msg}\n{preview}"
                return ToolFailure(
                    tool_name=self.definition.name,
                    error=err_msg,
                    output=EmptyOutput(presentation=output, bounds=bounds),
                    body=body,
                    display=badge,
                )
            if stderr.bytes:
                stderr_tail = _format_stream_tail(captured["stderr"], max_bytes=_SECONDARY_STREAM_TAIL_BYTES)
                if stderr_tail:
                    output = f"{output}\n[stderr]\n{stderr_tail}"
            return ToolSuccess(
                tool_name=self.definition.name,
                output=EmptyOutput(presentation=output, bounds=bounds),
                body=body,
                display=badge,
            )

        # Smooth background transition: register identity and keep group alive under Core ProcessHost.
        records, version = _read_records(services)
        records[process_id] = _identity_record(
            handle=current,
            command=command_text,
            description=description,
            origin_session_id=context.session_id,
        )
        _write_records(services, records, version)

        resource_uri = f"proc://{process_id}"
        prefix_preview = _format_prefix_preview(captured["stdout"], captured["stderr"])
        reason_label: Literal["timeout", "steering"] = "steering" if cancelled else "timeout"
        headline = (
            f"shell_exec moved running command to background {resource_uri} after steering."
            if cancelled
            else f"shell_exec exceeded {timeout_seconds}s timeout and continued in background as {resource_uri}."
        )
        presentation_lines = [headline]
        if stdout is not None and stderr is not None:
            presentation_lines.append(f"Prefix stdout: {stdout.uri}; prefix stderr: {stderr.uri}.")
        presentation_lines.append(f"Use wait(process_ids=[{process_id!r}]) or read {resource_uri} / background_process logs/stop.")
        if prefix_preview:
            presentation_lines.append(f"Captured prefix preview:\n{prefix_preview}")
        presentation = "\n".join(presentation_lines)
        bg_body = ShellExecResultBody(
            command=command_text,
            cwd=str(workspace_root),
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            timeout=timeout_seconds,
            truncated=truncated,
            cancelled=cancelled,
            reason=(context.abort_signal.reason if cancelled and context.abort_signal is not None else None),
            backgrounded=True,
            process_id=process_id,
            resource_uri=resource_uri,
            background_reason=reason_label,
            duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
        )
        if cancelled:
            return ToolFailure(
                tool_name=self.definition.name,
                error=headline,
                output=EmptyOutput(presentation=presentation, bounds=partial_bounds),
                body=bg_body,
                execution=CONFIRMED_CANCELLED_STOP,
                timeout_seconds=timeout_seconds,
            )
        return ToolSuccess(
            tool_name=self.definition.name,
            output=EmptyOutput(presentation=presentation, bounds=partial_bounds),
            body=bg_body,
        )


def _format_stream_tail(chunks: list[bytes], *, max_bytes: int) -> str:
    total = 0
    kept: list[bytes] = []
    for chunk in reversed(chunks):
        room = max_bytes - total
        if room <= 0:
            break
        slice_bytes = chunk[-room:]
        kept.append(slice_bytes)
        total += len(slice_bytes)
    if not kept:
        return ""
    kept.reverse()
    return b"".join(kept).decode("utf-8", errors="replace").strip()


def _format_tail_preview(stdout_chunks: list[bytes], stderr_chunks: list[bytes], *, max_bytes: int = 1024) -> str:
    parts: list[str] = []
    for label, chunks in (("stdout", stdout_chunks), ("stderr", stderr_chunks)):
        text = _format_stream_tail(chunks, max_bytes=max_bytes)
        if text:
            parts.append(f"[{label} tail] {text}")
    return "\n".join(parts)


def _format_prefix_preview(stdout_chunks: list[bytes], stderr_chunks: list[bytes], *, max_bytes: int = 1024) -> str:
    parts: list[str] = []
    for label, chunks in (("stdout", stdout_chunks), ("stderr", stderr_chunks)):
        total = 0
        kept: list[bytes] = []
        for chunk in chunks:
            room = max_bytes - total
            if room <= 0:
                break
            slice_bytes = chunk[:room]
            kept.append(slice_bytes)
            total += len(slice_bytes)
        if kept:
            text = b"".join(kept).decode("utf-8", errors="replace").strip()
            if text:
                parts.append(f"[{label}] {text}")
    return "\n".join(parts)
