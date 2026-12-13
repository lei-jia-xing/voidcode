"""Governed persistent Python evaluation through Core's generation-owned service process."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from voidcode.sdk import ui
from voidcode.sdk.foreground import CompositionDraft, ForegroundContext
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin, SessionForkContext, StateSchema, strict_plugin_config
from voidcode.sdk.services import (
    PluginServices,
    ProcessAlreadyRunningError,
    ServiceProcessTransport,
    ToolAwaitResult,
    ToolInvocationReceipt,
)
from voidcode.sdk.tools import (
    OpaqueToolBody,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)
from voidcode.sdk.ui import UiNode, UiViewData

_TOOL_NAME = "eval"
_PROTOCOL = "voidcode.eval/1"
_MAX_CELL_SOURCE_BYTES = 32_768
_MAX_FRAME_BYTES = 1_048_576
_MAX_NAMESPACE_BYTES = 262_144
_WORKER = Path(__file__).with_name("_worker.py")
_STATE_SCHEMA: Mapping[str, object] = {
    "type": "object",
    "properties": {
        "namespaces": {
            "type": "object",
            "additionalProperties": {"type": "object"},
        }
    },
    "required": ["namespaces"],
    "additionalProperties": False,
}


class _EvalCell(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    cell_source: str = Field(
        min_length=1,
        max_length=_MAX_CELL_SOURCE_BYTES,
        description="Python source for this cell.",
    )
    namespace_key: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.-]+$",
        description="Persistent namespace identity within this session.",
    )

    @field_validator("cell_source")
    @classmethod
    def _bound_source(cls, source: str) -> str:
        if len(source.encode("utf-8")) > _MAX_CELL_SOURCE_BYTES:
            raise ValueError(f"Python cell exceeds {_MAX_CELL_SOURCE_BYTES} UTF-8 bytes")
        return source


class _EvalArguments(_EvalCell):
    tool_allowlist: list[str] | None = Field(
        default=None,
        max_length=256,
        description="Optional exact set of visible tools the cell may call through tool(name, arguments).",
    )


@dataclass(frozen=True, slots=True)
class EvalNamespacesState:
    """Typed boundary projection of persisted per-session eval namespaces."""

    namespaces: dict[str, dict[str, object]]

    @staticmethod
    def from_state(state: Mapping[str, object] | None) -> EvalNamespacesState:
        if state is None:
            return EvalNamespacesState({})
        namespaces_raw = state.get("namespaces", {})
        if not isinstance(namespaces_raw, Mapping):
            raise ValueError("eval plugin state has a malformed namespaces object")
        namespaces: dict[str, dict[str, object]] = {}
        for name, value in namespaces_raw.items():
            if not isinstance(name, str):
                raise ValueError("eval plugin state contains a non-text namespace key")
            if not isinstance(value, Mapping):
                raise ValueError(f"eval namespace {name!r} must be an object")
            namespaces[name] = json_wire_object(value)
        return EvalNamespacesState(namespaces)


@dataclass(frozen=True, slots=True)
class EvalReadyFrame:
    """Worker startup handshake frame."""


@dataclass(frozen=True, slots=True)
class EvalToolCallFrame:
    """Worker request to execute one nested governed tool."""

    tool_name: str
    arguments: dict[str, object]
    namespace: dict[str, object]


@dataclass(frozen=True, slots=True)
class EvalResultFrame:
    """Terminal completion or error frame returned after executing a cell."""

    kind: Literal["done", "error"]
    namespace: dict[str, object]
    volatile_names: tuple[str, ...]
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    error: str | None


type EvalWorkerFrame = EvalReadyFrame | EvalToolCallFrame | EvalResultFrame


@dataclass(frozen=True, slots=True)
class _WorkerStep:
    frame: EvalResultFrame | EvalToolCallFrame
    receipt: ToolInvocationReceipt | None


class _EvalTool(PydanticTool[_EvalArguments]):
    args_model = _EvalArguments

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=_TOOL_NAME,
            input_schema=self.argument_schema(),
            description="Run a Python cell in a stateful session worker. Call tool(name, arguments) for governed tools.",
            manual=(
                "- Cells with the same namespace_key share globals inside the live worker.\n"
                "- Functions and other non-JSON objects vanish when the worker exits/restarts/reloads; only JSON state persists.\n"
                "- Use tool(name, arguments) to batch read/transform steps with visible tools; pass tool_allowlist to narrow child calls.\n"
                "- Prefer ordinary Python helpers inside eval for single-task repetition; promote to skills or plugins only when reusable."
            ),
            effects=frozenset({ToolEffect.EXECUTE}),
            replay_policy="never",
        )

    def invoke_args(self, args: _EvalArguments, *, context: ToolContext, services: PluginServices) -> ToolResult:
        try:
            draft = CompositionDraft(
                action="run",
                payload=args.model_dump(exclude={"tool_allowlist"}),
                tool_allowlist=None if args.tool_allowlist is None else tuple(args.tool_allowlist),
            )
        except ValueError as exc:
            return ToolFailure(_TOOL_NAME, str(exc))
        receipt = services.suspend_foreground_composition(draft, idempotency_key=context.invocation_id)
        return ToolSuccess(
            _TOOL_NAME,
            TextOutput(f"This cell is already parked as composition {receipt.composition_id} (depth {receipt.depth})."),
        )


def _process_id(session_id: str, namespace_key: str) -> str:
    digest = hashlib.sha256(f"{session_id}\0{namespace_key}".encode()).hexdigest()[:40]
    return f"eval-{digest}"


def _decode_worker_frame(raw: object) -> EvalWorkerFrame:
    if not isinstance(raw, dict) or raw.get("protocol") != _PROTOCOL:
        raise ValueError("eval process returned an invalid protocol frame")
    frame_type = raw.get("type")
    if frame_type == "ready":
        return EvalReadyFrame()
    if frame_type not in ("tool_call", "done", "error"):
        raise RuntimeError(f"eval process returned unexpected frame type {frame_type!r}")
    state_error = raw.get("state_error")
    if state_error is not None:
        raise ValueError(str(state_error))
    raw_snapshot = raw.get("namespace")
    if not isinstance(raw_snapshot, Mapping):
        raise ValueError("eval process returned a malformed namespace snapshot")
    snapshot = json_wire_object(raw_snapshot)
    if frame_type == "tool_call":
        tool_name = raw.get("tool_name")
        arguments = raw.get("arguments")
        if not isinstance(tool_name, str) or not tool_name or not isinstance(arguments, Mapping):
            raise ValueError("eval process returned a malformed tool request")
        return EvalToolCallFrame(tool_name=tool_name, arguments=json_wire_object(arguments), namespace=snapshot)
    stdout = raw.get("stdout", "")
    stderr = raw.get("stderr", "")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError("eval process returned malformed captured output")
    raw_volatile = raw.get("volatile_names", [])
    volatile = tuple(name for name in raw_volatile if isinstance(name, str)) if isinstance(raw_volatile, list) else ()
    raw_error = raw.get("error")
    error = raw_error if isinstance(raw_error, str) and raw_error else None
    kind: Literal["done", "error"] = "done" if frame_type == "done" else "error"
    return EvalResultFrame(
        kind=kind,
        namespace=snapshot,
        volatile_names=volatile,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=raw.get("stdout_truncated") is True,
        stderr_truncated=raw.get("stderr_truncated") is True,
        error=error,
    )


def _replace_namespace(
    services: PluginServices,
    namespace_key: str,
    snapshot: Mapping[str, object],
    decoded_state: EvalNamespacesState,
    version: int,
) -> None:
    namespaces: dict[str, object] = dict(decoded_state.namespaces)
    namespaces[namespace_key] = json_wire_object(snapshot)
    replacement = {"namespaces": namespaces}
    encoded = json.dumps(replacement, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > _MAX_NAMESPACE_BYTES:
        raise ValueError(f"session eval namespaces exceed {_MAX_NAMESPACE_BYTES} bytes")
    services.replace_state(replacement, version)


def _write_frame(transport: ServiceProcessTransport, frame: Mapping[str, object]) -> None:
    encoded = json.dumps(dict(frame), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    if len(encoded) > _MAX_FRAME_BYTES:
        raise ValueError("eval request exceeded the process protocol frame limit")
    offset = 0
    while offset < len(encoded):
        accepted = transport.write(encoded[offset : offset + 8192])
        if type(accepted) is not int or accepted <= 0:
            raise BrokenPipeError("eval process stopped accepting protocol input")
        offset += accepted


def _read_frame(transport: ServiceProcessTransport) -> EvalWorkerFrame:
    data = bytearray()
    while True:
        remaining = _MAX_FRAME_BYTES + 1 - len(data)
        if remaining <= 0:
            raise ValueError("eval process response exceeded the protocol frame limit")
        chunk = transport.read(min(8192, remaining))
        if not chunk:
            raise EOFError("eval process exited before returning a protocol frame")
        data.extend(chunk)
        newline = data.find(b"\n")
        if newline >= 0:
            if newline != len(data) - 1:
                raise ValueError("eval process emitted unexpected bytes after a protocol frame")
            break
        if len(data) > _MAX_FRAME_BYTES:
            raise ValueError("eval process response exceeded the protocol frame limit")
    return _decode_worker_frame(json.loads(data[:-1].decode("utf-8")))


def _emit_eval_progress(context: ToolContext, namespace_key: str, text: str, *, stream: Literal["stdout", "stderr"] = "stdout") -> None:
    emit = context.emit_tool_progress
    if emit is None or not text:
        return
    emit(
        {
            "stream": stream,
            "text": text[:4096],
            "namespace_key": namespace_key,
            **({"run_id": context.run_id} if context.run_id else {}),
            **({"invocation_id": context.invocation_id} if context.invocation_id else {}),
        }
    )


def _exchange(
    context: ToolContext,
    services: PluginServices,
    *,
    namespace_key: str,
    process_id: str,
    request: Mapping[str, object],
) -> _WorkerStep:
    state, state_version = services.get_state()
    decoded_state = EvalNamespacesState.from_state(state)
    namespace = decoded_state.namespaces.get(namespace_key, {})
    started = True
    try:
        services.spawn_service_process(
            [sys.executable, "-I", "-S", "-u", str(_WORKER)],
            cwd=context.workspace,
            env={"PYTHONDONTWRITEBYTECODE": "1"},
            process_id=process_id,
            live_stdio=True,
        )
    except ProcessAlreadyRunningError:
        started = False
    transport = services.open_service_process_transport(process_id)
    if started:
        ready = _read_frame(transport)
        if not isinstance(ready, EvalReadyFrame):
            raise RuntimeError("eval process did not complete its startup handshake")
    outgoing = dict(request)
    if outgoing.get("op") == "run":
        outgoing["namespace"] = namespace
        _emit_eval_progress(context, namespace_key, f"eval[{namespace_key}]: running cell\n")
    _write_frame(transport, outgoing)
    frame = _read_frame(transport)
    match frame:
        case EvalToolCallFrame(tool_name=tool_name, arguments=arguments, namespace=snapshot):
            _emit_eval_progress(context, namespace_key, f"eval[{namespace_key}]: invoking {tool_name}\n")
            _replace_namespace(services, namespace_key, snapshot, decoded_state, state_version)
            receipt = services.invoke_tool(tool_name, arguments, expected_revision=context.revision_id)
            return _WorkerStep(frame, receipt)
        case EvalResultFrame(namespace=snapshot):
            if frame.stdout:
                _emit_eval_progress(context, namespace_key, frame.stdout, stream="stdout")
            if frame.stderr:
                _emit_eval_progress(context, namespace_key, frame.stderr, stream="stderr")
            _replace_namespace(services, namespace_key, snapshot, decoded_state, state_version)
            return _WorkerStep(frame, None)
        case EvalReadyFrame():
            raise RuntimeError("eval process returned unexpected frame type 'ready'")


def _format_duration_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    secs = ms // 1000
    mins, rem = divmod(secs, 60)
    return f"{mins}m{rem:02d}s"


def build_eval_display(
    *,
    namespace_key: str,
    tool_calls: int,
    duration_ms: int,
    success: bool,
    preview_text: str = "",
) -> UiViewData:
    """Build a declarative card for one ``eval`` cell execution."""
    spans = [
        ui.span("▎ ", highlight="accent"),
        ui.span(f"ns={namespace_key}", highlight="text", bold=True),
    ]
    if tool_calls > 0:
        noun = "tool" if tool_calls == 1 else "tools"
        spans.append(ui.span(f" · {tool_calls} {noun}", highlight="dim"))
    if duration_ms >= 0:
        spans.append(ui.span(f" · {_format_duration_ms(duration_ms)}", highlight="dim"))
    spans.append(ui.span(" · ", highlight="dim"))
    if success:
        spans.append(ui.span("ok", highlight="success", bold=True))
    else:
        spans.append(ui.span("error", highlight="error", bold=True))

    nodes: list[UiNode] = [ui.text(*spans)]
    trimmed = preview_text.strip()
    if trimmed and success:
        max_lines = 24
        lines = trimmed.splitlines()
        shown = lines[:max_lines]
        for line in shown:
            clipped = line[:512] + "…" if len(line) > 512 else line
            nodes.append(ui.text(ui.span("│ ", highlight="border", dim=True), ui.span(clipped, highlight="dim")))
        if len(lines) > max_lines:
            nodes.append(ui.text(ui.span(f"│ … ({len(lines) - max_lines} more lines)", highlight="dim")))
    return UiViewData(root=ui.col(*nodes) if len(nodes) > 1 else nodes[0])


def _text(frame: EvalResultFrame, *, success: bool) -> tuple[str, str]:
    parts: list[str] = []
    if frame.stdout:
        parts.append(frame.stdout)
    if frame.stderr:
        parts.append("stderr:\n" + frame.stderr)
    if frame.stdout_truncated:
        parts.append("[stdout truncated at 16 KiB]")
    if frame.stderr_truncated:
        parts.append("[stderr truncated at 16 KiB]")
    if frame.volatile_names:
        names = ", ".join(frame.volatile_names)
        parts.append(f"[Not persisted across Core restart because values are not JSON-serializable: {names}]")
    if parts:
        joined = "\n".join(parts)
        return joined, joined
    return ("Python cell completed successfully." if success else "Python cell failed."), ""


def _foreground_driver(context: ForegroundContext) -> None:
    draft = context.draft
    if draft.action != "run":
        raise RuntimeError(f"eval driver received unsupported action {draft.action!r}")
    cell = _EvalCell.model_validate(json_wire_object(draft.payload))
    namespace_key = cell.namespace_key
    process_id = _process_id(context.session_id, namespace_key)
    calls = 0
    started_at = time.monotonic()
    try:
        step = context.invoke(
            lambda tool_context, services: _exchange(
                tool_context,
                services,
                namespace_key=namespace_key,
                process_id=process_id,
                request={"op": draft.action, "cell_source": cell.cell_source},
            )
        )
        while step.receipt is not None:
            calls += 1
            tool_result: ToolAwaitResult = context.wait_tool(step.receipt)
            step = context.invoke(
                lambda tool_context, services, tool_result=tool_result: _exchange(
                    tool_context,
                    services,
                    namespace_key=namespace_key,
                    process_id=process_id,
                    request={"op": "tool_result", "payload": tool_result.as_payload()},
                )
            )
        if not isinstance(step.frame, EvalResultFrame):
            raise RuntimeError("eval driver settled without a terminal result frame")
        frame = step.frame
        success = frame.kind == "done"
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        model_text, preview_text = _text(frame, success=success)
        output = TextOutput(model_text)
        body = OpaqueToolBody(
            {
                "namespace_key": namespace_key,
                "tool_calls": calls,
                "volatile_names": list(frame.volatile_names),
                "duration_ms": duration_ms,
                "status": "ok" if success else "error",
            }
        )
        display = build_eval_display(
            namespace_key=namespace_key,
            tool_calls=calls,
            duration_ms=duration_ms,
            success=success,
            preview_text=preview_text,
        )
        if success:
            result: ToolResult = ToolSuccess(_TOOL_NAME, output, body=body, display=display)
        else:
            result = ToolFailure(_TOOL_NAME, frame.error or "Python cell failed", output=output, body=body, display=display)
        context.stage_terminal(result, for_tool=_TOOL_NAME)
    except InterruptedError:
        context.cancel_service_process(process_id)
        raise
    except Exception as exc:
        context.cancel_service_process(process_id)
        context.stage_terminal(ToolFailure(_TOOL_NAME, f"{type(exc).__name__}: {exc}"[:2048]), for_tool=_TOOL_NAME)


def prepare_eval_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Validate persisted namespaces and clear volatile worker runtime expectations on disable."""
    _ = (scope, scope_key, tip_sequence)
    if not state:
        return {"namespaces": {}}
    decoded = EvalNamespacesState.from_state(state)
    return {"namespaces": decoded.namespaces}


def prepare_eval_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Validate serializable Python namespaces at the cut without inheriting live workers."""
    if not state:
        return state
    return prepare_eval_deactivation(state, "session", fork_context.target_session_id, fork_context.through_sequence)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "eval")
    return Plugin(
        tools=(_EvalTool(),),
        foreground_composition=_foreground_driver,
        state=StateSchema(schema=_STATE_SCHEMA),
        prepare_deactivate=prepare_eval_deactivation,
        prepare_fork=prepare_eval_fork,
    )


__all__ = ["create_plugin"]
