from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from voidcode.bootstrap import adopt_generation, open_core
from voidcode.cli import main
from voidcode.config import dumps_toml
from voidcode.core.state_lock import StateDirectoryBusy, state_directory_lease
from voidcode.core.storage.store import (
    DATABASE_FILENAME,
    ForeignDatabaseError,
    SqliteStore,
    open_read_only,
)
from voidcode.maintenance.pruning import compact_state_database, prune_state_branch


def _workspace(path: Path) -> Path:
    path.mkdir()
    (path / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}), encoding="utf-8")
    return path


def test_shared_state_writers_exclude_compaction_across_processes(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = _workspace(tmp_path / "first")
    second = _workspace(tmp_path / "second")
    command = [sys.executable, "-m", "voidcode", "--workspace", str(first), "--state-dir", str(state), "state", "compact"]

    with open_core(first, state_dir=state) as first_core, open_core(second, state_dir=state) as second_core:
        first_core.create_session("first")
        second_core.create_session("second")
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        assert result.returncode == 1
        assert "state directory is in use" in json.loads(result.stdout)["error"]

    result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
    assert json.loads(result.stdout)["wal_checkpointed"] is True


def test_maintenance_refuses_startup_and_offline_mutations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = _workspace(tmp_path / "workspace")
    state = tmp_path / "state"
    with state_directory_lease(state, exclusive=True), pytest.raises(StateDirectoryBusy, match="maintenance is in progress"):
        open_core(workspace, state_dir=state)
    assert not (state / DATABASE_FILENAME).exists()
    assert not (state / "private").exists()
    assert not (state / "process-spool").exists()

    with open_core(workspace, state_dir=state) as core:
        core.create_session("branch")
    with state_directory_lease(state, exclusive=True):
        with pytest.raises(StateDirectoryBusy, match="maintenance is in progress"):
            adopt_generation(workspace=workspace, state_dir=state, session_id="branch")
        assert main(["--workspace", str(workspace), "--state-dir", str(state), "session", "archive", "branch"]) == 1
        assert "maintenance is in progress" in json.loads(capsys.readouterr().out)["error"]
    with SqliteStore(state / DATABASE_FILENAME, create=False) as store:
        assert store.session("branch").archived_at is None


def test_state_compact_reclaims_pages_and_preserves_history_and_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = _workspace(tmp_path / "workspace")
    state = tmp_path / "state"
    database = state / DATABASE_FILENAME
    with open_core(workspace, state_dir=state) as core:
        core.create_session("branch")
        for child_id in ("z-child", "a-child"):
            core.store.create_child_session(
                child_id,
                str(workspace),
                core.revision_id,
                parent_session_id="branch",
                root_session_id="branch",
                depth=1,
                birth={"root_id": "action", "root_action_budget": None},
            )
            if child_id == "z-child":
                core.create_session("gap-session")
                core.set_session_archived("gap-session", archived=True)
        for continuation_id in ("z-work", "gap-work", "a-work"):
            core.store.enqueue_continuation(continuation_id, "probe", "branch", "probe", "", core.revision_id, {}, root_id="action")
        archived = core.set_session_archived("branch", archived=True)
        history = core.store.events("branch")

    prune_state_branch(state, workspace=str(workspace), session_id="gap-session")
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DELETE FROM continuations WHERE continuation_id = 'gap-work'")
        session_order = connection.execute("SELECT insertion_order, session_id FROM sessions ORDER BY insertion_order").fetchall()
        continuation_order = connection.execute("SELECT insertion_order, continuation_id FROM continuations ORDER BY insertion_order").fetchall()
        connection.execute("CREATE TABLE scratch (value BLOB)")
        connection.execute("INSERT INTO scratch VALUES (zeroblob(1048576))")
        connection.commit()
        connection.execute("DROP TABLE scratch")
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] > 0
    physical_bytes = database.stat().st_size

    assert main(["--workspace", str(workspace), "--state-dir", str(state), "state", "compact"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sqlite_bytes_before"] == physical_bytes
    assert report["sqlite_bytes_after"] == database.stat().st_size < physical_bytes
    assert report["wal_checkpointed"] is True
    with SqliteStore(database, create=False) as store:
        assert store.session("branch") == archived
        assert store.events("branch") == history
        assert [row.session_id for row in store.descendant_sessions("branch")] == ["z-child", "a-child"]
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT insertion_order, session_id FROM sessions ORDER BY insertion_order").fetchall() == session_order
        continuations = connection.execute("SELECT insertion_order, continuation_id FROM continuations ORDER BY insertion_order").fetchall()
        assert continuations == continuation_order
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("DELETE FROM session_events")


def test_state_compact_requires_existing_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = _workspace(tmp_path / "workspace")
    state = tmp_path / "state"
    assert main(["--workspace", str(workspace), "--state-dir", str(state), "state", "compact"]) == 1
    assert "database does not exist" in json.loads(capsys.readouterr().out)["error"]
    assert not state.exists()


def test_state_compact_reports_a_checkpoint_held_by_a_reader(tmp_path: Path) -> None:
    database = tmp_path / DATABASE_FILENAME
    with SqliteStore(database):
        pass
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE scratch (value BLOB)")
        connection.execute("INSERT INTO scratch VALUES (zeroblob(1048576))")
        connection.commit()
        connection.execute("DROP TABLE scratch")
    with closing(open_read_only(database)) as reader:
        reader.execute("BEGIN")
        original_pages = reader.execute("PRAGMA page_count").fetchone()[0]
        report = compact_state_database(tmp_path)
        assert report.sqlite_bytes_after < report.sqlite_bytes_before
        assert report.wal_checkpointed is False
        assert reader.execute("PRAGMA page_count").fetchone()[0] == original_pages
    assert compact_state_database(tmp_path).wal_checkpointed is True


def test_state_compact_rejects_a_database_hard_link_in_another_state_directory(tmp_path: Path) -> None:
    state = tmp_path / "state"
    database = state / DATABASE_FILENAME
    with SqliteStore(database):
        pass
    alias = tmp_path / "alias"
    alias.mkdir()
    os.link(database, alias / DATABASE_FILENAME)
    original = database.read_bytes()
    with pytest.raises(ForeignDatabaseError, match="multiple hard links"):
        compact_state_database(alias)
    assert database.read_bytes() == original
