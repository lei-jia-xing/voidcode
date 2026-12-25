"""Reject foreign exact run IDs without admitting a workspace policy."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode import bootstrap
from voidcode.config import dumps_toml
from voidcode.core.activation import Admission
from voidcode.core.storage.store import SessionWorkspaceMismatch, SqliteStore
from voidcode.private_snapshots import PRIVATE_DIR_NAME


def _configure(workspace: Path, port: int) -> None:
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": "endpoint/test-model"},
                "policy": {"approval_mode": "ask"},
                "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{port}/v1"}},
                "plugins": bundled_plugin_config("providers", "files"),
            }
        )
    )


def _cli(workspace: Path, state: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), *args],
        input="",
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_foreign_session_cannot_admit_run_policy_in_any_cli_output_mode(tmp_path: Path) -> None:
    a, b, c, state = tmp_path / "a", tmp_path / "b", tmp_path / "c", tmp_path / "state"

    def handler(payload: dict[str, object], index: int) -> dict[str, object]:
        messages = payload.get("messages")
        if isinstance(messages, list) and any(isinstance(message, dict) and message.get("role") == "tool" for message in messages):
            return openai_response(message={"role": "assistant", "content": "DONE"}, finish="stop")
        return openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"write-{index}",
                        "type": "function",
                        "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "loopback-only"})},
                    }
                ],
            },
            finish="tool_calls",
        )

    with loopback_server([]) as server:
        server.before_reply = handler
        for workspace in (a, b, c):
            _configure(workspace, server.server_port)
        with bootstrap.open_core(a, state_dir=state) as core:
            core.create_session("foreign-target")
            before_session = core.store.session_row("foreign-target")
            before_events = core.store.events("foreign-target")
        before_snapshots = {path.name: path.read_bytes() for path in (state / PRIVATE_DIR_NAME).iterdir() if path.is_file()}
        original_config = (b / "voidcode.toml").read_bytes()
        for args in (("--json", "run"), ("--text", "run"), ("--json", "run", "--stream-jsonl")):
            denied = _cli(b, state, *args, "--session", "foreign-target", "--approval-mode", "yolo", "must reject")
            assert denied.returncode == 1, denied.stdout + denied.stderr
            assert "another workspace" in denied.stdout + denied.stderr
            if "--stream-jsonl" in args:
                [terminal] = [json.loads(line) for line in denied.stdout.splitlines()]
                assert terminal["type"] == "run_result" and terminal["result"]["status"] == "failed"
            elif "--text" in args:
                assert not denied.stdout
            else:
                assert json.loads(denied.stdout)["status"] == "failed"
            with SqliteStore(state / "voidcode.db") as store:
                assert store.workspace_current(str(b)) is None
                assert store.session_rows(str(b), limit=10) == ()
                assert store.session_row("foreign-target") == before_session
                assert store.events("foreign-target") == before_events
            assert {path.name: path.read_bytes() for path in (state / PRIVATE_DIR_NAME).iterdir() if path.is_file()} == before_snapshots
            assert (b / "voidcode.toml").read_bytes() == original_config
            assert not server.requests and not (b / "proof.txt").exists()

        # The rejected yolo setting cannot be inherited by a later ordinary run.
        ordinary = _cli(b, state, "--json", "run", "ordinary future run")
        assert ordinary.returncode == 2, ordinary.stdout + ordinary.stderr
        assert json.loads(ordinary.stdout)["pending_approval"] is not None
        assert len(server.requests) == 1 and not (b / "proof.txt").exists()

        # Explicit IDs are literal, including a new one extending an existing
        # foreign ID. A valid admitted yolo request must still execute normally.
        admitted = _cli(c, state, "--json", "run", "--session", "foreign-target-extra", "--approval-mode", "yolo", "valid new session")
        assert admitted.returncode == 0, admitted.stdout + admitted.stderr
        assert json.loads(admitted.stdout)["session_id"] == "foreign-target-extra"
        assert (c / "proof.txt").read_text() == "loopback-only" and len(server.requests) == 3
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("foreign-target") == before_session
        assert store.events("foreign-target") == before_events
        assert store.session_row("foreign-target-extra").turn == 1


@pytest.mark.parametrize("existing_database", [True, False])
def test_concurrent_foreign_exact_claim_cannot_admit_workspace_or_erase_other_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_database: bool
) -> None:
    a, b, state = tmp_path / "a", tmp_path / "b", tmp_path / "state"
    a.mkdir()
    _configure(b, 1)
    if existing_database:
        with SqliteStore(state / "voidcode.db") as store:
            revision = store.put_revision({"marker": "foreign"})
            store.record_workspace_revision(str(a), revision)

    # Simulate another workspace acquiring the exact ID *after* read-only
    # bootstrap inspection, using a second actual SQLite connection. Test both
    # an existing DB and a DB first created by that other workspace.
    original_admit = bootstrap.admit_live

    def claim_after[**P](admit: Callable[P, Admission]) -> Callable[P, Admission]:
        def claimed_after_inspection(*args: P.args, **kwargs: P.kwargs) -> Admission:
            admission = admit(*args, **kwargs)
            with SqliteStore(state / "voidcode.db") as store:
                revision = store.workspace_current(str(a))
                if revision is None:
                    revision = store.put_revision({"marker": "foreign"})
                    store.record_workspace_revision(str(a), revision)
                store.create_session("racing-id", str(a), revision)
            return admission

        return claimed_after_inspection

    monkeypatch.setattr(bootstrap, "admit_live", claim_after(original_admit))
    with pytest.raises(SessionWorkspaceMismatch, match="another workspace"):
        bootstrap.open_core(b, state_dir=state, approval_mode="yolo", initial_session_id="racing-id")
    with SqliteStore(state / "voidcode.db", create=False) as store:
        assert store.workspace_current(str(b)) is None
        assert store.session_rows(str(b), limit=10) == ()
        assert store.workspace_current(str(a)) is not None
        assert store.session_row("racing-id").workspace == str(a)
        assert store.session_row("racing-id").turn == 0
