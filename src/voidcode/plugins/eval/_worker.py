"""Generation-owned eval child; cell source never runs in the plugin host."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from dataclasses import dataclass

_PROTOCOL = "voidcode.eval/1"
_MAX_FRAME_BYTES = 1_048_576
_MAX_NAMESPACE_BYTES = 262_144
_MAX_CAPTURE_BYTES = 16_384
_PROTOCOL_INPUT = sys.stdin.buffer
_PROTOCOL_OUTPUT = sys.stdout.buffer
_NAMESPACE: dict[str, object] = {"__name__": "__main__"}
_INITIALIZED = False
_OUTPUT: _BoundedText | None = None
_ERROR_OUTPUT: _BoundedText | None = None


class _BoundedText(io.TextIOBase):
    def __init__(self) -> None:
        self._data = bytearray()
        self.truncated = False

    def writable(self) -> bool:
        return True

    def write(self, value: str) -> int:
        if not isinstance(value, str):
            raise TypeError("text stream requires str")
        encoded = value.encode("utf-8", errors="replace")
        remaining = _MAX_CAPTURE_BYTES - len(self._data)
        if remaining > 0:
            self._data.extend(encoded[:remaining])
        if len(encoded) > remaining:
            self.truncated = True
        return len(value)

    def getvalue(self) -> str:
        return self._data.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class _RunRequest:
    cell_source: object
    namespace: object


@dataclass(frozen=True, slots=True)
class _ToolResultRequest:
    payload: object


type _HostRequest = _RunRequest | _ToolResultRequest


def _read_frame() -> _HostRequest | None:
    line = _PROTOCOL_INPUT.readline(_MAX_FRAME_BYTES + 1)
    if not line:
        return None
    if len(line) > _MAX_FRAME_BYTES or not line.endswith(b"\n"):
        raise ValueError("eval protocol input exceeded its frame limit")
    value = json.loads(line[:-1].decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("eval protocol frame must be an object")
    match value.get("op"):
        case "run":
            return _RunRequest(cell_source=value.get("cell_source"), namespace=value.get("namespace", {}))
        case "tool_result":
            return _ToolResultRequest(payload=value.get("payload"))
        case _:
            raise ValueError("unknown eval protocol operation")


def _send(frame: dict[str, object]) -> None:
    payload = {"protocol": _PROTOCOL, **frame}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    if len(encoded) > _MAX_FRAME_BYTES:
        encoded = (
            json.dumps(
                {"protocol": _PROTOCOL, "type": "protocol_error", "error": "eval protocol frame exceeded its limit"},
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
    _PROTOCOL_OUTPUT.write(encoded)
    _PROTOCOL_OUTPUT.flush()


def _snapshot() -> tuple[dict[str, object], list[str], str | None]:
    saved: dict[str, object] = {}
    volatile: list[str] = []
    size = 2
    for name, value in _NAMESPACE.items():
        if not isinstance(name, str) or name == "tool" or name.startswith("__"):
            continue
        try:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except TypeError, ValueError, RecursionError, OverflowError:
            volatile.append(name)
            continue
        size += len(name.encode("utf-8")) + len(encoded) + 4
        if size > _MAX_NAMESPACE_BYTES:
            return {}, [], f"JSON-persistent namespace exceeds {_MAX_NAMESPACE_BYTES} bytes"
        saved[name] = json.loads(encoded.decode("utf-8"))
    return saved, sorted(volatile), None


def _tool(name: str, arguments: object) -> object:
    if not isinstance(name, str) or not name or not isinstance(arguments, dict):
        raise TypeError("tool(name, arguments) requires a non-empty name and an object of arguments")
    namespace, volatile, state_error = _snapshot()
    if state_error is not None:
        raise ValueError(state_error)
    _send(
        {
            "type": "tool_call",
            "tool_name": name,
            "arguments": arguments,
            "namespace": namespace,
            "volatile_names": volatile,
            "stdout": "" if _OUTPUT is None else _OUTPUT.getvalue(),
            "stderr": "" if _ERROR_OUTPUT is None else _ERROR_OUTPUT.getvalue(),
        }
    )
    response = _read_frame()
    if not isinstance(response, _ToolResultRequest):
        raise RuntimeError("eval worker did not receive a governed tool result")
    return response.payload


def _restore(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("eval namespace snapshot must be an object")
    for name, item in value.items():
        if not isinstance(name, str) or name == "tool" or name.startswith("__"):
            raise ValueError("eval namespace contains an invalid persisted name")
        _NAMESPACE[name] = item


def _run(request: _RunRequest) -> None:
    global _OUTPUT, _ERROR_OUTPUT, _INITIALIZED
    if not _INITIALIZED:
        _restore(request.namespace)
        _INITIALIZED = True
    source = request.cell_source
    if not isinstance(source, str) or not source:
        _send({"type": "protocol_error", "error": "eval source must be non-empty text"})
        return
    _OUTPUT = _BoundedText()
    _ERROR_OUTPUT = _BoundedText()
    _NAMESPACE["tool"] = _tool
    try:
        with contextlib.redirect_stdout(_OUTPUT), contextlib.redirect_stderr(_ERROR_OUTPUT):
            exec(source, _NAMESPACE, _NAMESPACE)
        kind = "done"
        error = None
    except BaseException as exc:
        kind = "error"
        error = f"{type(exc).__name__}: {exc}"
    namespace, volatile, state_error = _snapshot()
    _send(
        {
            "type": kind,
            "error": error,
            "state_error": state_error,
            "namespace": namespace,
            "volatile_names": volatile,
            "stdout": _OUTPUT.getvalue(),
            "stderr": _ERROR_OUTPUT.getvalue(),
            "stdout_truncated": _OUTPUT.truncated,
            "stderr_truncated": _ERROR_OUTPUT.truncated,
        }
    )
    _OUTPUT = None
    _ERROR_OUTPUT = None


def main() -> None:
    _send({"type": "ready"})
    while True:
        try:
            frame = _read_frame()
            match frame:
                case None:
                    return
                case _RunRequest():
                    _run(frame)
                case _ToolResultRequest():
                    _send({"type": "protocol_error", "error": "unexpected tool result outside a cell"})
                    return
        except BaseException as exc:
            _send({"type": "protocol_error", "error": f"{type(exc).__name__}: {exc}"})
            return


if __name__ == "__main__":
    main()
