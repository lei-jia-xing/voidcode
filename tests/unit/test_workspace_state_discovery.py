"""Read-only recovery and state discovery use the original canonical workspace identity."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode import cli
from voidcode._paths import state_directory, state_root
from voidcode.capabilities.worktrees import default_worktree_base
from voidcode.core.events import EventType
from voidcode.core.storage._database import DATABASE_FILENAME, DatabaseChangedError, inspect_database
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore


def test_relative_xdg_never_uses_the_launch_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    for value in ("relative", "", str(tmp_path / "explicit")):
        monkeypatch.setenv("XDG_STATE_HOME", value)
        expected = (Path(value) if Path(value).is_absolute() else home / ".local/state") / "voidcode"
        for cwd in (home, tmp_path):
            monkeypatch.chdir(cwd)
            assert state_root() == expected
            assert default_worktree_base(home).is_relative_to(expected)
    assert list(home.iterdir()) == []


def test_inventory_and_read_only_history_after_rename(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    left, right, same_name = (tmp_path / path for path in ("a/b-c", "a-b/c", "sibling/b-c"))
    for ws in (left, right, same_name):
        ws.mkdir(parents=True)
        directory = state_directory(ws)
        directory.mkdir(parents=True)
        with SqliteStore(directory / DATABASE_FILENAME) as store:
            revision = store.put_revision({})
            store.record_workspace_revision(str(ws), revision)
            store.create_session(ws.parent.name, str(ws), revision)
    left_state = state_directory(left)
    if os.name != "nt":
        alias = tmp_path / "alias"
        alias.symlink_to(left, target_is_directory=True)
        assert state_directory(alias) == left_state
        assert cli.main(["-C", str(alias), "--json", "session", "list"]) == 0
        assert [s["session_id"] for s in json.loads(capsys.readouterr().out)["sessions"]] == ["a"]
    moved = left.rename(tmp_path / "renamed")
    assert cli.main(["--json", "state", "list"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == []
    assert {e["workspace"]: (e["state_dir"], e["present"]) for e in report["workspaces"]} == {
        str(ws): (str(state_directory(ws, allow_missing=True)), ws != left) for ws in (left, right, same_name)
    }
    for ws, expected in ((left, ["a"]), (moved, []), (right, ["a-b"]), (same_name, ["sibling"])):
        assert cli.main(["-C", str(ws), "--json", "session", "list"]) == 0
        assert [s["session_id"] for s in json.loads(capsys.readouterr().out)["sessions"]] == expected
    assert cli.main(["-C", str(left), "--json", "session", "export", "latest", "--format", "md"]) == 0
    assert json.loads(capsys.readouterr().out)["session_id"] == "a"
    assert cli.main(["-C", str(left), "session", "new"]) != 0
    assert not left.exists() and not state_directory(moved).exists()
    assert sorted(p.name for p in left_state.iterdir()) == [DATABASE_FILENAME]


@pytest.mark.parametrize("has_session", [True, False])
def test_missing_custom_state_inventory_lists_exact_retained_context(tmp_path: Path, capsys: pytest.CaptureFixture[str], has_session: bool) -> None:
    workspace = tmp_path / ("old project's history" if sys.platform != "win32" else "old project history")
    workspace.mkdir()
    directory = tmp_path / "custom state"
    directory.mkdir()
    database = directory / DATABASE_FILENAME
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        if has_session:
            store.create_session("retained", str(workspace), revision)
            store.commit_staged(
                "retained",
                run_id="fixture-run",
                revision_id=revision,
                events=(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "recover this history"}),),
                status=SessionStatus.IDLE,
            )
            store.set_session_archived("retained", workspace=str(workspace), archived=True)
    workspace.rename(tmp_path / "moved")
    before = database.read_bytes()
    assert cli.main(["--text", "state", "list", "--state-dir", str(directory)]) == 0
    output = capsys.readouterr().out
    hint = next(line.strip().removeprefix("List retained sessions: ") for line in output.splitlines() if "List retained sessions: " in line)
    copied = shlex.split(hint)
    assert copied == ["voidcode", "--workspace", str(workspace), "--state-dir", str(directory), "session", "list", "--include-archived"]
    assert "latest" not in output
    assert "export SESSION_ID --format md" in output

    # Execute the advertised command from a different cwd with no implicit
    # custom state-dir or workspace configuration.
    launcher = [sys.executable, "-m", "voidcode"]
    result = subprocess.run([*launcher, "--json", *copied[1:]], cwd=tmp_path, text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    rows = json.loads(result.stdout)["sessions"]
    assert [row["session_id"] for row in rows] == (["retained"] if has_session else [])
    if has_session:
        exported = subprocess.run(
            [*launcher, *copied[1:-2], "export", rows[0]["session_id"], "--format", "md"], cwd=tmp_path, text=True, capture_output=True, timeout=20
        )
        assert exported.returncode == 0 and "recover this history" in exported.stdout

    assert cli.main(["--json", "state", "list", "--state-dir", str(directory)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "workspaces": [{"workspace": str(workspace), "state_dir": str(directory), "present": False}],
        "errors": [],
    }
    assert database.read_bytes() == before
    assert list(directory.iterdir()) == [database]


def test_empty_inventory_has_no_recovery_hint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "empty-state"
    directory.mkdir()
    with SqliteStore(directory / DATABASE_FILENAME):
        pass
    assert cli.main(["--text", "state", "list", "--state-dir", str(directory)]) == 0
    assert capsys.readouterr().out == "No recorded workspaces.\n"


def test_settled_inspection_has_no_sidecars_and_rejects_incomplete_wal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    directory = state_directory(workspace)
    directory.mkdir(parents=True)
    db = directory / DATABASE_FILENAME
    with SqliteStore(db) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("archived", str(workspace), revision)
        store.set_session_archived("archived", workspace=str(workspace), archived=True)
    args = ["-C", str(workspace), "--json", "state", "usage"]
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["state_dir"] == str(directory)
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert set(directory.iterdir()) == {db}
    before = db.read_bytes()
    for command in (("session", "prune-plan", "archived"), ("state", "gc")):
        assert cli.main(["-C", str(workspace), "--json", *command]) == 0
        capsys.readouterr()
        assert set(directory.iterdir()) == {db}
        assert db.read_bytes() == before
    # A writer appearing during an immutable read invalidates that result.
    wal = directory / (DATABASE_FILENAME + "-wal")
    with pytest.raises(DatabaseChangedError), inspect_database(db):
        wal.write_bytes(b"uncheckpointed")
    assert cli.main(args) == 1
    assert "Uncheckpointed WAL" in capsys.readouterr().out
    assert not (directory / (DATABASE_FILENAME + "-shm")).exists()


def test_inventory_reports_damaged_buckets_without_opening_links(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = state_root()
    root.mkdir(parents=True)
    broken = root / ("a" * 64)
    broken.mkdir()
    (broken / DATABASE_FILENAME).write_bytes(b"not a database")
    if os.name != "nt":
        (root / ("b" * 64)).symlink_to(broken, target_is_directory=True)
    (root / "auth.json").write_text("not workspace metadata")
    assert cli.main(["--json", "state", "list"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["workspaces"] == [] and len(report["errors"]) == 1
    assert str(broken) in report["errors"][0]
    assert sorted(p.name for p in broken.iterdir()) == [DATABASE_FILENAME]


def test_usage_reports_sidecars_in_concurrent_last_writer_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from voidcode.core.storage import _database

    workspace = tmp_path / "ws"
    workspace.mkdir()
    directory = state_directory(workspace)
    directory.mkdir(parents=True)
    db = directory / DATABASE_FILENAME
    writer = SqliteStore(db)
    try:
        revision = writer.put_revision({})
        writer.record_workspace_revision(str(workspace), revision)
        writer.create_session("retained", str(workspace), revision)
        wal, shm = (directory / (DATABASE_FILENAME + suffix) for suffix in ("-wal", "-shm"))
        assert wal.stat().st_size > 0 and shm.exists()
        open_read_only = _database.open_read_only
        checkpointed: list[bytes] = []

        def close_before_connect(database: Path, *, immutable: bool = False) -> sqlite3.Connection:
            assert not immutable
            writer.close()
            assert not wal.exists() and not shm.exists()
            checkpointed.append(db.read_bytes())
            return open_read_only(database, immutable=immutable)

        # Branch selection has already observed a live WAL. SQLite can create
        # sidecars when it opens the read after the last writer closes.
        with monkeypatch.context() as patch:
            patch.setattr(_database, "open_read_only", close_before_connect)
            assert cli.main(["-C", str(workspace), "--json", "state", "usage"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert checkpointed == [db.read_bytes()]
        actual = [path for path in (db, wal, shm) if path.exists()]
        assert report["database"] == {"files": len(actual), "bytes": sum(path.stat().st_size for path in actual)}
        assert cli.main(["-C", str(workspace), "--json", "session", "list"]) == 0
        assert [row["session_id"] for row in json.loads(capsys.readouterr().out)["sessions"]] == ["retained"]
    finally:
        writer.close()
