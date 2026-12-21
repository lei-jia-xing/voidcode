"""Run trusted argv hooks with bounded capture, cancellation, and a shared deadline."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Literal

import psutil

from voidcode.sdk.hooks import RunLifecycle, ToolIntent, ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal

from .hook_config import RuntimeHooksConfig, hook_rule_matches

logger = logging.getLogger(__name__)

RECURSION_ENV_VAR = "VOIDCODE_RUNNING_TOOL_HOOK"

#: Hard aggregate bound for one surface's whole command list. Per-command
#: timeouts are clamped to what remains of it.
MAX_SURFACE_TIMEOUT_SECONDS = 300.0
#: Per-stream capture cap (stdout and stderr independently).
MAX_CAPTURE_BYTES = 256 * 1024
#: stderr text included in one failure message. The capture cap bounds memory;
#: this bounds what can reach a tool failure or result note.
MAX_FAILURE_STDERR_CHARACTERS = 2_000
#: Tool-hook payload bounds. Arguments keep their JSON shape only up to these
#: limits; results are a bounded prefix, never arbitrary tool output.
MAX_ARGUMENT_STRING_CHARACTERS = 1_000
MAX_ARGUMENTS_JSON_CHARACTERS = 8_192
MAX_ARGUMENT_ITEMS = 32
MAX_ARGUMENT_DEPTH = 4
MAX_RESULT_CHARACTERS = 4_000
MAX_PAYLOAD_JSON_CHARACTERS = 16_384
_OUTPUT_TRUNCATION_SUFFIX = "\n[output truncated]"
_TEXT_TRUNCATION_SUFFIX = "[truncated]"
_ABORT_POLL_SECONDS = 0.05
_READER_JOIN_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class HookExecutionEvent:
    action: Literal["continue", "cancel"] = "continue"
    diagnostic: str | None = None
    guidance: str | None = None


@dataclass(frozen=True, slots=True)
class HookExecutionOutcome:
    events: tuple[HookExecutionEvent, ...] = ()
    error: str | None = None

    @property
    def cancelled(self) -> bool:
        return bool(self.events) and self.events[-1].action == "cancel"


def run_hooks(hooks: RuntimeHooksConfig, invocation: ToolIntent | ToolOutcome | RunLifecycle, context: ToolContext) -> HookExecutionOutcome:
    """Select one surface's commands and run them in configuration order."""
    if not hooks.enabled or context.origin_readonly or os.environ.get(RECURSION_ENV_VAR) == "1":
        return HookExecutionOutcome()
    if isinstance(invocation, RunLifecycle):
        commands = hooks.on_session_start if invocation.phase == "start" else hooks.on_session_end
        if not commands:
            return HookExecutionOutcome()
        surface = f"session_{invocation.phase}"
        error_label = f"lifecycle hook failed for {surface}"
        payload: dict[str, object] = {"phase": invocation.phase, "run_id": invocation.run_id, "logical_turn": invocation.logical_turn}
        if invocation.phase == "end":
            payload["session_status"] = invocation.status
            if invocation.error is not None:
                payload["error"] = invocation.error
        payload_json = json.dumps(payload, sort_keys=True)
    else:
        rules = hooks.pre_tool_rules if isinstance(invocation, ToolIntent) else hooks.post_tool_rules
        commands = tuple(
            command
            for rule in rules
            if hook_rule_matches(rule, invocation.tool_name, invocation.arguments, workspace=context.workspace)
            for command in rule.commands
        )
        if not commands:
            return HookExecutionOutcome()
        phase = "pre" if isinstance(invocation, ToolIntent) else "post"
        surface = f"{phase}_tool"
        error_label = f"tool {phase}-hook failed for {invocation.tool_name}"
        payload_json = _tool_payload_json(invocation, context.session_id)

    environment = {
        **os.environ,
        "VOIDCODE_HOOK_SURFACE": surface,
        "VOIDCODE_SESSION_ID": context.session_id,
        "VOIDCODE_HOOK_PAYLOAD_JSON": payload_json,
        RECURSION_ENV_VAR: "1",
    }
    events: list[HookExecutionEvent] = []

    def failure(detail: str, stderr: str | bytes | None = None) -> HookExecutionOutcome:
        return HookExecutionOutcome(tuple(events), _attach_stderr(f"{error_label}: {detail}", stderr))

    deadline = time.monotonic() + MAX_SURFACE_TIMEOUT_SECONDS
    timeout_message = f"hook surface timed out after {MAX_SURFACE_TIMEOUT_SECONDS:g} seconds"
    for command in commands:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return failure(timeout_message)
        try:
            result = _run_hook_command(
                command=command,
                workspace=context.workspace,
                environment=environment,
                timeout_seconds=min(hooks.timeout_seconds, remaining),
                abort_signal=context.abort_signal,
            )
        except OSError as exc:
            return failure(str(exc))
        except subprocess.TimeoutExpired as exc:
            return failure(timeout_message if remaining <= hooks.timeout_seconds else str(exc), exc.stderr)
        except _HookCommandAborted:
            return failure("hook command cancelled")
        if result.returncode != 0:
            return failure(str(subprocess.CalledProcessError(result.returncode, command)), result.stderr)
        try:
            event = _hook_action_payload_from_stdout(result.stdout)
        except ValueError as exc:
            return failure(str(exc), result.stderr)
        if event.action == "cancel" and isinstance(invocation, RunLifecycle):
            logger.debug("ignoring cancel from advisory surface %s", surface)
            event = replace(event, action="continue")
        events.append(event)
        if event.action == "cancel":
            break
    return HookExecutionOutcome(events=tuple(events))


def _tool_payload_json(request: ToolIntent | ToolOutcome, session_id: str) -> str:
    """Encode the bounded tool context handed to a hook command.

    Arguments are capped per string, per container, and in total JSON size.
    A post-tool result is only ever a bounded prefix. If the whole document
    still exceeds its bound, the arguments are replaced by an omission marker
    and, in the last resort, the result too. The env value always stays valid
    JSON.
    """
    arguments, arguments_truncated = _bounded_json_value(request.arguments)
    if len(json.dumps(arguments, sort_keys=True, ensure_ascii=False)) > MAX_ARGUMENTS_JSON_CHARACTERS:
        arguments = {"_omitted": f"arguments exceeded {MAX_ARGUMENTS_JSON_CHARACTERS} characters"}
        arguments_truncated = True

    payload: dict[str, object] = {
        "phase": "pre" if isinstance(request, ToolIntent) else "post",
        "tool_name": request.tool_name,
        "session_id": session_id,
        "tool_call_id": request.tool_call_id,
        "arguments": arguments,
        "arguments_truncated": arguments_truncated,
    }
    if isinstance(request, ToolOutcome):
        text = request.text
        result_truncated = len(text) > MAX_RESULT_CHARACTERS
        payload["status"] = request.status
        payload["result"] = text[:MAX_RESULT_CHARACTERS] + (_TEXT_TRUNCATION_SUFFIX if result_truncated else "")
        payload["result_truncated"] = result_truncated
    return _bounded_payload_json(payload)


def _bounded_payload_json(payload: dict[str, object]) -> str:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    if len(text) <= MAX_PAYLOAD_JSON_CHARACTERS:
        return text
    payload = {
        **payload,
        "arguments": {"_omitted": "arguments exceeded the hook payload bound"},
        "arguments_truncated": True,
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    if len(text) <= MAX_PAYLOAD_JSON_CHARACTERS:
        return text
    return json.dumps(
        {
            "phase": payload["phase"],
            "tool_name": _bounded_metadata_text(payload["tool_name"]),
            "session_id": _bounded_metadata_text(payload["session_id"]),
            "tool_call_id": _bounded_metadata_text(payload["tool_call_id"]),
            "status": payload.get("status"),
            "arguments": {"_omitted": "arguments exceeded the hook payload bound"},
            "arguments_truncated": True,
            "result": _TEXT_TRUNCATION_SUFFIX,
            "result_truncated": True,
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def _bounded_metadata_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) > MAX_ARGUMENT_STRING_CHARACTERS:
        return text[:MAX_ARGUMENT_STRING_CHARACTERS] + _TEXT_TRUNCATION_SUFFIX
    return text


def _bounded_json_value(value: object, *, depth: int = 0) -> tuple[object, bool]:
    """Keep a JSON value's shape but cap string length, container size and depth."""
    if isinstance(value, str):
        if len(value) > MAX_ARGUMENT_STRING_CHARACTERS:
            return value[:MAX_ARGUMENT_STRING_CHARACTERS] + _TEXT_TRUNCATION_SUFFIX, True
        return value, False
    if isinstance(value, Mapping):
        if depth >= MAX_ARGUMENT_DEPTH:
            return _TEXT_TRUNCATION_SUFFIX, True
        items = list(value.items())
        bounded: dict[str, object] = {}
        truncated = len(items) > MAX_ARGUMENT_ITEMS
        for key, item in items[:MAX_ARGUMENT_ITEMS]:
            item_value, item_truncated = _bounded_json_value(item, depth=depth + 1)
            bounded[str(key)] = item_value
            truncated = truncated or item_truncated
        return bounded, truncated
    if isinstance(value, (list, tuple)):
        if depth >= MAX_ARGUMENT_DEPTH:
            return _TEXT_TRUNCATION_SUFFIX, True
        truncated = len(value) > MAX_ARGUMENT_ITEMS
        bounded_items: list[object] = []
        for item in value[:MAX_ARGUMENT_ITEMS]:
            item_value, item_truncated = _bounded_json_value(item, depth=depth + 1)
            bounded_items.append(item_value)
            truncated = truncated or item_truncated
        return bounded_items, truncated
    return value, False


def _attach_stderr(message: str, stderr: str | bytes | None) -> str:
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    text = text.strip()
    if not text:
        return message
    if len(text) > MAX_FAILURE_STDERR_CHARACTERS:
        text = text[:MAX_FAILURE_STDERR_CHARACTERS] + _TEXT_TRUNCATION_SUFFIX
    return f"{message}\nstderr:\n{text}"


def _hook_action_payload_from_stdout(stdout: str) -> HookExecutionEvent:
    text = stdout.strip()
    if not text:
        return HookExecutionEvent()
    try:
        raw_payload = json.loads(text)
    except json.JSONDecodeError as exc:
        if text.startswith(("{", "[")):
            raise ValueError("hook command returned malformed JSON") from exc
        return HookExecutionEvent()
    if not isinstance(raw_payload, dict):
        raise ValueError("hook JSON response must be an object")

    action = raw_payload.get("action", "continue")
    if action not in ("continue", "cancel"):
        raise ValueError("hook JSON action must be 'continue' or 'cancel'")
    diagnostic = raw_payload.get("diagnostic")
    guidance = raw_payload.get("guidance")
    if diagnostic is not None and not isinstance(diagnostic, str):
        raise ValueError("hook JSON diagnostic must be a string")
    if guidance is not None and not isinstance(guidance, str):
        raise ValueError("hook JSON guidance must be a string")
    return HookExecutionEvent(
        action=action,
        diagnostic=diagnostic or None,
        guidance=guidance or None,
    )


class _HookCommandAborted(RuntimeError):
    """The caller's abort signal fired while a hook command was running."""


def _run_hook_command(
    *,
    command: tuple[str, ...],
    workspace: Path,
    environment: Mapping[str, str],
    timeout_seconds: float,
    abort_signal: ProviderAbortSignal | None,
) -> subprocess.CompletedProcess[str]:
    """Run one argv command in its own process session, capturing bounded output.

    ``stdin`` is never inherited; a hook that has no input protocol reads EOF.
    On timeout or cancellation the whole process group is killed, so a
    command's descendants cannot outlive it.
    """
    process = subprocess.Popen(
        list(command),
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        start_new_session=True,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    assert process.stdout is not None and process.stderr is not None
    captured: dict[str, str] = {}
    readers = (
        threading.Thread(target=_capture_stream, args=("stdout", process.stdout, captured), daemon=True),
        threading.Thread(target=_capture_stream, args=("stderr", process.stderr, captured), daemon=True),
    )
    for reader in readers:
        reader.start()
    try:
        _wait_for_process(process, timeout_seconds, abort_signal)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        _join_readers(readers)
        raise subprocess.TimeoutExpired(process.args, timeout_seconds, output=captured.get("stdout"), stderr=captured.get("stderr")) from None
    except _HookCommandAborted:
        _kill_process_group(process)
        _join_readers(readers)
        raise
    _join_readers(readers)
    if "stdout" not in captured or "stderr" not in captured:
        _kill_process_group(process)
        raise OSError("hook output capture did not finish")
    return subprocess.CompletedProcess(process.args, process.returncode, captured["stdout"], captured["stderr"])


def _wait_for_process(process: subprocess.Popen[bytes], timeout_seconds: float, abort_signal: ProviderAbortSignal | None) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        if abort_signal is not None and abort_signal.cancelled:
            raise _HookCommandAborted
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout_seconds)
        try:
            process.wait(timeout=min(remaining, _ABORT_POLL_SECONDS))
        except subprocess.TimeoutExpired:
            continue
        return


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    if os.name == "posix":
        killpg = getattr(os, "killpg", None)
        if killpg is not None:
            kill_sig = getattr(signal, "SIGKILL", getattr(signal, "SIGTERM", 15))
            try:
                killpg(process.pid, kill_sig)
            except ProcessLookupError:
                pass
            except OSError:
                with suppress(ProcessLookupError):
                    process.kill()
    else:
        try:
            children = psutil.Process(process.pid).children(recursive=True)
        except psutil.Error, OSError:
            children = []
        for child in reversed(children):
            with suppress(psutil.Error, OSError):
                child.kill()
        with suppress(ProcessLookupError, OSError):
            process.kill()
    try:
        process.wait(timeout=_READER_JOIN_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _join_readers(readers: tuple[threading.Thread, ...]) -> None:
    for reader in readers:
        reader.join(timeout=_READER_JOIN_SECONDS)


def _capture_stream(name: str, stream: IO[bytes], captured: dict[str, str]) -> None:
    buffer = bytearray()
    truncated = False
    while True:
        chunk = stream.read(65_536)
        if not chunk:
            break
        room = MAX_CAPTURE_BYTES - len(buffer)
        buffer.extend(chunk[:room])
        if len(chunk) > room:
            truncated = True
    text = bytes(buffer).decode("utf-8", errors="replace")
    if truncated:
        text += _OUTPUT_TRUNCATION_SUFFIX
    captured[name] = text
