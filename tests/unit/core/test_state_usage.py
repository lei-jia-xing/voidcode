"""State usage through the offline CLI over a real SQLite and CAS fixture."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from voidcode.cli import main
from voidcode.core.artifacts import ArtifactStore
from voidcode.core.storage.store import DATABASE_FILENAME, EventDraft, SessionStatus, SqliteStore, StagedStateUpdate
from voidcode.sdk.services import ArtifactReference


def _spill(store: ArtifactStore, data: bytes) -> ArtifactReference:
    spill_id, spill = store.start_spill("text/plain", owner="probe")
    spill.append(data)
    return ArtifactReference(*store.finish(spill_id))


def test_state_usage_counts_live_files_and_historical_artifact_mentions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text("broken [ config", encoding="utf-8")
    state = tmp_path / "state"
    artifacts = ArtifactStore(state / "artifacts")
    event_only = _spill(artifacts, b"event")
    state_history_only = _spill(artifacts, b"history")
    unmentioned = _spill(artifacts, b"unmentioned")
    spool = state / "process-spool" / "child"
    spool.mkdir(parents=True)
    (spool / "stdout.log").write_bytes(b"abc")
    (state / "extra").write_bytes(b"extra")
    if os.name != "nt":
        (artifacts.root / ("a" * 64)).symlink_to(state / "extra")
        (spool / "linked-dir").symlink_to(artifacts.root, target_is_directory=True)

    args = ["--workspace", str(workspace), "--state-dir", str(state), "state", "usage"]
    with SqliteStore(state / DATABASE_FILENAME) as store:
        revision = store.put_revision({"probe": True})
        other_workspace = str(tmp_path / "other-workspace")
        store.record_workspace_revision(other_workspace, revision)
        store.create_session("other", other_workspace, revision)
        store.commit_staged(
            "other",
            run_id="run",
            revision_id=revision,
            events=(EventDraft("probe.notice", "plugin", "probe", {"description": f"Result: {event_only.uri}."}),),
            status=SessionStatus.COMPLETED,
            staged_state=(StagedStateUpdate("probe", "session", "other", {"history": state_history_only.sha256}, 0, 1),),
        )
        store.commit_staged(
            "other",
            run_id="run",
            revision_id=revision,
            events=(),
            status=SessionStatus.COMPLETED,
            staged_state=(StagedStateUpdate("probe", "session", "other", {}, 1, 1),),
        )
        before = store.session("other")

        assert main(args) == 0
        assert json.loads(capsys.readouterr().out)["artifact_mentions"] is None
        assert main([*args, "--artifact-references"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert store.session("other") == before

    assert report["database"]["files"] >= 1
    assert report["database"]["bytes"] >= (state / DATABASE_FILENAME).stat().st_size > 0
    assert report["sqlite_freelist_bytes"] >= 0
    assert report["process_spool"] == {"files": 1, "bytes": 3}
    assert report["other"] == {"files": 1, "bytes": 5}
    assert report["artifacts"] == {"files": 6, "bytes": event_only.bytes + state_history_only.bytes + unmentioned.bytes + 3 * len("text/plain")}
    assert report["artifact_mentions"] == {
        "mentioned": {"files": 2, "bytes": event_only.bytes + state_history_only.bytes},
        "unmentioned": {"files": 1, "bytes": unmentioned.bytes},
    }
    for field in ("files", "bytes"):
        assert report["total"][field] == sum(report[section][field] for section in ("database", "artifacts", "process_spool", "other"))
    assert (artifacts.root / unmentioned.sha256).read_bytes() == b"unmentioned"


def test_state_usage_fresh_workspace_leaves_state_absent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert main(["--workspace", str(workspace), "--state-dir", str(state), "state", "usage", "--artifact-references"]) == 0
    report = json.loads(capsys.readouterr().out)
    empty = {"files": 0, "bytes": 0}
    assert report["total"] == empty
    assert report["sqlite_freelist_bytes"] is None
    assert report["artifact_mentions"] == {"mentioned": empty, "unmentioned": empty}
    assert not state.exists()


def test_state_usage_refuses_foreign_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    state.mkdir()
    database = state / DATABASE_FILENAME
    database.write_bytes(b"foreign database bytes")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert main(["--workspace", str(workspace), "--state-dir", str(state), "state", "usage"]) == 1
    assert "unsupported database file" in json.loads(capsys.readouterr().out)["error"]
    assert database.read_bytes() == b"foreign database bytes"
