"""Governed persistent Python evaluation through Core's generation-owned service process."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from voidcode.sdk.foreground import CompositionDraft, ForegroundContext
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.plugin import Plugin, StateSchema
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


class _EvalArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cell_source: str = Field(
        min_length=1,
        max_length=_MAX_CELL_SOURCE_BYTES,
        description="Python source to execute in Core's generation-owned eval process.",
    )
    namespace_key: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.-]+$",
        description="Persistent namespace identity within this session.",
    )
    tool_allowlist: list[str] | None = Field(
        default=None,
        max_length=256,
        description="Optional exact set of visible tools the cell may call through tool(name, arguments).",
    )


@dataclass(frozen=True, slots=True)
class _WorkerStep:
    frame: Mapping[str, object]
    receipt: ToolInvocationReceipt | None


class _EvalTool(PydanticTool[_EvalArguments]):
    args_model = _EvalArguments

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=_TOOL_NAME,
            input_schema=self.argument_schema(),
            description=(
                "Execute one Python cell in the session's persistent namespace in a generation-owned process "
                "(sandboxed when configured; otherwise unconfined). "
                "Use tool(name, arguments) to invoke governed tools; optional tool_allowlist narrows those calls."
            ),
            effects=frozenset({ToolEffect.EXECUTE}),
            replay_policy="never",
        )

    def invoke_args(self, args: _EvalArguments, *, context: ToolContext, services: PluginServices) -> ToolResult:
        if len(args.cell_source.encode("utf-8")) > _MAX_CELL_SOURCE_BYTES:
            return ToolFailure(_TOOL_NAME, f"Python cell exceeds {_MAX_CELL_SOURCE_BYTES} UTF-8 bytes")
        try:
            draft = CompositionDraft(
                cell_source=args.cell_source,
                namespace_key=args.namespace_key,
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


def _namespace_from_state(state: Mapping[str, object] | None, namespace_key: str) -> dict[str, object]:
    if state is None:
        return {}
    namespaces = state.get("namespaces", {})
    if not isinstance(namespaces, Mapping):
        raise ValueError("eval plugin state has a malformed namespaces object")
    saved = namespaces.get(namespace_key, {})
    if not isinstance(saved, Mapping):
        raise ValueError(f"eval namespace {namespace_key!r} must be an object")
    return json_wire_object(saved)


def _replace_namespace(
    services: PluginServices,
    namespace_key: str,
    snapshot: Mapping[str, object],
    state: Mapping[str, object] | None,
    version: int,
) -> None:
    namespaces_raw = {} if state is None else state.get("namespaces", {})
    if not isinstance(namespaces_raw, Mapping):
        raise ValueError("eval plugin state has a malformed namespaces object")
    namespaces: dict[str, object] = {}
    for name, value in namespaces_raw.items():
        if not isinstance(name, str):
            raise ValueError("eval plugin state contains a non-text namespace key")
        if not isinstance(value, Mapping):
            raise ValueError(f"eval namespace {name!r} must be an object")
        namespaces[name] = json_wire_object(value)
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


def _read_frame(transport: ServiceProcessTransport) -> dict[str, object]:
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
    value = json.loads(data[:-1].decode("utf-8"))
    if not isinstance(value, dict) or value.get("protocol") != _PROTOCOL:
        raise ValueError("eval process returned an invalid protocol frame")
    return value


def _exchange(
    context: ToolContext,
    services: PluginServices,
    *,
    namespace_key: str,
    process_id: str,
    request: Mapping[str, object],
) -> _WorkerStep:
    state, state_version = services.get_state()
    namespace = _namespace_from_state(state, namespace_key)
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
        if ready.get("type") != "ready":
            raise RuntimeError("eval process did not complete its startup handshake")
    outgoing = dict(request)
    if outgoing.get("op") == "run":
        outgoing["namespace"] = namespace
    _write_frame(transport, outgoing)
    frame = _read_frame(transport)
    frame_type = frame.get("type")
    if frame_type not in ("tool_call", "done", "error"):
        raise RuntimeError(f"eval process returned unexpected frame type {frame_type!r}")
    state_error = frame.get("state_error")
    if state_error is not None:
        raise ValueError(str(state_error))
    raw_snapshot = frame.get("namespace")
    if not isinstance(raw_snapshot, Mapping):
        raise ValueError("eval process returned a malformed namespace snapshot")
    snapshot = json_wire_object(raw_snapshot)
    _replace_namespace(services, namespace_key, snapshot, state, state_version)
    if frame_type != "tool_call":
        return _WorkerStep(frame, None)
    tool_name = frame.get("tool_name")
    arguments = frame.get("arguments")
    if not isinstance(tool_name, str) or not tool_name or not isinstance(arguments, Mapping):
        raise ValueError("eval process returned a malformed tool request")
    receipt = services.invoke_tool(
        tool_name,
        json_wire_object(arguments),
        expected_revision=context.revision_id,
    )
    return _WorkerStep(frame, receipt)


def _text(frame: Mapping[str, object], *, success: bool) -> str:
    stdout = frame.get("stdout", "")
    stderr = frame.get("stderr", "")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError("eval process returned malformed captured output")
    parts: list[str] = []
    if stdout:
        parts.append(stdout)
    if stderr:
        parts.append("stderr:\n" + stderr)
    if frame.get("stdout_truncated") is True:
        parts.append("[stdout truncated at 16 KiB]")
    if frame.get("stderr_truncated") is True:
        parts.append("[stderr truncated at 16 KiB]")
    volatile = frame.get("volatile_names", [])
    if isinstance(volatile, list) and volatile:
        names = ", ".join(name for name in volatile if isinstance(name, str))
        if names:
            parts.append(f"[Not persisted across Core restart because values are not JSON-serializable: {names}]")
    if not parts:
        parts.append("Python cell completed successfully." if success else "Python cell failed.")
    return "\n".join(parts)


def _foreground_driver(context: ForegroundContext) -> None:
    draft = CompositionDraft.from_payload(context.payload)
    process_id = _process_id(context.session_id, draft.namespace_key)
    calls = 0
    try:
        step = context.invoke(
            lambda tool_context, services: _exchange(
                tool_context,
                services,
                namespace_key=draft.namespace_key,
                process_id=process_id,
                request={"op": "run", "cell_source": draft.cell_source},
            )
        )
        while step.receipt is not None:
            calls += 1
            tool_result: ToolAwaitResult = context.wait_tool(step.receipt)
            step = context.invoke(
                lambda tool_context, services, tool_result=tool_result: _exchange(
                    tool_context,
                    services,
                    namespace_key=draft.namespace_key,
                    process_id=process_id,
                    request={"op": "tool_result", "payload": tool_result.as_payload()},
                )
            )
        frame = step.frame
        success = frame.get("type") == "done"
        output = TextOutput(_text(frame, success=success))
        body = OpaqueToolBody(
            {
                "namespace_key": draft.namespace_key,
                "tool_calls": calls,
                "volatile_names": frame.get("volatile_names", []),
            }
        )
        if success:
            result: ToolResult = ToolSuccess(_TOOL_NAME, output, body=body)
        else:
            error = frame.get("error")
            result = ToolFailure(_TOOL_NAME, error if isinstance(error, str) and error else "Python cell failed", output=output, body=body)
        context.stage_terminal(result, for_tool=_TOOL_NAME)
    except InterruptedError:
        context.cancel_service_process(process_id)
        raise
    except Exception as exc:
        context.cancel_service_process(process_id)
        context.stage_terminal(ToolFailure(_TOOL_NAME, f"{type(exc).__name__}: {exc}"[:2048]), for_tool=_TOOL_NAME)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    if config is not None and any(key != "providers" for key in config):
        raise ValueError("eval plugin accepts no configuration options")
    return Plugin(
        tools=(_EvalTool(),),
        foreground_composition=_foreground_driver,
        state=StateSchema(schema=_STATE_SCHEMA),
    )


__all__ = ["create_plugin"]
