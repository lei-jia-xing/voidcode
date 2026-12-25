"""Focused regression tests for CLI error formatting, serve startup, renderers, doctor, and query validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode import cli
from voidcode._cli_commands import _execute_run_streaming, _run_exit_code
from voidcode._cli_render import (
    _visible_len,
    format_timestamp,
    render_auth_check_human,
    render_doctor_human,
    render_rpc_human,
    render_run_progress_event,
    render_run_result_human,
    render_session_mutation_human,
    render_session_trace_human,
    render_state_adopt_human,
)
from voidcode.config import CONFIG_FILE_NAME, load_config, parse_config
from voidcode.core.engine import Core, CoreResult
from voidcode.core.engine._turn_contracts import MODEL_CONFIGURATION_GUIDANCE
from voidcode.core.engine._turn_provider import _format_provider_failure
from voidcode.core.events import EventType
from voidcode.core.storage.session_queries import inspect_session_list, inspect_session_search
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore
from voidcode.maintenance import inspect_prune_plan
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.arguments import validation_error_message
from voidcode.sdk.provider import ProviderExecutionError


def test_parse_config_formats_errors_without_pydantic_dumps(tmp_path: Path) -> None:
    cases = [
        {"policy": {"approval_mode": "invalid"}},
        {"model": {"model": "openai-no-slash"}},
        {"model": {"reasoning_effort": -5}},
        {"unknown_key": 1},
    ]
    for payload in cases:
        with pytest.raises(ValueError) as exc_info:
            parse_config(payload)
        msg = str(exc_info.value)
        assert "errors.pydantic.dev" not in msg
        assert "[type=" not in msg
        assert "validation error for Config" not in msg
        assert "Value error, " not in msg

    (tmp_path / CONFIG_FILE_NAME).write_bytes(b"a" * (256 * 1024 + 1))
    with pytest.raises(ValueError, match=r"voidcode\.toml.*256 KiB"):
        load_config(tmp_path)


def test_cli_errors_strip_python_exception_prefixes_and_keyerror_quotes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    assert cli._format_cli_error(KeyError("unknown session: abc"), command="show") == "unknown session: abc"
    assert cli._format_cli_error(ValueError("bad input"), command="run") == "bad input"

    from voidcode.core.storage._database import ForeignDatabaseError

    corrupt = cli._format_cli_error(ForeignDatabaseError("unsupported identity in voidcode.db"), command="state")
    assert "ForeignDatabaseError" not in corrupt
    assert "back up voidcode.db" in corrupt

    proc = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "--text", "session", "show", "missing"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "FileNotFoundError" not in proc.stderr
    assert "database does not exist" in proc.stderr


def test_serve_fails_cleanly_before_announcing_readiness(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / CONFIG_FILE_NAME).write_text('[model]\nmodel = "badformat"\n', encoding="utf-8")
    state = tmp_path / "state"
    proc = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "serve", "--port", "0"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "core ready:" not in proc.stdout
    assert "core endpoint:" not in proc.stdout
    assert "Traceback" not in proc.stdout + proc.stderr
    assert not (state / "server.json").exists()
    payload = json.loads(proc.stdout)
    assert payload["status"] == "failed"
    assert "errors.pydantic.dev" not in payload["error"]
    assert "model.model" in payload["error"]


def test_serve_honors_quiet_and_json_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import uvicorn

    from voidcode import bootstrap
    from voidcode.transport import server as server_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"

    class _FakeCore:
        revision_id = "rev-1"
        config = None

        def __enter__(self) -> _FakeCore:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def close(self) -> None:
            return None

    monkeypatch.setattr(bootstrap, "open_core", lambda *_a, **_kw: _FakeCore())
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)

    server_mod.serve_core(workspace=ws, state_dir=state, port=0, quiet=True)
    assert capsys.readouterr().out == ""

    server_mod.serve_core(workspace=ws, state_dir=state, port=0, json_output=True)
    ready = json.loads(capsys.readouterr().out)
    assert ready["status"] == "ready"
    assert ready["endpoint"].startswith("http://127.0.0.1:")
    assert ready["handoff"].endswith("server.json")


def test_session_export_raw_when_format_explicit_and_piped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    sid = "aaaa1111bbbb2222cccc3333dddd4444"
    with SqliteStore(state / "voidcode.db") as store:
        rev = store.put_revision({"marker": "export-test"})
        store.record_workspace_revision(str(ws.resolve()), rev)
        store.create_session(sid, str(ws.resolve()), rev)
        store.commit_staged(
            sid,
            run_id="r1",
            revision_id=rev,
            events=(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "hello export"}),),
            status=SessionStatus.IDLE,
        )

    # Non-TTY auto + explicit --format md -> raw Markdown
    assert cli.main(["-C", str(ws), "--state-dir", str(state), "session", "export", sid, "--format", "md"]) == 0
    md = capsys.readouterr().out
    assert md.startswith(f"# Session `{sid}`")

    # Non-TTY auto + explicit --format jsonl -> raw JSONL
    assert cli.main(["-C", str(ws), "--state-dir", str(state), "session", "export", sid, "--format", "jsonl"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1 and lines[0]["content"]["kind"] == "message" and "hello export" in json.dumps(lines[0]["content"])

    # Explicit --json -> wrapped JSON envelope
    assert cli.main(["-C", str(ws), "--state-dir", str(state), "--json", "session", "export", sid, "--format", "md"]) == 0
    wrapped = json.loads(capsys.readouterr().out)
    assert wrapped["status"] == "ok" and wrapped["format"] == "markdown" and "hello export" in wrapped["content"]


def test_renderers_timestamps_rewind_approval_trace_doctor_and_rpc() -> None:
    # P1-11: epoch milliseconds
    assert format_timestamp(1_700_000_000_000) != "—"
    assert format_timestamp(0) == "—"

    # P1-12: rewind points read turn_index and prompt
    pts_text = render_session_mutation_human(
        "rewind_points",
        {"session_id": "s1", "points": [{"sequence": 3, "turn_index": 2, "prompt": "fix tests"}]},
        color=False,
    )
    assert "2" in pts_text and "fix tests" in pts_text

    # P1-13: nested call.tool_name in approval progress & resume footer
    prog = render_run_progress_event(
        "core.approval_requested",
        {"request_id": "req-1", "call": {"tool_name": "exec"}},
        color=False,
    )
    assert prog is not None and "exec" in prog

    out_err, err_err = render_run_result_human(
        {"status": "failed", "session_id": "sess-12345678", "error": "boom"},
        quiet=True,
    )
    assert out_err == ""
    assert err_err is not None and "Error: boom" in err_err

    out_wait, err_wait = render_run_result_human(
        {
            "status": "waiting",
            "session_id": "sess-12345678",
            "pending_approval": {"request_id": "req-1", "call": {"tool_name": "write"}},
        },
        err_color=False,
    )
    assert out_wait == ""
    assert err_wait is not None and "Approval needed for write" in err_wait

    # P1-14: budget exhaustion hint and exit codes
    out_lim, err_lim = render_run_result_human(
        {
            "status": "interrupted",
            "session_id": "sess-12345678",
            "stop_cause": "limit_reached",
            "budget_exhaustion": {
                "dimension": "provider_turns",
                "source": "max_steps",
                "limit": 2,
                "consumed": 2,
                "remaining": 0,
                "continue_with": "resume_with_max_steps",
            },
        },
        err_color=False,
    )
    assert out_lim == ""
    assert err_lim is not None and "--max-steps <N>" in err_lim
    assert _run_exit_code(CoreResult("s", "r", "rev", SessionStatus.INTERRUPTED, stop_cause="limit_reached")) == 1
    assert _run_exit_code(CoreResult("s", "r", "rev", SessionStatus.INTERRUPTED, stop_cause="user_stop")) == 130
    assert _run_exit_code(CoreResult("s", "r", "rev", SessionStatus.WAITING)) == 2

    # P3: trace avoids duplicate run:run:
    trace_text = render_session_trace_human(
        {
            "session_id": "sess-12345678",
            "span_count": 1,
            "truncation": {},
            "spans": [{"kind": "run", "name": "run:abcd1234", "status": "completed", "elapsed_ms": 10}],
        },
        color=False,
    )
    assert "run:abcd1234" in trace_text and "run:run:" not in trace_text

    # P2: ANSI-aware doctor alignment & wide plugin names
    doc_text = render_doctor_human(
        {
            "status": "ok",
            "workspace": "/tmp/ws",
            "checks": [
                {"name": "config", "status": "ok", "summary": "valid"},
                {"name": "browser.playwright", "status": "error", "summary": "missing", "hint": "install extra"},
            ],
        },
        color=True,
    )
    doc_lines = doc_text.splitlines()
    idx_cfg = doc_lines[2].index("valid")
    idx_pw = doc_lines[3].index("missing")
    assert _visible_len(doc_lines[2][:idx_cfg]) == _visible_len(doc_lines[3][:idx_pw])

    # P2: full revision in catalog + human renderers for rpc + state adopt
    full_rev = "0123456789abcdef0123456789abcdef"
    cat = render_rpc_human("catalog", {"revision_id": full_rev, "commands": []}, color=False)
    assert full_rev in cat
    inv = render_rpc_human("invoke", {"status": "ok", "output": "done"}, color=False)
    assert "done" in inv
    pol = render_rpc_human("approval-policies", [{"rule_id": "r1", "tool_name": "write", "created_at": 1_700_000_000_000}], color=False)
    assert "write" in pol
    assert "Revoked" in render_rpc_human("approval-policies", {"revoked": True}, color=False)
    assert "No plugin views" in render_rpc_human("views", {"revision_id": full_rev, "views": []}, color=False)
    assert "No pending continuations" in render_rpc_human("drain", {"continuations": []}, color=False)
    adopted = render_state_adopt_human({"from_revision_id": full_rev, "to_revision_id": "fedcba9876543210fedcba9876543210"}, color=False)
    assert "Adopted revision" in adopted and "fedcba9876543210fedcba9876543210" in adopted

    # P3: long provider id keeps spacing in auth check
    auth_line = render_auth_check_human({"status": "not_ready", "provider": "xiaomi-token-plan-sgp", "type": None, "source": None}, color=False)
    assert "xiaomi-token-plan-sgp  type=" in auth_line


def test_provider_errors_and_resume_validation_message() -> None:
    exc = ProviderExecutionError(
        kind="missing_auth",
        provider_name="anthropic",
        model_name="claude",
        message="missing key",
        details={"status_code": 401},
    )
    rendered = _format_provider_failure(exc, provider_name="anthropic")
    assert "anthropic" in rendered and "missing_auth" in rendered and "HTTP 401" in rendered
    assert "voidcode auth login anthropic" in rendered
    assert MODEL_CONFIGURATION_GUIDANCE.startswith("no model configured or registered")
    assert '[model] model = "provider/model"' in MODEL_CONFIGURATION_GUIDANCE

    from pydantic import ValidationError

    with pytest.raises(ValidationError) as err:
        ResumeSpec(decision="allow")
    msg = validation_error_message("resume", err.value)
    assert "<arguments>" not in msg
    assert "Value error, " not in msg


def test_doctor_catches_unknown_and_unregistered_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"

    (ws / CONFIG_FILE_NAME).write_text('schema_version = 1\n[model]\nmodel = "nonexistent/foo"\n', encoding="utf-8")
    proc1 = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "doctor"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode == 1
    doc1 = json.loads(proc1.stdout)
    cred1 = next(c for c in doc1["checks"] if c["name"] == "credentials")
    assert cred1["status"] == "error" and "nonexistent" in cred1["summary"]

    (ws / CONFIG_FILE_NAME).write_text("schema_version = 1\n[providers.mygw]\n", encoding="utf-8")
    proc2 = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(ws), "--state-dir", str(state), "doctor"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 1
    doc2 = json.loads(proc2.stdout)
    cred2 = next(c for c in doc2["checks"] if c["name"] == "credentials")
    assert cred2["status"] == "error" and "mygw" in cred2["summary"] and "registration" in cred2["summary"]


def test_execute_run_streaming_validates_max_steps_before_create_session() -> None:
    from typing import NoReturn

    class _FailOnCreateCore(Core):
        def __init__(self) -> None:
            pass

        def create_session(self, session_id: str | None = None, *, tool_allowlist: object = None) -> NoReturn:
            del session_id, tool_allowlist
            raise AssertionError("must not create session for invalid max_steps")

    with pytest.raises(ValueError, match="max_steps"):
        _execute_run_streaming(
            _FailOnCreateCore(),
            "hi",
            session_id=None,
            max_steps=0,
            root_action_budget=None,
            images=(),
            interaction=None,
            on_event=lambda *_a: None,
        )


def test_session_queries_reject_non_positive_limit_and_prune_plan_missing_db(tmp_path: Path) -> None:
    db = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="positive integer"):
        inspect_session_list(db, str(tmp_path), limit=0)
    with pytest.raises(ValueError, match="positive integer"):
        inspect_session_search(db, str(tmp_path), "hello", limit=-1)
    with pytest.raises(FileNotFoundError, match="database does not exist"):
        inspect_prune_plan(db, workspace=str(tmp_path), session_id="sess")


def test_auth_check_distinguishes_unknown_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    ws = tmp_path / "ws"
    ws.mkdir()
    assert cli.main(["-C", str(ws), "--state-dir", str(tmp_path / "state"), "auth", "check", "nosuchvendor"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unknown_provider"
    assert "nosuchvendor" in payload["error"]


def test_subcommand_help_mentions_global_options_and_rewind_default() -> None:
    run_help = subprocess.run([sys.executable, "-m", "voidcode", "run", "--help"], capture_output=True, text=True, check=True)
    assert "--workspace" in run_help.stdout and "--json" in run_help.stdout and "--quiet" in run_help.stdout

    rewind_help = subprocess.run([sys.executable, "-m", "voidcode", "session", "rewind", "--help"], capture_output=True, text=True, check=True)
    assert "latest user message" in rewind_help.stdout
