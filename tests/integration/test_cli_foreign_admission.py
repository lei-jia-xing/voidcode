"""Reject foreign exact run IDs without admitting a workspace policy."""

from __future__ import annotations

import json
import sqlite3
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
from voidcode.core.storage._database import inspect_existing_workspace
from voidcode.core.storage.store import InitialSession, SessionAlreadyExists, SessionWorkspaceMismatch, SqliteStore, UnknownSession
from voidcode.maintenance.pruning import prune_state_branch
from voidcode.private_snapshots import PRIVATE_DIR_NAME


def _configure(workspace: Path, port: int, *, model: str = "test-model") -> None:
    workspace.mkdir(exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": f"endpoint/{model}"},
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

        # A valid fresh yolo request in another workspace must still execute normally.
        admitted = _cli(c, state, "--json", "run", "--approval-mode", "yolo", "valid new session")
        assert admitted.returncode == 0, admitted.stdout + admitted.stderr
        admitted_sid = json.loads(admitted.stdout)["session_id"]
        assert admitted_sid != "foreign-target"
        assert (c / "proof.txt").read_text() == "loopback-only" and len(server.requests) == 3
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("foreign-target") == before_session
        assert store.events("foreign-target") == before_events
        assert store.session_row(admitted_sid).turn == 1


def test_stale_existing_session_cannot_admit_workspace_or_erase_other_state(tmp_path: Path) -> None:
    a, b, state = tmp_path / "a", tmp_path / "b", tmp_path / "state"
    a.mkdir()
    b.mkdir()
    database = state / "voidcode.db"
    with SqliteStore(database) as store:
        foreign_revision = store.put_revision({"marker": "foreign"})
        prior_revision = store.put_revision({"marker": "prior"})
        next_revision = store.put_revision({"marker": "candidate"})
        store.record_workspace_revision(str(a), foreign_revision)
        store.record_workspace_revision(str(b), prior_revision)
        store.create_session("racing-id", str(b), prior_revision)
        store.create_session("foreign-preserved", str(a), foreign_revision)
        foreign_before = store.session_row("foreign-preserved")
        assert inspect_existing_workspace(database, str(b), initial_session=InitialSession("racing-id", "existing"))[0] == prior_revision

        # The archive/prune operations may win between offline selection and
        # startup. Exercise the admitted maintenance path (including its
        # permanent tombstone), not a synthetic DELETE that bypasses it.
        with SqliteStore(database) as concurrent:
            concurrent.set_session_archived("racing-id", workspace=str(b), archived=True)
        receipt = prune_state_branch(state, workspace=str(b), session_id="racing-id")
        assert receipt.session_count == 1
        with SqliteStore(database) as concurrent:
            with pytest.raises(sqlite3.IntegrityError, match="identifier was pruned"):
                concurrent.create_session("racing-id", str(a), foreign_revision)
        with pytest.raises(UnknownSession, match="unknown session"):
            store.admit_workspace_session(str(b), next_revision, InitialSession("racing-id", "existing"))
        with pytest.raises(SessionWorkspaceMismatch, match="another workspace"):
            store.admit_workspace_session(str(b), next_revision, InitialSession("foreign-preserved", "existing"))
        assert store.workspace_current(str(b)) == prior_revision
        assert store.session_rows(str(b), limit=10) == ()
        assert store.workspace_current(str(a)) == foreign_revision
        assert store.session_row("foreign-preserved") == foreign_before
        with pytest.raises(KeyError):
            store.session_row("racing-id")


def test_rejected_named_creation_does_not_pin_first_workspace_configuration(tmp_path: Path) -> None:
    a, b, state = tmp_path / "a", tmp_path / "b", tmp_path / "state"
    old_replies = [openai_response(message={"role": "assistant", "content": text}, finish="stop") for text in ("A saved", "OLD-ENDPOINT")]
    new_replies = [openai_response(message={"role": "assistant", "content": "NEW-ENDPOINT"}, finish="stop")]
    with loopback_server(old_replies) as old, loopback_server(new_replies) as new:
        _configure(a, old.server_port, model="a")
        _configure(b, old.server_port, model="old")
        assert _cli(a, state, "--json", "session", "new", "--session", "existing").returncode == 0
        ran = _cli(a, state, "--json", "run", "--session", "existing", "A saved prompt")
        assert ran.returncode == 0 and json.loads(ran.stdout)["output"] == "A saved"
        with bootstrap.open_core(a, state_dir=state) as core:
            core.create_session("pruned-id")
            core.store.set_session_archived("pruned-id", workspace=str(a), archived=True)
            original = core.store.session_row("existing")
            events = core.store.events("existing")
        assert prune_state_branch(state, workspace=str(a), session_id="pruned-id").session_count == 1
        snapshots = {path.name: path.read_bytes() for path in (state / PRIVATE_DIR_NAME).iterdir() if path.is_file()}
        database_bytes = (state / "voidcode.db").read_bytes()
        for name, expected in (("existing", "already exists"), ("pruned-id", "was pruned")):
            rejected = _cli(b, state, "--json", "session", "new", "--session", name)
            assert rejected.returncode == 1 and expected in rejected.stdout
            assert inspect_existing_workspace(state / "voidcode.db", str(b))[0] is None
            assert (state / "voidcode.db").read_bytes() == database_bytes
            assert {path.name: path.read_bytes() for path in (state / PRIVATE_DIR_NAME).iterdir() if path.is_file()} == snapshots
            assert len(old.requests) == 1 and not new.requests

        _configure(b, new.server_port, model="new")
        first = _cli(b, state, "--json", "run", "B first legitimate conversation")
        assert first.returncode == 0, first.stdout + first.stderr
        assert json.loads(first.stdout)["output"] == "NEW-ENDPOINT"
        assert len(old.requests) == len(new.requests) == 1
        assert "pending configuration" not in first.stderr
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("existing") == original
        assert store.events("existing") == events


@pytest.mark.parametrize("name", ["invalid/name", "", "x" * 129])
def test_invalid_named_creation_is_rejected_before_state_creation(tmp_path: Path, name: str) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    _configure(workspace, 1)
    invalid = _cli(workspace, state, "--json", "session", "new", "--session", name)
    assert invalid.returncode == 1
    assert not state.exists()


@pytest.mark.parametrize("existing_database", [True, False])
def test_concurrent_named_creation_cannot_adopt_workspace_or_erase_competitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_database: bool
) -> None:
    a, b, state = tmp_path / "a", tmp_path / "b", tmp_path / "state"
    a.mkdir()
    _configure(b, 1)
    if existing_database:
        with SqliteStore(state / "voidcode.db") as store:
            revision = store.put_revision({"marker": "foreign"})
            store.record_workspace_revision(str(a), revision)

    # Another workspace wins after the read-only startup check. Exercise both
    # a shared database and a database first created by the competitor.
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
    with pytest.raises(SessionAlreadyExists, match="already exists"):
        bootstrap.open_core(b, state_dir=state, initial_session=InitialSession("racing-id", "new"))
    with SqliteStore(state / "voidcode.db", create=False) as store:
        assert store.workspace_current(str(b)) is None
        assert store.session_rows(str(b), limit=10) == ()
        assert store.workspace_current(str(a)) is not None
        assert store.session_row("racing-id").workspace == str(a)
        assert store.session_row("racing-id").turn == 0
