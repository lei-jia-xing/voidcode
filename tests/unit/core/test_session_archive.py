"""Reversible archive over the real storage and CLI surfaces."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from voidcode.cli import main
from voidcode.config import dumps_toml
from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
from voidcode.core.engine import Core
from voidcode.core.events import EventType
from voidcode.core.storage import open_read_only
from voidcode.core.storage.event_stream import read_session_snapshot
from voidcode.core.storage.store import APPLICATION_ID, ForeignDatabaseError, SessionArchived, SessionStatus, SqliteStore, StoreConflict
from voidcode.private_snapshots import FilePrivateSnapshotStore
from voidcode.projections.session import show_session
from voidcode.projections.trace import TraceProjector
from voidcode.projections.usage import UsageProjector


@pytest.fixture
def core(tmp_path: Path) -> Iterator[Core]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with Core(
        workspace=workspace,
        state_dir=tmp_path / "state",
        private_snapshot_store=FilePrivateSnapshotStore(tmp_path / "state"),
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=ExecutionConfig(policy=ExecutionPolicy()),
        plugins=(),
        revision_id="archive-revision",
        revision_payload={},
        auto_drain=False,
    ) as engine:
        yield engine


def _create_child(core: Core, parent: str) -> None:
    core.store.create_child_session(
        "child",
        str(core.workspace),
        core.revision_id,
        parent_session_id=parent,
        root_session_id=parent,
        depth=1,
        birth={"root_id": "action", "root_action_budget": None},
    )


def test_archive_pauses_one_branch_and_preserves_its_history(core: Core) -> None:
    original = core.create_session("original")
    branch = core.rewind_session(original.session_id, through_sequence=0, new_session_id="branch")
    nested = core.rewind_session(branch.session.session_id, through_sequence=1, new_session_id="nested")
    assert nested.session.forked_from_session_id == "branch"
    assert nested.session.forked_through_sequence == 1
    _create_child(core, "branch")
    branch_history = core.store.events("branch")
    child_history = core.store.events("child")

    with pytest.raises(ValueError, match="root session 'branch'"):
        core.set_session_archived("child", archived=True)
    archived = core.set_session_archived("branch", archived=True)
    assert archived.archived_at is not None
    assert core.set_session_archived("branch", archived=True) == archived
    assert core.session("child").archived_at == archived.archived_at
    assert {row.session_id for row in core.sessions()} == {"original", "nested"}
    assert {row.session_id for row in core.sessions(include_archived=True)} == {"original", "branch", "nested", "child"}
    assert show_session(core, "branch")["archived_at"] == archived.archived_at
    assert core.store.events("branch")[:-1] == branch_history
    assert core.store.events("child") == child_history
    with pytest.raises(SessionArchived, match="unarchive"):
        core.run("archived branch", session_id="branch")
    with pytest.raises(SessionArchived, match="unarchive"):
        core.resume("child")
    with pytest.raises(SessionArchived, match="unarchive"):
        core.rewind_session("branch", through_sequence=0)

    restored = core.set_session_archived("branch", archived=False)
    assert restored.archived_at is None and core.session("child").archived_at is None
    assert core.set_session_archived("branch", archived=False) == restored
    assert [event.event_type for event in core.store.events("branch")[len(branch_history) :]] == [
        EventType.SESSION_ARCHIVED,
        EventType.SESSION_UNARCHIVED,
    ]
    assert core.store.events("child") == child_history


def test_offline_show_observes_one_snapshot_during_archive(core: Core) -> None:
    original = core.create_session("branch")

    def archive_before_checkpoint_read(sql: str) -> None:
        if "FROM checkpoints" in sql:
            core.set_session_archived("branch", archived=True)

    with closing(open_read_only(core.store.path)) as reader:
        reader.set_trace_callback(archive_before_checkpoint_read)
        snapshot = read_session_snapshot(reader, "branch", workspace=str(core.workspace), events=True)
    assert snapshot.session == original
    assert snapshot.events == ()
    assert core.session("branch").archived_at is not None
    assert show_session(core, "branch", events=True)["last_event_sequence"] == 1
    assert "events" not in show_session(core, "branch")


def test_archive_refuses_an_active_child_atomically(core: Core) -> None:
    root = core.create_session("root")
    _create_child(core, root.session_id)
    core.store.commit_staged("child", revision_id=core.revision_id, run_id="active", events=(), status=SessionStatus.RUNNING)
    with pytest.raises(StoreConflict, match="child.*active work"):
        core.set_session_archived(root.session_id, archived=True)
    assert core.session("root") == root
    assert core.session("child").archived_at is None
    assert core.store.events("root") == ()


def test_scheduled_wakeup_pauses_until_unarchived(core: Core) -> None:
    root = core.create_session("root")
    core.store.schedule_wakeup("wakeup", "probe", str(core.workspace), root.session_id, {"text": "due"}, 0, root_action_id="action")
    core.set_session_archived(root.session_id, archived=True)
    assert core.store.claim_due_wakeups(str(core.workspace), 1, revision_id=core.revision_id, eligible_owners=("probe",)) == ([], [])
    assert core.store.wakeup_status("wakeup") == "pending"
    core.set_session_archived(root.session_id, archived=False)
    claims, skipped = core.store.claim_due_wakeups(str(core.workspace), 1, revision_id=core.revision_id, eligible_owners=("probe",))
    assert not skipped
    assert [wakeup.wakeup_id for wakeup, _ in claims] == ["wakeup"]


def test_pending_continuation_and_background_action_survive_archive(core: Core) -> None:
    core.create_session("root")
    core.store.enqueue_continuation("next", "probe", "root", "probe", "", core.revision_id, {"text": "later"}, root_id="action")
    core.store.enqueue_background_action("background", "probe", "root", core.revision_id, {"type": "later"}, root_id="action")
    core.set_session_archived("root", archived=True)
    assert core.store.claim_background_action(workspace=str(core.workspace), claim_identity={}) is None
    assert core.drain_continuations("root", _automatic=True) == ()
    with pytest.raises(SessionArchived):
        core.drain_continuations("root")
    assert [item.continuation_id for item in core.store.pending_continuations("root")] == ["next"]
    core.set_session_archived("root", archived=False)
    background = core.store.claim_background_action(workspace=str(core.workspace), claim_identity={})
    assert background is not None and background.continuation_id == "background"
    continuation, _ = core.store.claim_and_start_continuation(
        "root",
        "run",
        "turn",
        revision_id=core.revision_id,
        initial_root_budget=None,
        caller_chain=frozenset({"root"}),
        continuation_id="next",
    )
    assert continuation.continuation_id == "next"


def test_inflight_work_blocks_archiving_only_its_own_branch(core: Core) -> None:
    core.create_session("busy")
    core.create_session("settled")
    with core.dispatch("probe:pending", session_id="busy"):
        with pytest.raises(StoreConflict, match="busy.*active work"):
            core.set_session_archived("busy", archived=True)
        assert core.set_session_archived("settled", archived=True).archived_at is not None


def test_cli_archive_visibility_survives_core_restart(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}), encoding="utf-8")
    args = ["--workspace", str(workspace), "--state-dir", str(tmp_path / "state")]

    def run(*command: str) -> dict[str, object]:
        assert main([*args, *command]) == 0
        return json.loads(capsys.readouterr().out)

    assert run("create-session", "--session-id", "branch")["session_id"] == "branch"
    archived_at = run("archive", "branch")["archived_at"]
    assert type(archived_at) is int
    assert run("sessions") == {"sessions": []}
    visible = run("sessions", "--include-archived")["sessions"]
    assert isinstance(visible, list) and [row["archived_at"] for row in visible] == [archived_at]
    shown = run("show", "branch", "--events")
    assert shown["archived_at"] == archived_at
    events = shown["events"]
    assert isinstance(events, list) and [event["type"] for event in events] == [EventType.SESSION_ARCHIVED]
    assert main([*args, "run", "try an archived branch", "--session-id", "branch"]) == 1
    assert "session branch 'branch' is archived" in json.loads(capsys.readouterr().out)["error"]
    assert main([*args, "adopt", "--session-id", "branch"]) == 1
    assert "session branch 'branch' is archived" in json.loads(capsys.readouterr().out)["error"]
    assert run("unarchive", "branch")["session_id"] == "branch"
    visible = run("sessions")["sessions"]
    assert isinstance(visible, list) and [row["session_id"] for row in visible] == ["branch"]


def test_v10_state_is_refused_without_writing(tmp_path: Path) -> None:
    database = tmp_path / "voidcode.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        connection.execute("PRAGMA user_version = 10")
    original = database.read_bytes()
    with pytest.raises(ForeignDatabaseError, match="unsupported identity"):
        SqliteStore(database, create=False)
    assert database.read_bytes() == original
