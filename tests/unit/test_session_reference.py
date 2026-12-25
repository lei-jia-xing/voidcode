"""The CLI and interactive client share one workspace-scoped reference resolver."""

import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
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
