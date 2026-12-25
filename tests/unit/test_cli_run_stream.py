"""Tests for ``voidcode run -`` stdin prompts and ``--stream-jsonl`` streaming."""

from __future__ import annotations

import json
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode import cli
from voidcode.config import dumps_toml
from voidcode.core.engine import CoreResult
from voidcode.core.storage._values import SessionStatus
from voidcode.core.storage.store import StoredEvent, UnknownSession


def _write_loopback_config(workspace: Path, port: int) -> None:
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{port}/v1"}},
        "plugins": {
            **bundled_plugin_config(),
            "providers": {"enabled": True},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")


def test_run_dash_empty_stdin_rejected_before_state_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setattr(sys, "stdin", StringIO("   \n\t "))

    status, stdout, _stderr = run_cli(workspace, state_dir, "run", "-")
    assert status == 1
    payload = json.loads(stdout.strip())
    assert payload["status"] == "failed"
    assert "empty" in payload["error"]
    assert not (state_dir / "voidcode.db").exists()


def test_run_dash_reads_utf8_prompt_from_stdin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    seen_prompts: list[str] = []

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        if isinstance(msgs, list):
            for msg in msgs:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    seen_prompts.append(str(msg.get("content")))
        return openai_response(message={"role": "assistant", "content": "stdin ok"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_loopback_config(workspace, server.server_port)
        monkeypatch.setattr(sys, "stdin", StringIO("first line\n你好 voidcode\n"))
        status, stdout, _stderr = run_cli(workspace, state_dir, "run", "-")

    assert status == 0
    payload = json.loads(stdout.strip())
    assert payload["status"] == "completed"
    assert payload["output"] == "stdin ok"
    assert seen_prompts == ["first line\n你好 voidcode\n"]


@pytest.mark.parametrize(
    ("arguments", "stdin", "expected"),
    [
        (["review this diff"], "  代码\n+changed\n", "review this diff\n\n  代码\n+changed\n"),
        (["instruction only"], "", "instruction only"),
        (["-"], "-", "-"),
        ([], "  unchanged\n", "  unchanged\n"),
    ],
)
def test_run_sends_argument_and_redirected_input_to_provider(tmp_path: Path, arguments: list[str], stdin: str, expected: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with loopback_server([openai_response(message={"role": "assistant", "content": "OK"}, finish="stop")]) as server:
        _write_loopback_config(workspace, server.server_port)
        result = subprocess.run(
            [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(tmp_path / "state"), "run", *arguments],
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
    assert result.returncode == 0, (result.stdout, result.stderr)
    [request] = server.requests
    messages = request["messages"]
    assert isinstance(messages, list)
    assert [message["content"] for message in messages if message["role"] == "user"] == [expected]


def test_run_stream_jsonl_streams_events_and_continues_without_replaying_old_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    turn = 0

    def handler(_payload: dict[str, object], _idx: int) -> dict[str, object]:
        nonlocal turn
        turn += 1
        return openai_response(message={"role": "assistant", "content": f"reply-{turn}"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_loopback_config(workspace, server.server_port)

        # First turn on auto-created session via --stream-jsonl
        status1, stdout1, stderr1 = run_cli(workspace, state_dir, "run", "hello one", "--stream-jsonl")
        assert status1 == 0, (stdout1, stderr1)
        lines1 = [json.loads(line) for line in stdout1.splitlines() if line.strip()]
        assert lines1[-1]["type"] == "run_result"
        result1 = lines1[-1]["result"]
        assert result1["status"] == "completed"
        assert result1["output"] == "reply-1"
        session_id = result1["session_id"]

        events1 = lines1[:-1]
        assert len(events1) >= 2
        sequences1 = [ev["sequence"] for ev in events1]
        assert sequences1 == sorted(sequences1)
        assert len(set(sequences1)) == len(sequences1)
        assert all(ev["session_id"] == session_id for ev in events1)
        types1 = {ev["type"] for ev in events1}
        assert "core.user_message" in types1
        assert "core.run_completed" in types1

        # Second turn continuing the same session via `- --stream-jsonl`
        monkeypatch.setattr(sys, "stdin", StringIO("hello two via stdin"))
        status2, stdout2, _ = run_cli(workspace, state_dir, "run", "-", "--session", session_id, "--stream-jsonl")
        assert status2 == 0
        lines2 = [json.loads(line) for line in stdout2.splitlines() if line.strip()]
        assert lines2[-1]["type"] == "run_result"
        assert lines2[-1]["result"]["output"] == "reply-2"
        events2 = lines2[:-1]
        assert events2
        assert all(ev["sequence"] > sequences1[-1] for ev in events2)
        assert [ev["sequence"] for ev in events2] == sorted(ev["sequence"] for ev in events2)


@pytest.mark.parametrize(
    ("flags", "prompt", "stdin", "broken_config", "expected_error"),
    [
        (["--max-steps", "0"], ["probe"], "", False, "max_steps"),
        (["--json", "--max-steps", "0"], ["probe"], "", False, "max_steps"),
        (["--quiet"], ["-"], "  \n", False, "empty"),
        (["--image", "missing.png"], ["probe"], "", False, "missing.png"),
        ([], ["probe"], "", True, "invalid configuration TOML"),
    ],
)
def test_stream_jsonl_setup_failures_have_one_typed_terminal_record(
    tmp_path: Path, flags: list[str], prompt: list[str], stdin: str, broken_config: bool, expected_error: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if broken_config:
        (workspace / "voidcode.toml").write_text("[broken", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "voidcode",
            "-C",
            str(workspace),
            "--state-dir",
            str(tmp_path / "state"),
            "run",
            "--stream-jsonl",
            *flags,
            *prompt,
        ],
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        cwd=workspace,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    [terminal] = [json.loads(line) for line in result.stdout.splitlines()]
    assert terminal["type"] == "run_result"
    payload = terminal["result"]
    assert set(payload) == {"status", "error"}
    assert payload["status"] == "failed"
    assert expected_error in payload["error"]


@pytest.mark.parametrize("text_before_run", [True, False])
def test_stream_jsonl_rejects_text_mode_without_creating_state(tmp_path: Path, text_before_run: bool) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    arguments = ["--text", "run"] if text_before_run else ["run", "--text"]
    result = subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state_dir), *arguments, "--stream-jsonl", "probe"],
        input="",
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "--stream-jsonl and --text cannot be used together" in result.stderr
    assert not state_dir.exists()


@pytest.mark.parametrize(
    ("run_status", "expected_code", "failure_phase"),
    [
        (SessionStatus.FAILED, 1, None),
        (SessionStatus.INTERRUPTED, 130, None),
        (SessionStatus.COMPLETED, 1, "run"),
        (SessionStatus.COMPLETED, 1, "cleanup"),
    ],
)
def test_run_stream_jsonl_preserves_terminal_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    run_status: SessionStatus,
    expected_code: int,
    failure_phase: str | None,
) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    state_dir = tmp_path / "state"

    class _FakeSession:
        session_id = "fake-s1"
        workspace = str(workspace_dir.resolve())
        status = SessionStatus.IDLE
        active_revision_id = "rev-1"
        run_id: str | None = None
        turn = 0
        last_event_sequence = 0

    class _FakeCore:
        def __init__(self) -> None:
            self._gen = 0
            self._events: list[StoredEvent] = []

        def __enter__(self) -> _FakeCore:
            return self

        def __exit__(self, *exc: object) -> bool:
            if failure_phase == "cleanup":
                raise RuntimeError("cleanup error")
            return False

        def create_session(self, session_id: str | None = None) -> _FakeSession:
            return _FakeSession()

        def session(self, session_id: str) -> _FakeSession:
            if session_id != "fake-s1":
                raise UnknownSession(f"session {session_id!r} does not exist", session_id)
            return _FakeSession()

        @property
        def commit_generation(self) -> int:
            return self._gen

        def notify_commit(self) -> None:
            self._gen += 1

        def wait_for_commit(self, after_generation: int, _timeout: float) -> int:
            return self._gen

        def events_after(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> tuple[StoredEvent, ...]:
            return tuple(ev for ev in self._events if ev.sequence > after_sequence)[:limit]

        def await_foreground_composition(self, result: CoreResult) -> CoreResult:
            return result

        def run(self, _prompt: str, *, session_id: str | None = None, **_kwargs: object) -> CoreResult:
            self._events.append(
                StoredEvent(
                    sequence=1,
                    session_id=session_id or "fake-s1",
                    event_type="core.user_message",
                    run_id="run-1",
                    revision_id="rev-1",
                    source="core",
                    actor="user",
                    payload={"content": "hi"},
                )
            )
            self.notify_commit()
            if failure_phase == "run":
                raise RuntimeError("run error")
            return CoreResult(
                session_id=session_id or "fake-s1",
                run_id="run-1",
                revision_id="rev-1",
                status=run_status,
                error="boom" if run_status is SessionStatus.FAILED else None,
            )

    monkeypatch.setattr(cli, "open_core", lambda *_args, **_kwargs: _FakeCore())
    code = cli.main(["--workspace", str(workspace_dir), "--state-dir", str(state_dir), "run", "hi", "--stream-jsonl"])
    assert code == expected_code
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["type"] == "core.user_message"
    assert lines[1]["type"] == "run_result"
    if failure_phase is None:
        assert lines[1]["result"]["status"] == run_status.value
    else:
        assert lines[1]["result"] == {"status": "failed", "error": f"{failure_phase} error"}
