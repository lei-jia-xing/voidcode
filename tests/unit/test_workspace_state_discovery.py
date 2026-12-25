"""Read-only recovery and state discovery use the original canonical workspace identity."""

import json
import os
from pathlib import Path

import pytest

from voidcode import cli
from voidcode._paths import state_directory, state_root
from voidcode.capabilities.worktrees import default_worktree_base
from voidcode.core.storage._database import DATABASE_FILENAME, DatabaseChangedError, inspect_database
from voidcode.core.storage.store import SqliteStore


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


def test_settled_inspection_has_no_sidecars_and_rejects_incomplete_wal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    directory = state_directory(workspace)
    directory.mkdir(parents=True)
    db = directory / DATABASE_FILENAME
    with SqliteStore(db):
        pass
    args = ["-C", str(workspace), "--json", "state", "usage"]
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["state_dir"] == str(directory)
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert set(directory.iterdir()) == {db}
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
