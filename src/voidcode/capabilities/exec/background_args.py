"""Pydantic operation arguments for `background_process`."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from voidcode.sdk.arguments import Arguments

from .args import NonEmptyCommand, NonEmptyProcessId, OptionalDescription
from .background_limits import MAX_SEND_BYTES

type BackgroundOp = Literal["start", "ps", "wait", "logs", "send", "stop"]

_OP_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "start": frozenset({"command", "description", "ready_pattern", "ready_timeout", "notify_pattern"}),
    "ps": frozenset(),
    "wait": frozenset({"process_id", "timeout_seconds"}),
    "logs": frozenset({"process_id", "stream", "offset", "limit"}),
    "send": frozenset({"process_id", "input", "newline"}),
    "stop": frozenset({"process_id"}),
}


class _StrictArgs(Arguments):
    pass


class _StartArgs(_StrictArgs):
    op: Literal["start"] = Field(description="Start a supervised process that outlives this call.")
    command: NonEmptyCommand = Field(description="Shell command to run in the workspace for the lifetime of the process.")
    description: OptionalDescription = Field(default=None, description="Human-readable description of the process, persisted with its identity.")
    ready_pattern: str | None = Field(
        default=None, min_length=1, max_length=512, description="Text to wait for in the process output before returning."
    )
    ready_timeout: int = Field(default=10, ge=1, le=30, description="Seconds to wait for ready_pattern (1-30, default 10).")
    notify_pattern: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="Optional continuous line regex pattern; matching output lines surface automatically during turns and wait.",
    )

    @field_validator("notify_pattern", mode="after")
    @classmethod
    def _validate_notify_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"notify_pattern must be a valid regex pattern: {exc}") from exc
        return value


class _PsArgs(_StrictArgs):
    op: Literal["ps"] = Field(description="List the processes of this workspace and session.")


class _ProcessIdArgs(_StrictArgs):
    process_id: NonEmptyProcessId = Field(description="Process id returned by op=start.")


class _WaitArgs(_ProcessIdArgs):
    op: Literal["wait"] = Field(description="Wait for a supervised process to exit without stopping it.")
    timeout_seconds: int = Field(ge=1, le=30, description="Maximum seconds to wait for exit (1-30).")


class _LogsArgs(_ProcessIdArgs):
    op: Literal["logs"] = Field(description="Read a bounded, line-paged window of a process's output.")
    stream: Literal["stdout", "stderr", "both"] = Field(default="both", description="Which output stream to read.")
    offset: int = Field(default=0, ge=0, description="Number of leading lines to skip; page from next_offset to read on.")
    limit: int = Field(default=500, ge=1, le=500, description="Maximum lines to return (1-500).")


class _SendArgs(_ProcessIdArgs):
    op: Literal["send"] = Field(description="Write to a process's standard input.")
    input: str = Field(min_length=1, max_length=MAX_SEND_BYTES, description="Text written to the process's standard input.")
    newline: bool = Field(default=True, description="Append a newline to input (default true).")


class _StopArgs(_ProcessIdArgs):
    op: Literal["stop"] = Field(description="Stop a process and its whole process group.")


_ProcessArgs = Annotated[_StartArgs | _PsArgs | _WaitArgs | _LogsArgs | _SendArgs | _StopArgs, Field(discriminator="op")]
_ARGS_ADAPTER = TypeAdapter(_ProcessArgs)


class BackgroundProcessArgs(Arguments):
    """Flat strict-mode wire arguments validated per-operation into narrowed dataclasses/models."""

    op: BackgroundOp = Field(description="Operation: start, ps, wait, logs, send, or stop.")
    command: str | None = Field(default=None, description="Shell command for op=start (null for other ops).")
    description: str | None = Field(default=None, description="Optional label for op=start.")
    ready_pattern: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="Optional startup output match text for op=start.",
    )
    ready_timeout: int | None = Field(default=None, ge=1, le=30, description="Seconds to wait for ready_pattern in op=start (1-30, default 10).")
    notify_pattern: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="Optional continuous line regex pattern for op=start.",
    )
    process_id: str | None = Field(default=None, description="Process id for wait/logs/send/stop (null for start/ps).")
    timeout_seconds: int | None = Field(default=None, ge=1, le=30, description="Required seconds to wait for op=wait (1-30).")
    stream: Literal["stdout", "stderr", "both"] | None = Field(
        default=None, description="Stream for op=logs: stdout, stderr, or both (default both)."
    )
    offset: int | None = Field(default=None, ge=0, description="0-based leading lines to skip for op=logs (default 0).")
    limit: int | None = Field(default=None, ge=1, le=500, description="Maximum lines for op=logs (1-500, default 500).")
    input: str | None = Field(default=None, min_length=1, max_length=MAX_SEND_BYTES, description="Stdin text required for op=send.")
    newline: bool | None = Field(default=None, description="Append newline in op=send (default true).")

    @model_validator(mode="after")
    def _validate_operation(self) -> BackgroundProcessArgs:
        self.to_operation_args()
        return self

    def to_operation_args(self) -> _StartArgs | _PsArgs | _WaitArgs | _LogsArgs | _SendArgs | _StopArgs:
        allowed = _OP_ALLOWED_FIELDS[self.op]
        payload: dict[str, object] = {"op": self.op}
        for name in type(self).model_fields:
            if name == "op":
                continue
            value = getattr(self, name)
            if value is None:
                continue
            if name not in allowed:
                raise ValueError(f"background_process field '{name}' is not allowed for op={self.op!r}")
            payload[name] = value
        return _ARGS_ADAPTER.validate_python(payload)
