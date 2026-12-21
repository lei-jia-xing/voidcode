"""Real argv hook subprocesses, output protocol, cancellation and cleanup."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Literal

import pytest

from voidcode.plugins.hooks import hook_executor
from voidcode.plugins.hooks.hook_config import MAX_TIMEOUT_SECONDS, RuntimeHooksConfig, parse_hooks_config
from voidcode.plugins.hooks.hook_executor import MAX_CAPTURE_BYTES, MAX_PAYLOAD_JSON_CHARACTERS, HookExecutionEvent, HookExecutionOutcome, run_hooks
from voidcode.sdk.hooks import RunLifecycle, ToolIntent, ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import AbortSignal


def _emit(payload: object) -> tuple[str, ...]:
    """argv of a real subprocess that prints ``payload`` as JSON on stdout."""
    return (sys.executable, "-c", f"import json; print(json.dumps({payload!r}))")


def _context(workspace: Path, *, read_only: bool = False, abort_signal: AbortSignal | None = None) -> ToolContext:
    return ToolContext(workspace, "sess-1", "run-1", "inv-1", "rev-1", "model", origin_readonly=read_only, abort_signal=abort_signal)


def _run_tool(
    workspace: Path,
    *,
    hooks: RuntimeHooksConfig,
    phase: Literal["pre", "post"] = "pre",
    tool_name: str = "write_file",
    read_only: bool = False,
    tool_call_id: str | None = "call-1",
    arguments: dict[str, object] | None = None,
    tool_text: str = "",
    abort_signal: AbortSignal | None = None,
) -> HookExecutionOutcome:
    event = (
        ToolIntent(tool_name, tool_call_id, arguments or {})
        if phase == "pre"
        else ToolOutcome(tool_name, tool_call_id, "ok", tool_text, arguments or {})
    )
    return run_hooks(hooks, event, _context(workspace, read_only=read_only, abort_signal=abort_signal))


MARKER_WRITER = (
    sys.executable,
    "-c",
    "import json, pathlib; pathlib.Path('marker.txt').write_text('ran'); print(json.dumps({'action': 'continue'}))",
)
SLOW_HOOK = (sys.executable, "-c", "import time, json; time.sleep(1); print(json.dumps({'action': 'cancel'}))")


# --- stdout JSON protocol -----------------------------------------------------


def test_pre_hook_reports_diagnostic_and_guidance(tmp_path: Path) -> None:
    hook = _emit({"action": "continue", "diagnostic": "diag text", "guidance": "guidance text"})
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert not outcome.cancelled
    assert outcome.error is None
    (event,) = outcome.events
    assert event == HookExecutionEvent(diagnostic="diag text", guidance="guidance text")


def test_hook_recursion_guard_env_var_is_exported(tmp_path: Path) -> None:
    hook = (
        sys.executable,
        "-c",
        "import json, os; print(json.dumps({'guidance': os.environ['VOIDCODE_RUNNING_TOOL_HOOK']}))",
    )
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert outcome.events[0].guidance == "1"


def test_empty_and_non_json_stdout_continue_the_loop(tmp_path: Path) -> None:
    silent = (sys.executable, "-c", "pass")
    prose = (sys.executable, "-c", "print('hook ran fine')")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (silent, prose)}))

    assert not outcome.cancelled
    assert outcome.error is None
    assert outcome.events == (HookExecutionEvent(), HookExecutionEvent())


def test_empty_guidance_is_dropped_and_whitespace_is_verbatim(tmp_path: Path) -> None:
    long_guidance = "g" * 5000
    blank = _emit({"action": "continue", "diagnostic": "", "guidance": ""})
    padded = _emit({"action": "continue", "diagnostic": "  ", "guidance": "   "})
    full = _emit({"guidance": long_guidance})
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (blank, padded, full)}))

    assert outcome.events[0].guidance is None
    assert outcome.events[0].diagnostic is None
    assert outcome.events[1].guidance == "   "
    assert outcome.events[1].diagnostic == "  "
    assert outcome.events[2].guidance == long_guidance


@pytest.mark.parametrize(
    ("stdout_expr", "message"),
    [
        ("'{\"action\": '", "hook command returned malformed JSON"),
        ("json.dumps([1, 2])", "hook JSON response must be an object"),
        ("json.dumps({'action': 'deny'})", "hook JSON action must be 'continue' or 'cancel'"),
        ("json.dumps({'diagnostic': 5})", "hook JSON diagnostic must be a string"),
        ("json.dumps({'guidance': ['x']})", "hook JSON guidance must be a string"),
    ],
)
def test_malformed_stdout_fails_closed_on_pre_tool(tmp_path: Path, stdout_expr: str, message: str) -> None:
    hook = (sys.executable, "-c", f"import json, sys; sys.stdout.write({stdout_expr})")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert outcome.error == f"tool pre-hook failed for write_file: {message}"
    assert outcome.events == ()


def test_malformed_stdout_warns_on_post_tool(tmp_path: Path) -> None:
    hook = (sys.executable, "-c", "import sys; sys.stdout.write('{\"action\": ')")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"post_tool": (hook,)}), phase="post")

    assert outcome.error == "tool post-hook failed for write_file: hook command returned malformed JSON"
    assert outcome.events == ()


# --- subprocess failure handling ---------------------------------------------


def test_pre_tool_non_zero_exit_fails_closed(tmp_path: Path) -> None:
    hook = (sys.executable, "-c", "import sys; sys.exit(3)")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert outcome.error is not None
    assert outcome.error.startswith("tool pre-hook failed for write_file: ")
    assert "returned non-zero exit status 3" in outcome.error


def test_post_tool_non_zero_exit_fails_open(tmp_path: Path) -> None:
    later = MARKER_WRITER
    hook = (sys.executable, "-c", "import sys; sys.exit(3)")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"post_tool": (hook, later)}), phase="post")

    assert outcome.error is not None
    assert "returned non-zero exit status 3" in outcome.error
    # fail-open returns immediately: the later command never ran.
    assert not (tmp_path / "marker.txt").exists()


def test_missing_executable_fails_closed_on_pre_tool(tmp_path: Path) -> None:
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (("voidcode-no-such-hook-binary",),)}))

    assert outcome.error is not None
    assert outcome.error.startswith("tool pre-hook failed for write_file: ")
    assert "No such file or directory" in outcome.error


def test_timeout_override_fails_closed_on_pre_tool(tmp_path: Path) -> None:
    hooks = parse_hooks_config({"pre_tool": (SLOW_HOOK,), "timeout_seconds": 0.05})
    started = time.monotonic()
    outcome = _run_tool(tmp_path, hooks=hooks)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert outcome.error is not None
    assert outcome.error.startswith("tool pre-hook failed for write_file: ")
    assert "timed out after 0.05 seconds" in outcome.error


def test_timeout_fails_open_on_post_tool(tmp_path: Path) -> None:
    hooks = parse_hooks_config({"post_tool": (SLOW_HOOK,), "timeout_seconds": 0.05})
    outcome = _run_tool(tmp_path, hooks=hooks, phase="post")

    assert outcome.error is not None
    assert "timed out after 0.05 seconds" in outcome.error


def test_hook_command_cwd_is_the_workspace(tmp_path: Path) -> None:
    hook = (
        sys.executable,
        "-c",
        "import json, pathlib; pathlib.Path('marker.txt').write_text('ran'); print(json.dumps({}))",
    )
    _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert (tmp_path / "marker.txt").read_text() == "ran"


# --- cancel semantics ---------------------------------------------------------


def test_cancel_short_circuits_pre_tool_loop(tmp_path: Path) -> None:
    cancel = _emit({"action": "cancel", "diagnostic": "blocked by policy", "guidance": "fix the command"})
    hooks = parse_hooks_config({"pre_tool": (cancel, MARKER_WRITER)})
    outcome = _run_tool(tmp_path, hooks=hooks)

    assert outcome.cancelled
    (event,) = outcome.events
    assert event.action == "cancel"
    assert event.diagnostic == "blocked by policy"
    assert event.guidance == "fix the command"
    assert not (tmp_path / "marker.txt").exists()


def test_cancel_is_ignored_on_advisory_lifecycle_surface(tmp_path: Path) -> None:
    cancel = _emit({"action": "cancel", "diagnostic": "advisory", "guidance": "take it into account"})
    hooks = parse_hooks_config({"session_start": (cancel, MARKER_WRITER)})
    outcome = run_hooks(hooks, RunLifecycle("start", "sess-1", "run-1"), _context(tmp_path))

    assert not outcome.cancelled
    assert len(outcome.events) == 2
    assert outcome.events[0].action == "continue"
    assert outcome.events[0].diagnostic == "advisory"
    assert outcome.events[0].guidance == "take it into account"
    assert (tmp_path / "marker.txt").exists()


@pytest.mark.parametrize("surface", ["session_start", "session_end"])
def test_lifecycle_surfaces_keep_running_after_cancel(tmp_path: Path, surface: Literal["session_start", "session_end"]) -> None:
    commands = (_emit({"action": "cancel"}), MARKER_WRITER)
    hooks = parse_hooks_config({"session_start": commands}) if surface == "session_start" else parse_hooks_config({"session_end": commands})
    phase = "start" if surface == "session_start" else "end"
    outcome = run_hooks(hooks, RunLifecycle(phase, "sess-1", "run-1"), _context(tmp_path))

    assert not outcome.cancelled
    assert (tmp_path / "marker.txt").exists()


# --- lifecycle surface plumbing ----------------------------------------------


def test_lifecycle_hook_environment_and_payload(tmp_path: Path) -> None:
    hook = (
        sys.executable,
        "-c",
        "import json, os; print(json.dumps({'guidance': '|'.join("
        "[os.environ['VOIDCODE_HOOK_SURFACE'], os.environ['VOIDCODE_SESSION_ID'],"
        " os.environ['VOIDCODE_HOOK_PAYLOAD_JSON']])}))",
    )
    hooks = parse_hooks_config({"session_start": (hook,)})
    outcome = run_hooks(hooks, RunLifecycle("start", "sess-1", "run-1"), _context(tmp_path))

    value = outcome.events[0].guidance
    assert value is not None
    surface, session, payload = value.split("|")
    assert (surface, session) == ("session_start", "sess-1")
    assert json.loads(payload) == {"phase": "start", "run_id": "run-1", "logical_turn": ""}


# --- gating: disabled, empty, recursion, globs, read-only --------------------


def test_empty_command_list_is_a_no_op(tmp_path: Path) -> None:
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config(None))

    assert outcome.events == ()
    assert outcome.error is None


def test_disabled_hooks_are_a_no_op(tmp_path: Path) -> None:
    marker = MARKER_WRITER
    disabled = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (marker,), "enabled": False}))

    assert disabled.events == ()
    assert not (tmp_path / "marker.txt").exists()


def test_recursion_guard_skips_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOIDCODE_RUNNING_TOOL_HOOK", "1")
    hooks = parse_hooks_config({"pre_tool": (MARKER_WRITER,)})
    outcome = _run_tool(tmp_path, hooks=hooks)

    assert outcome.events == ()
    assert not (tmp_path / "marker.txt").exists()


def test_tool_name_glob_filtering(tmp_path: Path) -> None:
    hooks = parse_hooks_config({"pre_tool": (MARKER_WRITER,), "pre_tool_match": ("write*",)})

    matching = _run_tool(tmp_path, hooks=hooks, tool_name="write")
    assert len(matching.events) == 1
    assert (tmp_path / "marker.txt").exists()
    (tmp_path / "marker.txt").unlink()

    non_matching = _run_tool(tmp_path, hooks=hooks, tool_name="read")
    assert non_matching.events == ()
    assert not (tmp_path / "marker.txt").exists()


def test_tool_name_match_is_case_sensitive_and_phase_specific(tmp_path: Path) -> None:
    upper = parse_hooks_config({"pre_tool": (MARKER_WRITER,), "pre_tool_match": ("WRITE*",)})
    outcome = _run_tool(tmp_path, hooks=upper, tool_name="write_file")
    assert outcome.events == ()

    post_only = parse_hooks_config({"post_tool": (MARKER_WRITER,), "post_tool_match": ("read",)})
    pre_phase = _run_tool(tmp_path, hooks=post_only, phase="pre", tool_name="read")
    assert pre_phase.events == ()
    post_phase = _run_tool(tmp_path, hooks=post_only, phase="post", tool_name="read")
    assert len(post_phase.events) == 1


def test_read_only_policy_skips_commands(tmp_path: Path) -> None:
    hooks = parse_hooks_config({"pre_tool": (MARKER_WRITER, MARKER_WRITER)})
    outcome = _run_tool(tmp_path, hooks=hooks, read_only=True)
    assert outcome == HookExecutionOutcome()
    assert not (tmp_path / "marker.txt").exists()


# --- bounded execution, payload context, and process cleanup ------------------

_PAYLOAD_RECORDER = (
    "import json, os, pathlib, sys; "
    "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
    "'surface': os.environ['VOIDCODE_HOOK_SURFACE'], "
    "'session': os.environ['VOIDCODE_SESSION_ID'], "
    "'payload': json.loads(os.environ['VOIDCODE_HOOK_PAYLOAD_JSON'])})); "
    "print('{}')"
)


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[2]
    except OSError:
        return False
    return state != "Z"


def test_hook_stdin_is_devnull(tmp_path: Path) -> None:
    hook = (sys.executable, "-c", "import json, sys; print(json.dumps({'guidance': sys.stdin.read()}))")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert outcome.error is None
    assert outcome.events[0].guidance is None


def test_tool_hook_receives_the_bounded_context_payload(tmp_path: Path) -> None:
    recorder = tmp_path / "payload.json"
    command = (sys.executable, "-c", _PAYLOAD_RECORDER, str(recorder))
    arguments: dict[str, object] = {"path": "a" * 5000, "nested": {"values": list(range(40))}}

    pre = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (command,)}), arguments=arguments, tool_call_id="call-9")
    assert pre.error is None
    recorded = json.loads(recorder.read_text(encoding="utf-8"))
    assert recorded["surface"] == "pre_tool"
    assert recorded["session"] == "sess-1"
    pre_payload = recorded["payload"]
    assert pre_payload["phase"] == "pre"
    assert pre_payload["tool_name"] == "write_file"
    assert pre_payload["tool_call_id"] == "call-9"
    assert "status" not in pre_payload and "result" not in pre_payload
    assert pre_payload["arguments_truncated"] is True
    assert pre_payload["arguments"]["path"] == "a" * 1000 + "[truncated]"
    assert pre_payload["arguments"]["nested"]["values"] == list(range(32))

    post = _run_tool(
        tmp_path,
        hooks=parse_hooks_config({"post_tool": (command,)}),
        phase="post",
        arguments=arguments,
        tool_text="r" * 5000,
    )
    assert post.error is None
    post_payload = json.loads(recorder.read_text(encoding="utf-8"))["payload"]
    assert post_payload["phase"] == "post"
    assert post_payload["status"] == "ok"
    assert post_payload["result_truncated"] is True
    assert post_payload["result"] == "r" * 4000 + "[truncated]"


def test_tool_payload_stays_bounded_for_oversized_identity(tmp_path: Path) -> None:
    recorder = tmp_path / "payload.json"
    command = (
        sys.executable,
        "-c",
        "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.environ['VOIDCODE_HOOK_PAYLOAD_JSON']); print('{}')",
        str(recorder),
    )
    outcome = _run_tool(
        tmp_path,
        hooks=parse_hooks_config({"pre_tool": (command,)}),
        tool_call_id="c" * 50_000,
        arguments={"blob": "x" * 50_000},
    )

    assert outcome.error is None
    raw_payload = recorder.read_text(encoding="utf-8")
    assert len(raw_payload) <= MAX_PAYLOAD_JSON_CHARACTERS
    payload = json.loads(raw_payload)
    assert payload["tool_call_id"] == "c" * 1000 + "[truncated]"
    assert payload["arguments"] == {"_omitted": "arguments exceeded the hook payload bound"}
    assert payload["arguments_truncated"] is True


def test_oversized_stdout_is_capped_and_fails_closed(tmp_path: Path) -> None:
    hook = (sys.executable, "-c", "import json; print(json.dumps({'diagnostic': 'x' * 300000}))")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,)}))

    assert outcome.error is not None
    assert "malformed JSON" in outcome.error
    assert len(outcome.error) < MAX_CAPTURE_BYTES


def test_post_failure_includes_bounded_stderr(tmp_path: Path) -> None:
    hook = (sys.executable, "-c", "import sys; sys.stderr.write('e' * 5000); sys.exit(7)")
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"post_tool": (hook,)}), phase="post")

    assert outcome.error is not None
    assert "returned non-zero exit status 7" in outcome.error
    _message, stderr = outcome.error.split("stderr:\n", 1)
    assert len(stderr) == 2000 + len("[truncated]")
    assert stderr.endswith("[truncated]")


def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); "
        "time.sleep(30)"
    )
    hook = (sys.executable, "-c", code, str(pid_file))
    outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,), "timeout_seconds": 0.5}))

    assert outcome.error is not None and "timed out" in outcome.error
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5.0
    while _process_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _process_alive(pid)


def test_surface_aggregate_timeout_bounds_every_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_executor, "MAX_SURFACE_TIMEOUT_SECONDS", 0.2)
    slow = (sys.executable, "-c", "import time; time.sleep(0.4); print('{}')")
    hooks = parse_hooks_config({"pre_tool": (slow,), "timeout_seconds": MAX_TIMEOUT_SECONDS})

    started = time.monotonic()
    outcome = _run_tool(tmp_path, hooks=hooks)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert outcome.error is not None
    assert "hook surface timed out after 0.2 seconds" in outcome.error


def test_abort_signal_stops_the_running_hook(tmp_path: Path) -> None:
    signal = AbortSignal()
    hook = (sys.executable, "-c", "import time; time.sleep(30)")
    timer = threading.Timer(0.1, lambda: signal.set_cancelled(True))
    timer.start()
    try:
        started = time.monotonic()
        outcome = _run_tool(tmp_path, hooks=parse_hooks_config({"pre_tool": (hook,), "timeout_seconds": 10}), abort_signal=signal)
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()

    assert elapsed < 2.0
    assert outcome.error is not None and "cancelled" in outcome.error
