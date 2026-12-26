"""Unit tests for headless ``voidcode run`` flags: ``--approval-mode``, ``--ephemeral``, ``--bare``, and parked waiting exits."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import get_args

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode import cli
from voidcode._cli_schema import CLI_SPEC
from voidcode._paths import state_directory
from voidcode.bootstrap import APPROVAL_MODES, BARE_DISABLED_PLUGIN_IDS, open_core
from voidcode.config import CONFIG_FILE_NAME, PolicyConfig, dumps_toml
from voidcode.core.engine import CoreResult
from voidcode.core.storage.store import SessionStatus


def _write_config(
    workspace: Path,
    port: int,
    *,
    approval_mode: str = "ask",
    enable_customizations: bool = False,
) -> str:
    plugins = bundled_plugin_config()
    plugins["providers"] = {"enabled": True}
    plugins["files"] = {"enabled": True}
    plugins["exec"] = {"enabled": True}
    if enable_customizations:
        for plugin_id in BARE_DISABLED_PLUGIN_IDS:
            plugins[plugin_id] = {"enabled": True}
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": approval_mode, "read_only": False},
        "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{port}/v1"}},
        "plugins": plugins,
    }
    text = dumps_toml(cfg)
    (workspace / CONFIG_FILE_NAME).write_text(text, encoding="utf-8")
    return text


def _run_main(*arguments: str) -> tuple[int, str, str]:
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(list(arguments))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    return code, stdout.getvalue(), stderr.getvalue()


def _tool_turn(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        },
        finish="tool_calls",
    )


class _FailOnReadStdin:
    """Non-TTY stdin guard that fails immediately if any code tries to read interactively."""

    def isatty(self) -> bool:
        return False

    def readable(self) -> bool:
        return False

    def read(self, _size: int = -1) -> str:
        raise AssertionError("headless run must not read from unavailable stdin")

    def readline(self, _size: int = -1) -> str:
        raise AssertionError("headless run must not read stdin when PROMPT is provided")


def test_approval_mode_choices_match_policy_config_and_reject_unknown() -> None:
    expected = get_args(PolicyConfig.model_fields["approval_mode"].annotation)
    assert APPROVAL_MODES == expected
    run_spec = next(cmd for cmd in CLI_SPEC.subcommands if cmd.name == "run")
    approval_opt = next(opt for opt in run_spec.options if "--approval-mode" in opt.flags)
    assert approval_opt.choices == expected

    code, _stdout, stderr = _run_main("run", "--approval-mode", "auto", "hi")
    assert code == 2
    assert "invalid choice" in stderr


def test_ephemeral_rejects_conflicting_flags_and_workspace_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"

    for extra_args in (
        ("--session", "s1"),
        ("--continue",),
        ("--state-dir", str(state)),
    ):
        code, _stdout, stderr = _run_main("-C", str(workspace), "run", "--ephemeral", *extra_args, "hi")
        assert code == 2, (extra_args, stderr)
        assert "--ephemeral cannot be used with" in stderr

    inside_tmp = workspace / "tmp-inside"
    inside_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(inside_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    code, stdout, _stderr = _run_main("-C", str(workspace), "run", "--ephemeral", "hi")
    assert code == 1
    payload = json.loads(stdout)
    assert "outside the workspace" in payload["error"]
    assert list(inside_tmp.iterdir()) == []


def test_ephemeral_runs_in_temp_state_dir_and_cleans_up_on_success_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    xdg_state = tmp_path / "xdg-state"
    ephemeral_root = tmp_path / "ephemeral-root"
    ephemeral_root.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))
    monkeypatch.setenv("TMPDIR", str(ephemeral_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    with loopback_server([openai_response(message={"role": "assistant", "content": "ephemeral ok"}, finish="stop")]) as server:
        _write_config(workspace, server.server_port, approval_mode="ask")
        code, stdout, stderr = _run_main("-C", str(workspace), "run", "--ephemeral", "say hi")
        assert code == 0, (stdout, stderr)
        payload = json.loads(stdout)
        assert payload["status"] == "completed"
        assert payload["output"] == "ephemeral ok"
        assert payload["state_retained"] is False

    assert list(ephemeral_root.iterdir()) == []
    assert not state_directory(workspace).exists()

    # Error exit still cleans up the temporary directory.
    (workspace / CONFIG_FILE_NAME).write_text("[broken", encoding="utf-8")
    code_err, stdout_err, _stderr_err = _run_main("-C", str(workspace), "run", "--ephemeral", "say hi")
    assert code_err == 1
    assert json.loads(stdout_err)["status"] == "failed"
    assert list(ephemeral_root.iterdir()) == []


def test_approval_mode_overrides_config_without_mutating_toml_and_refuses_recorded_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    ephemeral_root = tmp_path / "ephemeral-root"
    ephemeral_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(ephemeral_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    turn = 0

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        nonlocal turn
        turn += 1
        if turn == 1:
            return _tool_turn("w1", "write", {"path": "ci.txt", "content": "written\n"})
        return openai_response(message={"role": "assistant", "content": "wrote ci.txt"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        original_toml = _write_config(workspace, server.server_port, approval_mode="ask")

        code, stdout, stderr = _run_main("-C", str(workspace), "run", "--ephemeral", "--approval-mode", "yolo", "write ci.txt")
        assert code == 0, (stdout, stderr)
        payload = json.loads(stdout)
        assert payload["status"] == "completed"
        assert (workspace / "ci.txt").read_text(encoding="utf-8") == "written\n"
        assert (workspace / CONFIG_FILE_NAME).read_text(encoding="utf-8") == original_toml

        # Matching an existing recorded revision succeeds; contradicting it fails visibly.
        with open_core(workspace, state_dir=state) as core:
            assert core.config.policy.approval_mode == "ask"
        with open_core(workspace, state_dir=state, approval_mode="ask") as core:
            assert core.config.policy.approval_mode == "ask"
        with pytest.raises(ValueError, match="differs from the recorded revision"):
            open_core(workspace, state_dir=state, approval_mode="yolo")
        assert (workspace / CONFIG_FILE_NAME).read_text(encoding="utf-8") == original_toml


def test_bare_disables_customization_plugins_and_discovery_without_mutating_toml(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bare_state = tmp_path / "bare-state"
    full_state = tmp_path / "full-state"

    local_plugin = workspace / ".voidcode" / "plugins" / "local_probe"
    local_plugin.mkdir(parents=True)
    (local_plugin / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\ndef create_plugin(_config=None):\n    return Plugin()\n",
        encoding="utf-8",
    )

    with loopback_server([]) as server:
        original_toml = _write_config(workspace, server.server_port, approval_mode="yolo", enable_customizations=True)

        with open_core(workspace, state_dir=bare_state, bare=True) as core:
            admitted = core.plugin_runtime.plugin_ids
            for plugin_id in BARE_DISABLED_PLUGIN_IDS:
                assert plugin_id not in admitted
            assert "local_probe" not in admitted
            assert "files" in admitted
            assert "exec" in admitted
            assert "providers" in admitted
        assert (workspace / CONFIG_FILE_NAME).read_text(encoding="utf-8") == original_toml

        # Reopening an existing state dir whose revision already admits customization plugins refuses visibly.
        with open_core(workspace, state_dir=full_state) as core:
            assert {"hooks", "skills", "mcp", "local_probe"} <= set(core.plugin_runtime.plugin_ids)
        with pytest.raises(ValueError, match="--bare requires a fresh state directory"):
            open_core(workspace, state_dir=full_state, bare=True)


def test_nontty_run_parked_on_approval_or_ask_exits_nonzero_without_reading_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    ephemeral_root = tmp_path / "ephemeral-root"
    ephemeral_root.mkdir()
    monkeypatch.setattr(sys, "stdin", _FailOnReadStdin())
    monkeypatch.setenv("TMPDIR", str(ephemeral_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    with loopback_server([_tool_turn("w1", "write", {"path": "blocked.txt", "content": "no\n"})]) as server:
        _write_config(workspace, server.server_port, approval_mode="ask")

        # Default piped JSON mode exits 2 with valid JSON on stdout and resume command on stderr.
        code_json, stdout_json, stderr_json = _run_main("-C", str(workspace), "--state-dir", str(state), "run", "write file")
        assert code_json == 2, (stdout_json, stderr_json)
        payload = json.loads(stdout_json)
        assert payload["status"] == "waiting"
        assert payload["pending_approval"] is not None
        hint = next(line for line in stderr_json.splitlines() if line.startswith("Approval needed"))
        copied = shlex.split(hint.split(": ", 1)[1])
        assert copied[:6] == ["voidcode", "--workspace", str(workspace.resolve()), "--state-dir", str(state.resolve()), "resume"]
        assert "--approval-request-id" in stderr_json
        assert not (workspace / "blocked.txt").exists()

    # Ephemeral waiting run also exits 2, warns that temp state is deleted, and cleans up.
    with loopback_server([_tool_turn("w2", "write", {"path": "blocked.txt", "content": "no\n"})]) as server:
        _write_config(workspace, server.server_port, approval_mode="ask")
        code_eph, stdout_eph, stderr_eph = _run_main("-C", str(workspace), "run", "--ephemeral", "write file")
        assert code_eph == 2, (stdout_eph, stderr_eph)
        payload = json.loads(stdout_eph)
        assert payload["status"] == "waiting"
        assert payload["state_retained"] is False
        assert "without --ephemeral" in stderr_eph
        assert "cannot be resumed" in stderr_eph
        assert "voidcode resume" not in stderr_eph and "--approval-mode" not in stderr_eph
    assert list(ephemeral_root.iterdir()) == []

    # Nested pending_ask.request.request_id produces an actionable answer-ask hint in both JSON and text modes.
    from voidcode._cli_commands import _emit_waiting_notice
    from voidcode._cli_render import render_run_result_human

    parked_ask = CoreResult(
        session_id="sess-ask",
        run_id="run-ask",
        revision_id="rev-ask",
        status=SessionStatus.WAITING,
        pending_ask={"request": {"request_id": "ask-123"}},
    )
    err_buf = StringIO()
    with redirect_stderr(err_buf):
        _emit_waiting_notice(parked_ask, mode="json", quiet=False, ephemeral=False)
    assert "voidcode rpc answer-ask sess-ask ask-123" in err_buf.getvalue()
    assert "--expected-revision rev-ask" in err_buf.getvalue()

    # Text mode: the human renderer owns the hint; the notice does not duplicate it.
    text_buf = StringIO()
    with redirect_stderr(text_buf):
        _emit_waiting_notice(parked_ask, mode="text", quiet=False, ephemeral=False)
    assert text_buf.getvalue() == ""
    _, footer = render_run_result_human(parked_ask.as_payload())
    assert footer is not None
    assert "voidcode rpc answer-ask sess-ask ask-123" in footer
    assert "--expected-revision rev-ask" in footer


@pytest.mark.parametrize("flags", [("--text",), ("--text", "--quiet"), ("--json", "--quiet", "--stream-jsonl")])
def test_ephemeral_waiting_notice_is_not_a_resume_command_or_quiet_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ephemeral_root = tmp_path / "ephemeral"
    ephemeral_root.mkdir()
    monkeypatch.setattr(sys, "stdin", _FailOnReadStdin())
    monkeypatch.setenv("TMPDIR", str(ephemeral_root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    with loopback_server([_tool_turn("w1", "write", {"path": "blocked.txt", "content": "no"})]) as server:
        _write_config(workspace, server.server_port, approval_mode="ask")
        code, stdout, stderr = _run_main("-C", str(workspace), "run", "--ephemeral", *flags, "write a file")
        assert code == 2, (stdout, stderr)
        assert "cannot be resumed" in stderr and "without --ephemeral" in stderr
        assert "voidcode resume" not in stderr
        assert "--approval-mode" not in stderr
        if "--stream-jsonl" in flags:
            terminal = json.loads(stdout.splitlines()[-1])
            assert terminal["type"] == "run_result"
            assert terminal["result"]["status"] == "waiting"
            assert terminal["result"]["state_retained"] is False
        assert len(server.requests) == 1
    assert list(ephemeral_root.iterdir()) == []
    assert not (workspace / "blocked.txt").exists()


def test_ephemeral_step_limit_does_not_suggest_resuming_deleted_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ephemeral_root = tmp_path / "ephemeral"
    ephemeral_root.mkdir()
    monkeypatch.setattr(sys, "stdin", _FailOnReadStdin())
    monkeypatch.setenv("TMPDIR", str(ephemeral_root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    with loopback_server([_tool_turn("r1", "read", {"path": "voidcode.toml"})]) as server:
        _write_config(workspace, server.server_port, approval_mode="ask")
        code, stdout, stderr = _run_main("-C", str(workspace), "--text", "run", "--ephemeral", "--max-steps", "1", "read")
        assert code == 1, (stdout, stderr)
        assert "Limit reached" in stderr
        assert "cannot be resumed" in stderr
        assert "voidcode resume" not in stderr
        assert len(server.requests) == 1
    assert list(ephemeral_root.iterdir()) == []


def test_invalid_run_cannot_admit_approval_override_before_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    yolo_workspace = tmp_path / "yolo-workspace"
    yolo_workspace.mkdir()
    yolo_state = tmp_path / "yolo-state"

    def handler(payload: dict[str, object], index: int) -> dict[str, object]:
        messages = payload.get("messages", [])
        if isinstance(messages, list) and any(isinstance(message, dict) and message.get("role") == "tool" for message in messages):
            return openai_response(message={"role": "assistant", "content": "DONE"}, finish="stop")
        return _tool_turn(f"write-{index}", "write", {"path": "proof.txt", "content": "loopback only\n"})

    def run(workspace: Path, state: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), *args],
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )

    with loopback_server([]) as server:
        server.before_reply = handler
        original_toml = _write_config(workspace, server.server_port, approval_mode="ask")
        _write_config(yolo_workspace, server.server_port, approval_mode="ask")
        invalid = [
            (["--json", "run", "--max-steps", "0", "probe"], "", "max_steps"),
            (["--text", "run", "--root-action-budget", "-1", "probe"], "", "root_action_budget"),
            (["run", "--stream-jsonl", "--root-action-budget", str(2**63), "probe"], "", "root_action_budget"),
            (["--json", "run", "--session", "invalid/session", "probe"], "", "String should match pattern"),
            (["--text", "run", "--session", "", "probe"], "", "String should have at least 1 character"),
            (["run", "--stream-jsonl", "--session", "x" * 129, "probe"], "", "String should have at most 128 characters"),
            (["--json", "run", "   "], "", "prompt must be nonempty"),
            (["run", "--stream-jsonl", "-"], "中" * 22000, "prompt must be within"),
        ]
        for arguments, stdin, expected_error in invalid:
            result = run(workspace, state, *arguments, "--approval-mode", "yolo", stdin=stdin)
            assert result.returncode == 1, (arguments, result.stdout, result.stderr)
            if "--stream-jsonl" in arguments:
                [terminal] = [json.loads(line) for line in result.stdout.splitlines()]
                assert terminal["type"] == "run_result"
                assert terminal["result"]["status"] == "failed" and expected_error in terminal["result"]["error"]
            elif "--text" in arguments:
                assert not result.stdout and expected_error in result.stderr
            else:
                payload = json.loads(result.stdout)
                assert payload["status"] == "failed" and expected_error in payload["error"]
            assert not state.exists() and server.requests == []
            assert not (workspace / "proof.txt").exists()
            assert (workspace / CONFIG_FILE_NAME).read_text(encoding="utf-8") == original_toml

        # The next ordinary run must admit the file's ask policy, not a rejected
        # yolo override. The actual provider's write request parks, without IO.
        ask = run(workspace, state, "--json", "run", "write local proof")
        assert ask.returncode == 2, (ask.stdout, ask.stderr)
        assert json.loads(ask.stdout)["status"] == "waiting"
        assert not (workspace / "proof.txt").exists() and len(server.requests) == 1

        # A valid explicit override in another fresh state retains its existing
        # behavior: the write executes once and the model observes the result.
        yolo = run(
            yolo_workspace,
            yolo_state,
            "--json",
            "run",
            "--approval-mode",
            "yolo",
            "--max-steps",
            "4",
            "--session",
            "valid_user%id",
            "write local proof",
        )
        assert yolo.returncode == 0, (yolo.stdout, yolo.stderr)
        result = json.loads(yolo.stdout)
        assert result["status"] == "completed" and result["session_id"] == "valid_user%id"
        assert (yolo_workspace / "proof.txt").read_text(encoding="utf-8") == "loopback only\n"
        assert len(server.requests) == 3


def test_windows_recovery_hint_uses_powershell_literal_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode._cli_render import render_recovery_hints

    monkeypatch.setattr(sys, "platform", "win32")
    hints = render_recovery_hints(
        {"session_id": "sid", "pending_ask": {"request": {"request_id": "rid"}}, "revision_id": "rev"},
        ("voidcode", "--workspace", r"C:\project's space", "--state-dir", r"C:\state & logs"),
    )
    assert hints["ask"] == (
        "Ask parked: voidcode --workspace 'C:\\project''s space' --state-dir 'C:\\state & logs' "
        "rpc answer-ask sid rid --values '{...}' --expected-revision rev"
    )
