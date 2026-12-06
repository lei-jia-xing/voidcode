"""Model-visible text and failure shapes for background processes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import EvictedJob
from voidcode.sdk.tools import TextOutput, ToolDiagnostics, ToolFailure

from . import background_limits as _limits
from .background_models import BackgroundProcessExternalBody, BackgroundProcessRow, _StreamName
from .background_state import _ProcessRecord

_EXTERNAL_MESSAGE = (
    "background process {process_id} is externally managed: this host does not supervise it "
    "(it is not a retained job; it may have survived a host restart or been evicted after exit), so its logs, stdin, and "
    "process group are unavailable to this session"
)
_UNKNOWN_MESSAGE = "unknown background process: {process_id}"
_STOP_MESSAGE = "could not confirm background process {process_id} stopped; process group remains or termination is unconfirmed"
_PARTIAL_WRITE_MESSAGE = "process stdin accepted only part of the input"


def _start_guidance(process_id: str) -> str:
    resource_uri = f"proc://{process_id}"
    return (
        f"Read {resource_uri} for status and stdout, or {resource_uri}/stderr for stderr; "
        "use background_process with op=wait (timeout_seconds 1-30) to await exit, "
        "op=logs to page output, op=send for stdin, or op=stop to terminate the process group."
    )


def _logs_guidance(*, running: bool, next_offsets: Mapping[_StreamName, int], capped: Sequence[tuple[_StreamName, int]], process_id: str) -> str:
    parts = ["This is a bounded page from the current log snapshot." if running else "This is a bounded page from the final log snapshot."]
    if next_offsets:
        parts.append("Continue with the next offset(s) shown above.")
    for stream, bytes_scanned in capped:
        suffix = "/stderr" if stream == "stderr" else ""
        parts.append(
            f"Only the first {bytes_scanned} bytes of {stream} were scanned; "
            f"continue from proc://{process_id}{suffix} at byte_offset={bytes_scanned}."
        )
    return " ".join(parts)


def _clamp_log_line(line: str) -> tuple[str, bool]:
    """One model-visible line: capped in characters, ending preserved, clipping disclosed."""
    ending = "\n" if line.endswith("\n") else ""
    body = line[:-1] if ending else line
    if len(body) <= _limits._LOG_LINE_CHARS:
        return line, False
    return f"{body[: _limits._LOG_LINE_CHARS]}{_limits._LOG_LINE_SUFFIX}{ending}", True


def _ps_line(row: BackgroundProcessRow) -> str:
    line = f"- {row.process_id} (proc://{row.process_id}): {row.state}"
    if row.exit_code is not None:
        line += f", exit code {row.exit_code}"
    line += f"; description={row.description!r}; command={row.command!r}"
    if row.tail_preview:
        compact = " ".join(row.tail_preview.splitlines())[:160]
        line += f"; tail={compact!r}"
    return line


def _is_aborted(context: ToolContext) -> bool:
    return context.abort_signal is not None and context.abort_signal.cancelled


def _write_message(written: int, *, requested: int, process_id: str) -> str:
    return f"Wrote {written} of {requested} UTF-8 bytes to background process {process_id}."


def _external_failure(
    *,
    tool_name: str,
    process_id: str,
    record: _ProcessRecord,
    evicted: EvictedJob | None = None,
    restart_orphan: bool = False,
) -> ToolFailure[BackgroundProcessExternalBody]:
    if evicted is not None:
        tail_note = f"; tail preview: {evicted.tail_preview!r}" if evicted.tail_preview else ""
        message = (
            f"background process {process_id} was evicted after exit (exit_code={evicted.exit_code}, evicted_at={evicted.evicted_at}){tail_note}"
        )
        return ToolFailure(
            tool_name=tool_name,
            error=message,
            output=TextOutput(message),
            body=BackgroundProcessExternalBody(
                process_id=process_id,
                pid=evicted.pid,
                start_time=evicted.start_time,
                command=record.command,
                description=record.description,
                stdout_path=evicted.stdout_path,
                stderr_path=evicted.stderr_path,
                state="evicted",
                reason=message,
                evicted_job=evicted.as_payload(),
            ),
            diagnostics=ToolDiagnostics(
                kind="tool_execution_error",
                summary=message,
                details={"reason": "process_not_supervised", "process_id": process_id, "evicted": True},
                guidance="This job finished earlier and left live retention; start a new process if needed.",
            ),
        )
    if restart_orphan:
        message = (
            _EXTERNAL_MESSAGE.format(process_id=process_id)
            + " [VOIDCODE_SESSION_EXEC restart orphan detected still running at original pid/start_time]"
        )
        return ToolFailure(
            tool_name=tool_name,
            error=message,
            output=TextOutput(message),
            body=BackgroundProcessExternalBody(
                process_id=process_id,
                pid=record.pid,
                start_time=record.start_time,
                command=record.command,
                description=record.description,
                stdout_path=record.stdout_path,
                stderr_path=record.stderr_path,
                state="orphan (post-restart)",
                reason=message,
                restart_orphan=True,
            ),
            diagnostics=ToolDiagnostics(
                kind="tool_execution_error",
                summary=message,
                details={"reason": "process_not_supervised", "process_id": process_id, "restart_orphan": True},
                guidance="This VOIDCODE_SESSION_EXEC process survived a host restart; its pipes are no longer attached to this Core.",
            ),
        )
    message = _EXTERNAL_MESSAGE.format(process_id=process_id)
    return ToolFailure(
        tool_name=tool_name,
        error=message,
        output=TextOutput(message),
        body=BackgroundProcessExternalBody(
            process_id=process_id,
            pid=record.pid,
            start_time=record.start_time,
            command=record.command,
            description=record.description,
            stdout_path=record.stdout_path,
            stderr_path=record.stderr_path,
            reason=message,
        ),
        diagnostics=ToolDiagnostics(
            kind="tool_execution_error",
            summary=message,
            details={"reason": "process_not_supervised", "process_id": process_id},
            guidance="This identity survived a host restart; its logs and control are unavailable. Start a new process if needed.",
        ),
    )
