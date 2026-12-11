"""Unit tests for the hooks plugin: config parsing, the gate, and the note surface.

Every hook command is a real subprocess (``sys.executable -c``), so the tests
exercise the ported executor through the plugin's own contract: a deny reason,
a bounded note, or ``None``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.hooks import create_plugin
from voidcode.plugins.hooks.hook_config import MAX_TIMEOUT_SECONDS
from voidcode.plugins.hooks.hooks_plugin import MAX_NOTE_CHARACTERS, ToolHooks, parse_hooks_config
from voidcode.sdk.hooks import RunLifecycle, ToolIntent, ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import EventView

_EMIT_ARGV = "import json, sys; print(json.dumps(json.loads(sys.argv[1])))"


class _NoServices(FakeServices):
    """Hook leases are read-only: any state or event call is a bug for this plugin."""

    def get_state(self, scope: str = "session", owner: str | None = None) -> tuple[Mapping[str, object] | None, int]:
        raise AssertionError("hooks reads no state")

    def replace_state(
        self,
        state: Mapping[str, object] | None,
        expected_version: int,
        scope: Literal["session", "workspace"] = "session",
        owner: str | None = None,
    ) -> int:
        raise AssertionError("hooks writes no state")

    def stage_event(self, event_type: str, payload: Mapping[str, object]) -> None:
        raise AssertionError("hooks stages no events")

    def read_events(self, *, after_sequence: int = 0, limit: int = 100, include_payload: bool = True) -> tuple[EventView, ...]:
        raise AssertionError("hooks reads no events")


def _action_command(payload: dict[str, object]) -> list[str]:
    return [sys.executable, "-c", _EMIT_ARGV, json.dumps(payload)]


def _marker_command(marker: Path, payload: dict[str, object] | None = None) -> list[str]:
    code = "import json, pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ran'); print(json.dumps(json.loads(sys.argv[2])))"
    return [sys.executable, "-c", code, str(marker), json.dumps({"action": "continue"} if payload is None else payload)]


def _surface_command(marker: Path, payload: dict[str, object] | None = None) -> list[str]:
    """A command that records the lifecycle environment the executor handed it."""
    code = (
        "import json, os, pathlib, sys; "
        "pathlib.Path(sys.argv[1]).write_text(os.environ['VOIDCODE_HOOK_SURFACE'] + '\\n' + os.environ['VOIDCODE_HOOK_PAYLOAD_JSON']); "
        "print(json.dumps(json.loads(sys.argv[2])))"
    )
    return [sys.executable, "-c", code, str(marker), json.dumps({"action": "continue"} if payload is None else payload)]


def _recorded_surface(marker: Path) -> tuple[str, dict[str, object]]:
    surface, payload_json = marker.read_text(encoding="utf-8").split("\n", 1)
    return surface, json.loads(payload_json)


def _lifecycle(phase: Literal["start", "end"]) -> RunLifecycle:
    return RunLifecycle(
        phase=phase,
        session_id="session-1",
        run_id="run-1",
        logical_turn="turn-1",
        status="completed" if phase == "end" else "",
    )


def _fail_command(message: str, *, code: int = 3) -> list[str]:
    return [sys.executable, "-c", f"import sys; sys.stderr.write({message!r}); sys.exit({code})"]


def _malformed_command() -> list[str]:
    return [sys.executable, "-c", "print('{not json')"]


def _slow_command(seconds: float) -> list[str]:
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def _quiet_command() -> list[str]:
    return [sys.executable, "-c", "pass"]


def _intent(tool: str = "write") -> ToolIntent:
    return ToolIntent(tool_name=tool, tool_call_id="call-1", arguments={"path": "note.txt"})


def _outcome(tool: str = "write") -> ToolOutcome:
    return ToolOutcome(tool_name=tool, tool_call_id="call-1", status="ok", text="wrote note", arguments={"path": "note.txt"})


def _context(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="session-1",
        run_id="run-1",
        invocation_id="inv-1",
        revision_id="rev-1",
        actor="model",
        logical_turn="turn-1",
    )


def test_config_parses_the_legacy_argv_shape_and_rejects_the_rest() -> None:
    default = parse_hooks_config(None)
    assert default.enabled is True
    assert default.timeout_seconds == 30.0
    assert default.pre_tool == () and default.post_tool == ()

    parsed = parse_hooks_config(
        {
            "timeout_seconds": 2.5,
            "pre_tool": [["gate", "--strict"], ["gate"]],
            "pre_tool_match": ["write*", "edit"],
            "post_tool": [["note"]],
            "post_tool_match": ["write"],
        }
    )
    assert parsed.timeout_seconds == 2.5
    assert parsed.pre_tool == (("gate", "--strict"), ("gate",))
    assert parsed.pre_tool_match == ("write*", "edit")
    assert parsed.post_tool == (("note",),)
    assert parsed.post_tool_match == ("write",)

    with pytest.raises(ValueError, match="plugin hooks config has unsupported keys"):
        parse_hooks_config({"failure_mode": "fail"})
    with pytest.raises(ValueError, match="field 'enabled' must be a boolean"):
        parse_hooks_config({"enabled": "yes"})
    with pytest.raises(ValueError, match="field 'timeout_seconds' must be a positive number"):
        parse_hooks_config({"timeout_seconds": 0})
    with pytest.raises(ValueError, match="field 'timeout_seconds' must be a positive number"):
        parse_hooks_config({"timeout_seconds": float("nan")})
    with pytest.raises(ValueError, match="field 'timeout_seconds' must be at most 600 seconds"):
        parse_hooks_config({"timeout_seconds": MAX_TIMEOUT_SECONDS + 1})
    with pytest.raises(ValueError, match="field 'pre_tool' must be an array of commands"):
        parse_hooks_config({"pre_tool": "gate --strict"})
    with pytest.raises(ValueError, match="field 'pre_tool' must contain non-empty string arrays"):
        parse_hooks_config({"pre_tool": [[]]})
    with pytest.raises(ValueError, match="field 'pre_tool' must contain non-empty string arrays"):
        parse_hooks_config({"pre_tool": [[""]]})
    with pytest.raises(ValueError, match="field 'post_tool_match' must be an array of strings"):
        parse_hooks_config({"post_tool_match": "write"})
    with pytest.raises(ValueError, match="field 'post_tool_match' must contain non-empty strings"):
        parse_hooks_config({"post_tool_match": [" "]})

    # The empty list is the documented "no commands" form, not an error.
    assert parse_hooks_config({"pre_tool": [], "post_tool_match": []}).pre_tool == ()


def test_config_parses_the_session_lifecycle_commands() -> None:
    default = parse_hooks_config(None)
    assert default.on_session_start == () and default.on_session_end == ()

    parsed = parse_hooks_config({"session_start": [["welcome"]], "session_end": [["farewell"], ["farewell", "--strict"]]})
    assert parsed.on_session_start == (("welcome",),)
    assert parsed.on_session_end == (("farewell",), ("farewell", "--strict"))

    with pytest.raises(ValueError, match="field 'session_end' must contain non-empty string arrays"):
        parse_hooks_config({"session_end": [[""]]})


def test_lifecycle_runs_the_configured_surface_with_the_legacy_environment(tmp_path: Path) -> None:
    start_marker = tmp_path / "start-surface.txt"
    end_marker = tmp_path / "end-surface.txt"
    hooks = ToolHooks(
        parse_hooks_config(
            {
                "session_start": [_surface_command(start_marker)],
                "session_end": [_surface_command(end_marker, {"guidance": "run ended"})],
            }
        )
    )
    assert hooks.lifecycle(_lifecycle("start"), _context(tmp_path), _NoServices()) is None
    assert hooks.lifecycle(_lifecycle("end"), _context(tmp_path), _NoServices()) == "run ended"

    start_surface, start_payload = _recorded_surface(start_marker)
    assert start_surface == "session_start"
    assert start_payload["phase"] == "start" and start_payload["run_id"] == "run-1"
    end_surface, end_payload = _recorded_surface(end_marker)
    assert end_surface == "session_end"
    assert end_payload["session_status"] == "completed"


def test_lifecycle_note_carries_diagnostics_and_reports_a_broken_command(tmp_path: Path) -> None:
    reported = ToolHooks(parse_hooks_config({"session_start": [_action_command({"diagnostic": "env checked", "guidance": "welcome"})]}))
    assert reported.lifecycle(_lifecycle("start"), _context(tmp_path), _NoServices()) == "welcome\nenv checked"

    failing = ToolHooks(parse_hooks_config({"session_end": [_fail_command("end hook exploded")]}))
    note = failing.lifecycle(_lifecycle("end"), _context(tmp_path), _NoServices())
    assert note is not None
    assert "lifecycle hook failed for session_end" in note


def test_lifecycle_surfaces_without_commands_run_nothing(tmp_path: Path) -> None:
    marker = tmp_path / "never.txt"
    off = ToolHooks(parse_hooks_config({"enabled": False, "session_start": [_marker_command(marker)], "session_end": [_marker_command(marker)]}))
    assert off.lifecycle(_lifecycle("start"), _context(tmp_path), _NoServices()) is None
    assert off.lifecycle(_lifecycle("end"), _context(tmp_path), _NoServices()) is None
    assert not marker.exists()

    bare = ToolHooks(parse_hooks_config(None))
    assert bare.lifecycle(_lifecycle("start"), _context(tmp_path), _NoServices()) is None
    assert bare.lifecycle(_lifecycle("end"), _context(tmp_path), _NoServices()) is None
    assert not marker.exists()


def test_match_filter_selects_which_tools_a_surface_sees(tmp_path: Path) -> None:
    marker = tmp_path / "gate-ran.txt"
    hooks = ToolHooks(parse_hooks_config({"pre_tool": [_marker_command(marker)], "pre_tool_match": ["write*"]}))
    assert hooks.pre_tool(_intent("read_file"), _context(tmp_path), _NoServices()) is None
    assert not marker.exists(), "an unmatched tool never runs the gate command"
    assert hooks.pre_tool(_intent("write_file"), _context(tmp_path), _NoServices()) is None
    assert marker.read_text(encoding="utf-8") == "ran"

    note = tmp_path / "note-ran.txt"
    posting = ToolHooks(parse_hooks_config({"post_tool": [_marker_command(note)], "post_tool_match": ["write_file"]}))
    assert posting.post_tool(_outcome("read_file"), _context(tmp_path), _NoServices()) is None
    assert not note.exists()
    assert posting.post_tool(_outcome("write_file"), _context(tmp_path), _NoServices()) is None
    assert note.read_text(encoding="utf-8") == "ran"


def test_gate_denies_with_the_hook_diagnostic_and_allows_everything_else(tmp_path: Path) -> None:
    denying = ToolHooks(parse_hooks_config({"pre_tool": [_action_command({"action": "cancel", "diagnostic": "no writes today"})]}))
    reason = denying.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert reason is not None
    assert "no writes today" in reason
    assert "write" in reason

    allowing = ToolHooks(parse_hooks_config({"pre_tool": [_action_command({"action": "continue"})]}))
    assert allowing.pre_tool(_intent("write"), _context(tmp_path), _NoServices()) is None
    assert ToolHooks(parse_hooks_config({"pre_tool": [_quiet_command()]})).pre_tool(_intent("write"), _context(tmp_path), _NoServices()) is None

    # A cancel without a diagnostic still denies, with the legacy fallback text.
    bare = ToolHooks(parse_hooks_config({"pre_tool": [_action_command({"action": "cancel"})]}))
    bare_reason = bare.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert bare_reason is not None and "cancelled by pre-tool hook" in bare_reason


def test_a_broken_gate_denies_and_never_allows(tmp_path: Path) -> None:
    broken = ToolHooks(parse_hooks_config({"pre_tool": [_fail_command("gate exploded")]}))
    failure = broken.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert failure is not None
    assert "pre-hook failed" in failure and "non-zero exit status 3" in failure
    assert "stderr:\ngate exploded" in failure

    malformed = ToolHooks(parse_hooks_config({"pre_tool": [_malformed_command()]}))
    malformed_reason = malformed.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert malformed_reason is not None and "malformed JSON" in malformed_reason

    timed_out = ToolHooks(parse_hooks_config({"timeout_seconds": 0.05, "pre_tool": [_slow_command(1)]}))
    timeout_reason = timed_out.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert timeout_reason is not None and "timed out" in timeout_reason


def test_note_appends_guidance_and_reports_post_failures_visibly(tmp_path: Path) -> None:
    guided = ToolHooks(parse_hooks_config({"post_tool": [_action_command({"action": "continue", "guidance": "file formatted"})]}))
    assert guided.post_tool(_outcome("write"), _context(tmp_path), _NoServices()) == "file formatted"

    quiet = ToolHooks(parse_hooks_config({"post_tool": [_quiet_command()]}))
    assert quiet.post_tool(_outcome("write"), _context(tmp_path), _NoServices()) is None

    # Fail open: a post-tool hook can never fail the write it observes, but a
    # broken note is visible and carries the command's bounded stderr.
    broken = ToolHooks(parse_hooks_config({"post_tool": [_fail_command("note exploded")]}))
    broken_note = broken.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert broken_note is not None
    assert "post-hook failed" in broken_note and "non-zero exit status 3" in broken_note
    assert "stderr:\nnote exploded" in broken_note

    malformed = ToolHooks(parse_hooks_config({"post_tool": [_malformed_command()]}))
    malformed_note = malformed.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert malformed_note is not None and "malformed JSON" in malformed_note

    timed_out = ToolHooks(parse_hooks_config({"timeout_seconds": 0.05, "post_tool": [_slow_command(1)]}))
    timeout_note = timed_out.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert timeout_note is not None and "timed out" in timeout_note

    long_note = ToolHooks(parse_hooks_config({"post_tool": [_action_command({"guidance": "x" * (MAX_NOTE_CHARACTERS * 2)})]}))
    note = long_note.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert note is not None and len(note) == MAX_NOTE_CHARACTERS + len("[truncated]") and note.endswith("[truncated]")

    long_stderr = ToolHooks(parse_hooks_config({"post_tool": [_fail_command("e" * 5000)]}))
    stderr_note = long_stderr.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert stderr_note is not None
    assert len(stderr_note) <= MAX_NOTE_CHARACTERS + len("[truncated]")
    assert stderr_note.endswith("[truncated]")


def test_post_failure_keeps_earlier_guidance_in_the_same_surface(tmp_path: Path) -> None:
    hooks = ToolHooks(
        parse_hooks_config(
            {
                "post_tool": [
                    _action_command({"action": "continue", "guidance": "first note"}),
                    _fail_command("second exploded"),
                ]
            }
        )
    )

    note = hooks.post_tool(_outcome("write"), _context(tmp_path), _NoServices())
    assert note is not None
    assert note.startswith("first note")
    assert "second exploded" in note


def test_pre_denial_uses_only_the_cancelling_event_and_is_bounded(tmp_path: Path) -> None:
    earlier = _action_command({"action": "continue", "diagnostic": "earlier info", "guidance": "earlier guidance"})
    cancel_without_text = _action_command({"action": "cancel"})
    hooks = ToolHooks(parse_hooks_config({"pre_tool": [earlier, cancel_without_text]}))

    reason = hooks.pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert reason is not None
    assert "cancelled by pre-tool hook" in reason
    assert "earlier" not in reason

    huge = _action_command({"action": "cancel", "diagnostic": "x" * (MAX_NOTE_CHARACTERS * 2)})
    huge_reason = ToolHooks(parse_hooks_config({"pre_tool": [huge]})).pre_tool(_intent("write"), _context(tmp_path), _NoServices())
    assert huge_reason is not None
    assert len(huge_reason) <= MAX_NOTE_CHARACTERS + len("[truncated]")
    assert huge_reason.endswith("[truncated]")


def test_registration_wildcards_so_configured_globs_reach_the_executor() -> None:
    plugin = create_plugin(
        {
            "pre_tool": [["gate"]],
            "pre_tool_match": ["write*"],
            "post_tool": [["note"]],
            "post_tool_match": ["edit*"],
        }
    )

    assert plugin.pre_tool_match == ("*",)
    assert plugin.post_tool_match == ("*",)

    disabled = create_plugin({"enabled": False, "pre_tool": [["gate"]], "pre_tool_match": ["write*"]})
    assert disabled.pre_tool is None


def test_tool_hooks_receive_the_bounded_payload_environment(tmp_path: Path) -> None:
    recorder = tmp_path / "payload.json"
    record = (
        "import json, os, pathlib, sys; "
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
        "'surface': os.environ['VOIDCODE_HOOK_SURFACE'], "
        "'session': os.environ['VOIDCODE_SESSION_ID'], "
        "'payload': json.loads(os.environ['VOIDCODE_HOOK_PAYLOAD_JSON'])})); "
        "print('{}')"
    )
    command = [sys.executable, "-c", record, str(recorder)]
    hooks = ToolHooks(parse_hooks_config({"pre_tool": [command], "post_tool": [command]}))

    assert hooks.pre_tool(_intent("write"), _context(tmp_path), _NoServices()) is None
    pre = json.loads(recorder.read_text(encoding="utf-8"))
    assert pre["surface"] == "pre_tool"
    assert pre["session"] == "session-1"
    assert pre["payload"] == {
        "arguments": {"path": "note.txt"},
        "arguments_truncated": False,
        "phase": "pre",
        "session_id": "session-1",
        "tool_call_id": "call-1",
        "tool_name": "write",
    }

    assert hooks.post_tool(_outcome("write"), _context(tmp_path), _NoServices()) is None
    post = json.loads(recorder.read_text(encoding="utf-8"))
    assert post["surface"] == "post_tool"
    assert post["payload"]["status"] == "ok"
    assert post["payload"]["result"] == "wrote note"
    assert post["payload"]["result_truncated"] is False


def test_disabled_config_runs_no_hook_command(tmp_path: Path) -> None:
    ran = tmp_path / "ran.txt"
    hooks = ToolHooks(
        parse_hooks_config(
            {
                "enabled": False,
                "pre_tool": [_marker_command(ran, {"action": "cancel", "diagnostic": "blocked"})],
                "post_tool": [_marker_command(ran)],
            }
        )
    )
    assert hooks.pre_tool(_intent("write"), _context(tmp_path), _NoServices()) is None
    assert hooks.post_tool(_outcome("write"), _context(tmp_path), _NoServices()) is None
    assert not ran.exists()


def test_tool_rule_groups_config_validation() -> None:
    parsed = parse_hooks_config(
        {
            "pre_tool_rules": [
                {
                    "tools": ["edit", "write"],
                    "paths": ["./src/**/*.py", "pyproject.toml"],
                    "arguments": {"mode": ["replace", "create"]},
                    "commands": [["ruff", "check"]],
                }
            ],
            "post_tool_rules": [{"paths": ["src/**/*.ts"], "commands": [["tsc", "--noEmit"]]}],
        }
    )
    assert len(parsed.pre_tool_rules) == 1
    assert parsed.pre_tool_rules[0].paths == ("src/**/*.py", "pyproject.toml")
    assert parsed.pre_tool_rules[0].arguments == (("mode", ("replace", "create")),)
    assert len(parsed.post_tool_rules) == 1

    with pytest.raises(ValueError, match="pre_tool_rules.commands"):
        parse_hooks_config({"pre_tool_rules": [{"tools": ["write"]}]})
    with pytest.raises(ValueError, match="pre_tool_rules.unknown"):
        parse_hooks_config({"pre_tool_rules": [{"commands": [["true"]], "unknown": 1}]})
    with pytest.raises(ValueError, match="post_tool_rules.arguments.command"):
        parse_hooks_config({"post_tool_rules": [{"commands": [["true"]], "arguments": {"command": []}}]})


def test_tool_rule_groups_match_paths_arguments_and_exclude_non_matching(tmp_path: Path) -> None:
    py_marker = tmp_path / "py-hook.txt"
    bash_marker = tmp_path / "bash-hook.txt"
    hooks = ToolHooks(
        parse_hooks_config(
            {
                "pre_tool_rules": [
                    {
                        "tools": ["write", "edit*"],
                        "paths": ["src/**/*.py"],
                        "commands": [_marker_command(py_marker, {"action": "cancel", "diagnostic": "python blocked"})],
                    },
                    {
                        "tools": ["bash"],
                        "arguments": {"command": ["git push*", "rm -rf *"], "readonly": ["false"]},
                        "commands": [_marker_command(bash_marker, {"action": "cancel", "diagnostic": "dangerous shell"})],
                    },
                ]
            }
        )
    )
    ctx = _context(tmp_path)

    # Non-matching extension does not trigger path-scoped rule
    assert hooks.pre_tool(ToolIntent("write", "c1", {"path": "README.md"}), ctx, _NoServices()) is None
    assert not py_marker.exists()

    # Tool without path arguments does not trigger path-scoped rule
    assert hooks.pre_tool(ToolIntent("edit", "c2", {"content": "hello"}), ctx, _NoServices()) is None
    assert not py_marker.exists()

    # Path traversal outside workspace does not trigger workspace-relative glob
    assert hooks.pre_tool(ToolIntent("write", "c3", {"path": "/etc/passwd.py"}), ctx, _NoServices()) is None
    assert not py_marker.exists()

    # Matching nested POSIX path triggers pre-tool block
    reason = hooks.pre_tool(ToolIntent("write", "c4", {"path": "src/pkg/mod.py"}), ctx, _NoServices())
    assert reason is not None and "python blocked" in reason
    assert py_marker.read_text(encoding="utf-8") == "ran"

    # Multi-key AND argument rule skips when readonly=true, blocks when readonly=false
    assert hooks.pre_tool(ToolIntent("bash", "c5", {"command": "git push origin", "readonly": True}), ctx, _NoServices()) is None
    assert not bash_marker.exists()
    blocked_bash = hooks.pre_tool(ToolIntent("bash", "c6", {"command": "git push origin", "readonly": False}), ctx, _NoServices())
    assert blocked_bash is not None and "dangerous shell" in blocked_bash
    assert bash_marker.read_text(encoding="utf-8") == "ran"


def test_post_tool_rules_append_guidance_and_combine_with_legacy(tmp_path: Path) -> None:
    legacy_marker = tmp_path / "legacy.txt"
    rule_marker = tmp_path / "rule.txt"
    hooks = ToolHooks(
        parse_hooks_config(
            {
                "post_tool": [_marker_command(legacy_marker, {"action": "continue", "guidance": "legacy-note"})],
                "post_tool_match": ["write"],
                "post_tool_rules": [
                    {
                        "paths": ["src/**/*.py"],
                        "commands": [_marker_command(rule_marker, {"action": "continue", "guidance": "py-note"})],
                    }
                ],
            }
        )
    )
    ctx = _context(tmp_path)
    out = hooks.post_tool(ToolOutcome("write", "c1", "ok", "done", {"path": "src/app.py"}), ctx, _NoServices())
    assert out is not None
    assert "legacy-note" in out and "py-note" in out
    assert legacy_marker.exists() and rule_marker.exists()

    legacy_marker.unlink()
    rule_marker.unlink()
    out_md = hooks.post_tool(ToolOutcome("write", "c2", "ok", "done", {"path": "README.md"}), ctx, _NoServices())
    assert out_md == "legacy-note"
    assert legacy_marker.exists() and not rule_marker.exists()
