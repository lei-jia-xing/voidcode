"""The CLI and interactive client share one workspace-scoped reference resolver."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.clock import FakeClock
from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.session_queries import inspect_session_reference
from voidcode.core.storage.store import SqliteStore


def test_unique_old_reference_is_not_limited_to_visible_picker_rows(tmp_path: Path) -> None:
    database = tmp_path / "voidcode.db"
    workspace = str(tmp_path / "workspace")
    other = str(tmp_path / "other")
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.record_workspace_revision(other, revision)
        store.create_session("old-match", workspace, revision)
        store.create_session("old-foreign", other, revision)
        store.create_session("old-foreign-extra", workspace, revision)
        for index in range(110):
            store.create_session(f"new-{index:03}", workspace, revision)
        assert len(store.session_rows(workspace, limit=100)) == 100
        assert store.resolve_session_reference(workspace, "old-m") == "old-match"
        with pytest.raises(ValueError, match="belongs to another workspace"):
            store.resolve_session_reference(workspace, "old-foreign")
        assert store.resolve_session_reference(other, "old") == "old-foreign"
        with pytest.raises(ValueError, match="ambiguous session prefix"):
            store.resolve_session_reference(workspace, "new-")
    assert inspect_session_reference(database, workspace, "old-m") == "old-match"
    with pytest.raises(ValueError, match="belongs to another workspace"):
        inspect_session_reference(database, workspace, "old-foreign")
    assert inspect_session_reference(database, workspace, "old-foreign-e") == "old-foreign-extra"
    assert inspect_session_reference(database, workspace, "latest") == "new-109"


def test_cli_archive_foreign_exact_cannot_mutate_matching_local_prefix(tmp_path: Path) -> None:
    workspace, other, state = tmp_path / "workspace", tmp_path / "other", tmp_path / "state"
    workspace.mkdir()
    other.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}))
    with open_core(workspace, state_dir=state) as core:
        core.create_session("foreign-target-local")
        revision = core.revision_id
        core.store.record_workspace_revision(str(other), revision)
        core.store.create_session("foreign-target", str(other), revision)
    command = [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--text", "session", "archive"]
    rejected = subprocess.run([*command, "foreign-target"], capture_output=True, text=True, timeout=20)
    assert rejected.returncode != 0 and "belongs to another workspace" in rejected.stderr
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("foreign-target-local").archived_at is None
        assert store.session_row("foreign-target").archived_at is None
    accepted = subprocess.run([*command, "foreign-target-l"], capture_output=True, text=True, timeout=20)
    assert accepted.returncode == 0, (accepted.stdout, accepted.stderr)
    with SqliteStore(state / "voidcode.db") as store:
        assert store.session_row("foreign-target-local").archived_at is not None
        assert store.session_row("foreign-target").archived_at is None


@pytest.mark.parametrize("distinct_latest", [False, True])
def test_list_and_latest_have_the_same_deterministic_tie_break(tmp_path: Path, distinct_latest: bool) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    clock = FakeClock()
    with SqliteStore(state / "voidcode.db", clock=clock) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        clock.advance(1)
        store.create_session("created-first", str(workspace), revision)
        store.create_session("created-second", str(workspace), revision)
        store.create_session("created-third", str(workspace), revision)
        expected = ["created-third", "created-second", "created-first"]
        if distinct_latest:
            clock.advance(1)
            store.create_session("later", str(workspace), revision)
            expected.insert(0, "later")
        assert [row.session_id for row in store.session_rows(str(workspace), limit=100)] == expected
        assert [row.session_id for row in store.sessions(str(workspace))] == expected
        assert store.resolve_session_reference(str(workspace), "latest") == expected[0]
    command = [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--json", "session"]
    listed = subprocess.run([*command, "list"], capture_output=True, text=True, timeout=20)
    assert listed.returncode == 0, listed.stderr
    assert [row["session_id"] for row in json.loads(listed.stdout)["sessions"]] == expected
    shown = subprocess.run([*command, "show", "latest"], capture_output=True, text=True, timeout=20)
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["session_id"] == expected[0]


def test_cli_continue_ignores_more_recent_delegated_child(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    replies = [openai_response(message={"role": "assistant", "content": output}, finish="stop") for output in ("FIRST-ROOT", "CONTINUED-ROOT")]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers"),
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with open_core(workspace, state_dir=state) as core:
            core.create_session("root-session")
            assert core.run("root first", session_id="root-session").status == "completed"
            core.store.create_child_session(
                "child-session",
                str(workspace),
                core.revision_id,
                parent_session_id="root-session",
                root_session_id="root-session",
                depth=1,
                birth={"root_id": "synthetic-captured-root", "root_action_budget": None},
            )
            assert core.store.session_rows(str(workspace), limit=2)[0].session_id == "child-session"
        command = [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--json"]
        shown = subprocess.run([*command, "session", "show", "latest"], capture_output=True, text=True, timeout=20)
        assert shown.returncode == 0, shown.stderr
        assert json.loads(shown.stdout)["session_id"] == "root-session"
        explicit_child = subprocess.run([*command, "session", "show", "child-s"], capture_output=True, text=True, timeout=20)
        assert explicit_child.returncode == 0, explicit_child.stderr
        assert json.loads(explicit_child.stdout)["session_id"] == "child-session"
        continued = subprocess.run([*command, "run", "-c", "root second"], input="", capture_output=True, text=True, timeout=30)
        assert continued.returncode == 0, (continued.stdout, continued.stderr)
        result = json.loads(continued.stdout)
        assert (result["session_id"], result["output"]) == ("root-session", "CONTINUED-ROOT")
        assert len(server.requests) == 2
        messages = server.requests[-1]["messages"]
        assert isinstance(messages, list)
        assert [message["content"] for message in messages if message["role"] == "user"] == ["root first", "root second"]
        with SqliteStore(state / "voidcode.db") as store:
            assert store.session_row("root-session").turn == 2
            assert store.session_row("child-session").turn == 0
