"""Tests for the professional VoidCode CLI surface: human/JSON modes, ergonomics, doctor, export, and completions."""

from __future__ import annotations

import json
import sys
from io import StringIO
from pathlib import Path

import pytest

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode import cli
from voidcode.auth_store import AuthStore, auth_path
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native.credentials import ApiKeyCredential
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore

# Valid 1x1 transparent PNG
_MINI_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _seed_sessions(workspace: Path, state_dir: Path) -> tuple[str, str]:
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    s_old = "1111111111111111aaaaaaaaaaaaaaaa"
    s_new = "2222222222222222bbbbbbbbbbbbbbbb"
    with SqliteStore(state_dir / "voidcode.db") as store:
        rev = store.put_revision({"marker": "cli-pro"})
        store.record_workspace_revision(str(workspace.resolve()), rev)
        store.create_session(s_old, str(workspace.resolve()), rev)
        store.commit_staged(
            s_old,
            run_id="r-old",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "older question"}),),
            status=SessionStatus.IDLE,
        )
        store.create_session(s_new, str(workspace.resolve()), rev)
        store.commit_staged(
            s_new,
            run_id="r-new",
            revision_id=rev,
            events=(
                EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "latest prompt title"}),
                EventDraft(
                    EventType.MODEL_TURN,
                    "core",
                    "model",
                    {
                        "dispatch_sequence": 1,
                        "result": {"output": "Latest markdown answer.\n```python\nprint(1)\n```", "tool_calls": []},
                    },
                ),
            ),
            status=SessionStatus.IDLE,
        )
    return s_old, s_new


def _write_loopback_config(workspace: Path, port: int) -> None:
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{port}/v1"}},
        "plugins": {**bundled_plugin_config(), "providers": {"enabled": True}},
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")


def test_tty_auto_mode_switches_to_human_text_and_respects_json_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, state_dir = tmp_path / "ws", tmp_path / "state"
    _seed_sessions(workspace, state_dir)

    # Non-TTY default -> valid compact JSON
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "list"]) == 0
    non_tty_out = capsys.readouterr().out
    assert json.loads(non_tty_out)["sessions"]

    # TTY auto -> human table; --json forces JSON even on TTY
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "list"]) == 0
    tty_out = capsys.readouterr().out
    assert "SESSION" in tty_out and "latest prompt title" in tty_out

    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "--json", "session", "list"]) == 0
    forced_json = capsys.readouterr().out
    assert len(json.loads(forced_json)["sessions"]) == 2


def test_conflicting_output_flags_and_interactive_restore_flags(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(SystemExit) as exc1:
        cli.main(["-C", str(workspace), "--json", "--text", "session", "list"])
    assert exc1.value.code == 2

    with pytest.raises(SystemExit) as exc2:
        cli.main(["-C", str(workspace), "--session", "abc", "--continue"])
    assert exc2.value.code == 2

    with pytest.raises(SystemExit) as exc3:
        cli.main(["-C", str(workspace), "--continue", "session", "list"])
    assert exc3.value.code == 2

    with pytest.raises(SystemExit) as exc4:
        cli.main(["-C", str(workspace), "run", "--session", "abc", "--continue", "hi"])
    assert exc4.value.code == 2


def test_text_error_goes_to_stderr_not_stdout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "state"
    rc = cli.main(["-C", str(workspace), "--state-dir", str(state), "--text", "session", "show", "latest"])
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error" in captured.err and "no session found" in captured.err


def test_session_prefix_latest_and_export(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, state_dir = tmp_path / "ws", tmp_path / "state"
    s_old, s_new = _seed_sessions(workspace, state_dir)

    # `latest` resolves newest session
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "show", "latest", "--events"]) == 0
    shown_latest = json.loads(capsys.readouterr().out)
    assert shown_latest["session_id"] == s_new
    assert len(shown_latest["events"]) == 2

    # Unambiguous prefix resolves old session
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "show", "11111111"]) == 0
    shown_prefix = json.loads(capsys.readouterr().out)
    assert shown_prefix["session_id"] == s_old

    # Human show formatting
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "--text", "session", "show", "latest", "--events"]) == 0
    human_show = capsys.readouterr().out
    assert "Session" in human_show and "latest prompt title" in human_show

    # Export Markdown to stdout (--text mode emits raw Markdown directly)
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "--text", "session", "export", "latest", "--format", "md"]) == 0
    md_out = capsys.readouterr().out
    assert f"# Session `{s_new}`" in md_out
    assert "Latest markdown answer." in md_out

    # Export JSONL to file (--out) refuses overwriting existing targets
    out_file = tmp_path / "exports" / "transcript.jsonl"
    assert (
        cli.main(
            [
                "-C",
                str(workspace),
                "--state-dir",
                str(state_dir),
                "session",
                "export",
                "22222222",
                "--out",
                str(out_file),
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["format"] == "jsonl"
    assert receipt["path"] == str(out_file)
    lines = [json.loads(line) for line in out_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2

    # Overwrite refused visibly
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "export", "latest", "--out", str(out_file)]) == 1
    assert "already exists" in json.loads(capsys.readouterr().out)["error"]

    # Ambiguous prefix failure
    with SqliteStore(state_dir / "voidcode.db") as store:
        rev = store.workspace_current(str(workspace.resolve()))
        assert rev is not None
        store.create_session("2222222299999999cccccccccccccccc", str(workspace.resolve()), rev)
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "session", "show", "22222222"]) == 1
    assert "ambiguous session prefix" in json.loads(capsys.readouterr().out)["error"]


def test_run_continue_piped_stdin_images_and_text_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, state_dir = tmp_path / "ws", tmp_path / "state"
    workspace.mkdir()
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(_MINI_PNG)

    seen_images: list[int] = []
    seen_prompts: list[str] = []
    turn = 0

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        nonlocal turn
        turn += 1
        msgs = payload.get("messages", [])
        if isinstance(msgs, list):
            for msg in msgs:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    content = msg.get("content")
                    if isinstance(content, str):
                        seen_prompts.append(content)
                    elif isinstance(content, list):
                        text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
                        seen_prompts.append("".join(str(t) for t in text_parts))
                        img_parts = [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
                        seen_images.append(len(img_parts))
        if turn == 1:
            return openai_response(
                tool_calls=[
                    {
                        "id": "tc-1",
                        "type": "function",
                        "function": {"name": "read", "arguments": {"path": "voidcode.toml"}},
                    }
                ],
                finish="tool_calls",
            )
        return openai_response(message={"role": "assistant", "content": f"done-{turn}"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_loopback_config(workspace, server.server_port)

        # Invalid image is rejected before creating SQLite state
        rc_bad, out_bad, _ = run_cli(workspace, state_dir, "run", "hi", "-i", str(tmp_path / "missing.png"))
        assert rc_bad == 1
        assert "cannot open" in json.loads(out_bad)["error"]
        assert not (state_dir / "voidcode.db").exists()

        # First run with image + piped stdin (PROMPT omitted) + --text progress
        monkeypatch.setattr(sys, "stdin", StringIO("describe attached image"))
        rc1, out1, err1 = run_cli(workspace, state_dir, "--text", "run", "-i", str(img_path))
        assert rc1 == 0, (out1, err1)
        assert out1.strip() == "done-2"
        assert "read" in err1 and "session" in err1 and "completed" in err1
        # Two model turns in the first run both include the attached image message
        assert seen_images == [1, 1]

        # Second run with -c / --continue + --quiet
        monkeypatch.setattr(sys, "stdin", StringIO("follow up"))
        rc2, out2, err2 = run_cli(workspace, state_dir, "--text", "--quiet", "run", "-c")
        assert rc2 == 0, (out2, err2)
        assert out2.strip() == "done-3"
        assert err2 == ""


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], (None, False, None)),
        (["explain README"], (None, False, "explain README")),
        (["-c", "next prompt"], (None, True, "next prompt")),
        (["--session", "run", "next prompt"], ("run", False, "next prompt")),
        (["--session=doctor"], ("doctor", False, None)),
        (["--", "run"], (None, False, "run")),
        (["--", "--version"], (None, False, "--version")),
        (["next prompt", "-c"], (None, True, "next prompt")),
    ],
)
def test_interactive_launch_arguments_dispatch_without_subcommand_confusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str], expected: tuple[object, ...]
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seen: list[object] = []

    def fake_embedded(
        ws: Path,
        directory: Path,
        *,
        session_id: str | None,
        continue_latest: bool = False,
        initial_prompt: str | None = None,
        **_kwargs: object,
    ) -> int:
        seen.extend((session_id, continue_latest, initial_prompt))
        return 0

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_embedded_tui", fake_embedded)
    assert cli.main(["-C", str(workspace), "--state-dir", str(tmp_path / "state"), *arguments]) == 0
    assert tuple(seen) == expected


def test_auth_status_doctor_and_completions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    workspace, state_dir = tmp_path / "ws", tmp_path / "state"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "model": {"model": "openai/gpt-4o"}, "plugins": bundled_plugin_config("providers")}),
        encoding="utf-8",
    )
    AuthStore(auth_path()).put("openai", ApiKeyCredential(key="sk-secret-do-not-print"))
    # Doctor validates an actual restorable generation. The marker-only
    # storage fixture used for transcript tests has no private snapshot.
    with open_core(workspace, state_dir=state_dir) as core:
        core.create_session("doctor-old")
        core.create_session("doctor-new")
        revision = core.revision_id

    # auth status + list alias (never leaks key)
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "auth", "status"]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert "sk-secret-do-not-print" not in json.dumps(status_payload)
    openai_row = next(p for p in status_payload["providers"] if p["provider"] == "openai")
    assert openai_row["status"] == "ready"
    assert openai_row["source"] == "stored credential"

    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "--text", "auth", "list"]) == 0
    list_text = capsys.readouterr().out
    assert "openai" in list_text and "sk-secret-do-not-print" not in list_text

    # doctor healthy (exit 0)
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "doctor"]) == 0
    doc_json = json.loads(capsys.readouterr().out)
    assert doc_json["status"] == "ok"
    by_name = {c["name"]: c for c in doc_json["checks"]}
    assert by_name["credentials"]["status"] == "ok"
    assert "schema v" in by_name["state"]["summary"]
    assert "2 session(s)" in by_name["state"]["summary"]
    assert by_name["active_config"]["status"] == "ok"
    assert revision in by_name["active_config"]["summary"]
    assert "openai/gpt-4o" in by_name["active_config"]["summary"]

    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "--text", "doctor"]) == 0
    assert "VoidCode Doctor" in capsys.readouterr().out

    # doctor catches broken voidcode.toml -> exit 1
    (workspace / "voidcode.toml").write_text("[broken", encoding="utf-8")
    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "doctor"]) == 1
    doc_err = json.loads(capsys.readouterr().out)
    assert doc_err["status"] == "error"

    # completions for bash, zsh, fish (compiled declaratively from CLI_SPEC)
    import shutil
    import subprocess
    from dataclasses import replace

    from voidcode._cli_completions import render_completions
    from voidcode._cli_parser import build_cli_parser
    from voidcode._cli_schema import CLI_SPEC, CliCommand, CliOption

    for shell, marker, flag_probe in (
        ("bash", "_voidcode_completions", "--carry-summary"),
        ("zsh", "#compdef voidcode", "--carry-summary"),
        ("fish", "complete -c voidcode", "-l carry-summary"),
    ):
        assert cli.main(["completions", shell]) == 0
        script = capsys.readouterr().out
        assert marker in script
        assert "doctor" in script and "export" in script and flag_probe in script and "extend-root-actions" in script
        if shell == "bash" and shutil.which("bash"):
            chk = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True, check=False)
            assert chk.returncode == 0, chk.stderr

    # Verify declarative CliCommand is a true single source for both argparse and all 3 completions
    custom_spec = replace(
        CLI_SPEC,
        subcommands=(
            *CLI_SPEC.subcommands,
            CliCommand(
                name="ssot-probe",
                help="Declarative single source probe",
                options=(CliOption(("--probe-flag",), choices=("alpha", "beta"), help="Probe option"),),
            ),
        ),
    )
    compiled_parser = build_cli_parser(custom_spec)
    parsed = compiled_parser.parse_args(["ssot-probe", "--probe-flag", "alpha"])
    assert parsed.command == "ssot-probe" and parsed.probe_flag == "alpha"
    for shell in ("bash", "zsh", "fish"):
        generated = render_completions(shell, spec=custom_spec)
        assert "ssot-probe" in generated
        assert "probe-flag" in generated
        assert "alpha" in generated and "beta" in generated


def test_generated_bash_preserves_path_completion_candidates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash is unavailable")
    assert cli.main(["completions", "bash"]) == 0
    script = tmp_path / "completion.bash"
    script.write_text(capsys.readouterr().out)
    (tmp_path / "my image.png").touch()
    (tmp_path / "my[1].png").touch()
    (tmp_path / "my1.png").touch()
    (tmp_path / "my workspace").mkdir()
    (tmp_path / "my[2]").mkdir()
    (tmp_path / "my2").mkdir()

    def candidates(*words: str) -> set[str]:
        result = subprocess.run(
            [
                bash,
                "--noprofile",
                "--norc",
                "-c",
                'source "$1"; shift; COMP_WORDS=(voidcode "$@"); COMP_CWORD=${#COMP_WORDS[@]}; ((COMP_CWORD--)); '
                r'_voidcode_completions; printf "%s\0" "${COMPREPLY[@]}"',
                "fixture",
                str(script),
                *words,
            ],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        return set(result.stdout.decode().rstrip("\0").split("\0"))

    dirs = {"my workspace", "my[2]", "my2"}
    assert candidates("--workspace", "my") == dirs
    assert candidates("run", "--image", "my") == dirs | {"my image.png", "my[1].png", "my1.png"}
    assert candidates("resume", "--decision", "") == {"allow", "deny"}
    assert candidates("session", "sh") == {"show"}


def test_bash_tab_inserts_complete_path_argument(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import os
    import select
    import shutil
    import subprocess
    import time

    bash = shutil.which("bash")
    if not bash or os.name != "posix":
        pytest.skip("requires Bash and a POSIX PTY")
    assert cli.main(["completions", "bash"]) == 0
    (tmp_path / "completion.bash").write_text(capsys.readouterr().out)
    (tmp_path / "my image.png").touch()
    (tmp_path / "our workspace").mkdir()

    master, slave = os.openpty()
    process = subprocess.Popen(
        [bash, "--noprofile", "--norc", "-i"],
        cwd=tmp_path,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env={**os.environ, "PS1": "VC-PROMPT> ", "TERM": "dumb", "LC_ALL": "C"},
    )
    os.close(slave)

    def until(marker: bytes) -> bytes:
        deadline = time.monotonic() + 10
        output = bytearray()
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                output.extend(os.read(master, 4096))
                if marker in output:
                    return bytes(output)
        raise AssertionError(f"never saw {marker!r}: {bytes(output)!r}")

    try:
        until(b"VC-PROMPT> ")
        # A stub prints the actual argv Bash produces without running an agent.
        os.write(master, b'source completion.bash; voidcode(){ printf "ARG=<%s>\\n" "$@"; }\n')
        until(b"VC-PROMPT> ")
        for command, argument in ((b"voidcode run --image my\t\n", b"my image.png"), (b"voidcode --workspace our\t\n", b"our workspace/")):
            os.write(master, command)
            output = until(b"VC-PROMPT> ")
            assert b"ARG=<" + argument + b">" in output
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        os.close(master)


def test_doctor_does_not_treat_unrestorable_revision_as_pending_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, state_dir = tmp_path / "ws", tmp_path / "state"
    _seed_sessions(workspace, state_dir)
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "model": {"model": "openai/gpt-4o"}, "plugins": bundled_plugin_config("providers")}),
        encoding="utf-8",
    )
    AuthStore(auth_path()).put("openai", ApiKeyCredential(key="private-fake-key"))

    # A valid desired config and schema cannot make a fabricated recorded
    # revision usable. The same database is refused by the real core opener.
    with pytest.raises(FileNotFoundError, match="private configuration snapshot is missing"), open_core(workspace, state_dir=state_dir):
        pytest.fail("marker-only revision cannot be restored")

    assert cli.main(["-C", str(workspace), "--state-dir", str(state_dir), "doctor"]) == 1
    captured = capsys.readouterr().out
    assert "private-fake-key" not in captured
    report = json.loads(captured)
    assert report["status"] == "error"
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["config"]["status"] == checks["credentials"]["status"] == checks["state"]["status"] == "ok"
    active = checks["active_config"]
    assert active["status"] == "error"
    assert "configuration fingerprint" in active["summary"]
    assert "fresh --state-dir" in active["hint"]
    assert "/reload" not in active["hint"]
