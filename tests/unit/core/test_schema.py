from __future__ import annotations

import sqlite3
from importlib.resources import files

import pytest

from voidcode.core.storage.store import APPLICATION_ID, SCHEMA_VERSION


def test_historical_facts_cannot_be_rewritten_or_orphaned() -> None:
    with sqlite3.connect(":memory:") as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(files("voidcode.core.storage").joinpath("schema.sql").read_text(encoding="utf-8"))
        connection.execute("INSERT INTO revisions VALUES ('revision', 1, '{}')")
        connection.execute(
            "INSERT INTO sessions VALUES ('session', '/workspace', 'running', 'revision', 'run', 1, 1, 1, 1, NULL, 'session', 0, NULL)"
        )
        connection.execute("INSERT INTO session_events VALUES ('session', 1, 'run', 'tool.completed', 'tool', 'model', 'revision', '{}', 2)")
        for statement in (
            "UPDATE session_events SET payload_json = '{\"changed\":true}'",
            "DELETE FROM session_events",
            "UPDATE revisions SET payload_json = '{\"changed\":true}'",
            "DELETE FROM revisions",
            "INSERT INTO session_events VALUES ('session', 2, 'run', 'tool.completed', 'tool', 'model', 'missing', '{}', 2)",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
        assert connection.execute("SELECT payload_json FROM session_events").fetchall() == [("{}",)]
        assert connection.execute("SELECT payload_json FROM revisions").fetchall() == [("{}",)]


def test_v7_database_refused_and_v8_database_boots(tmp_path: pytest.TempPathFactory) -> None:
    from pathlib import Path

    from voidcode.core.storage.store import ForeignDatabaseError, SqliteStore

    schema_sql = files("voidcode.core.storage").joinpath("schema.sql").read_text(encoding="utf-8")

    # Wrong application_id: correct tables, but not a voidcode database.
    foreign_id_path = Path(tmp_path) / "test_foreign_id.db"
    with sqlite3.connect(foreign_id_path) as conn:
        conn.executescript(schema_sql)
        conn.execute("PRAGMA application_id = 1234")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    with pytest.raises(ForeignDatabaseError, match="unsupported identity"):
        SqliteStore(foreign_id_path)

    # Wrong user_version: a legacy schema (v7) this build refuses to read.
    legacy_path = Path(tmp_path) / "test_v7.db"
    with sqlite3.connect(legacy_path) as conn:
        conn.executescript(schema_sql)
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    with pytest.raises(ForeignDatabaseError, match="unsupported identity"):
        SqliteStore(legacy_path)

    v8_path = Path(tmp_path) / "test_v8.db"
    with SqliteStore(v8_path):
        pass
    assert v8_path.is_file()
    with sqlite3.connect(v8_path) as conn:
        assert conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
        indexes = {row[1] for row in conn.execute("PRAGMA index_list('sessions')").fetchall()}
        assert "sessions_workspace_updated_idx" in indexes
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert {"session_state_history", "session_child_bindings"} <= tables
