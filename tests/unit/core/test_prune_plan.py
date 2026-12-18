from __future__ import annotations

import json
from pathlib import Path

import pytest

from voidcode.cli import main
from voidcode.core.events import EventType
from voidcode.core.storage.store import (
    DATABASE_FILENAME,
    BackgroundAction,
    CheckpointKind,
    EventDraft,
    ForkChildSpec,
    SessionStatus,
    SqliteStore,
    StagedConfirmation,
)


def test_prune_plan_reports_preserved_branches_and_pending_work(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text("[invalid", encoding="utf-8")
    state = tmp_path / "state"
    database = state / DATABASE_FILENAME
    args = ["--workspace", str(workspace), "--state-dir", str(state), "session", "prune-plan"]
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("source", str(workspace), revision)
        child = store.create_child_session(
            "child",
            str(workspace),
            revision,
            parent_session_id="source",
            root_session_id="source",
            depth=1,
            birth={"root_id": "action", "root_action_budget": None},
        )
        store.fork_session_tree(
            source_session_id="source",
            new_session_id="derived",
            workspace=str(workspace),
            revision_id=revision,
            through_sequence=0,
            rewound_user_sequence=None,
            turn_count=0,
            expected_last_event_sequence=0,
            children=(
                ForkChildSpec(
                    logical_child_id="child",
                    physical_child_id="forked-child",
                    source_child_id="child",
                    parent_session_id="derived",
                    root_session_id="derived",
                    depth=1,
                    through_sequence=child.last_event_sequence,
                    turn_count=0,
                    status=SessionStatus.IDLE,
                    expected_last_event_sequence=child.last_event_sequence,
                ),
            ),
        )
        store.commit_staged(
            "source",
            run_id="unfinished",
            revision_id=revision,
            status=SessionStatus.INTERRUPTED,
            checkpoint_kind=CheckpointKind.INTERRUPTED,
            checkpoint_payload={},
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "pending"}),),
            staged_confirmations=(StagedConfirmation("confirm", "probe", "probe.run", {}, "notice", {}),),
        )
        store.enqueue_continuation("later", "probe", "child", "probe", "", revision, {}, root_id="action")
        store.commit_staged(
            "child",
            run_id="run",
            revision_id=revision,
            events=(),
            status=SessionStatus.IDLE,
            background_action=BackgroundAction(
                action_id="action-id", owner="probe", payload={}, root_id="action", root_action_budget=None, visible_tools=(), readonly=True
            ),
        )
        assert main([*args, "source"]) == 1
        assert "must be archived" in json.loads(capsys.readouterr().out)["error"]

        store.set_session_archived("derived", workspace=str(workspace), archived=True)
        archived = store.set_session_archived("source", workspace=str(workspace), archived=True)
        events = store.events("source")

        assert main([*args, "child"]) == 1
        assert "root session 'source'" in json.loads(capsys.readouterr().out)["error"]
        assert main([*args, "source"]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["session_count"] == 2
        assert plan["event_count"] == len(events) + len(store.events("child"))
        assert plan["event_payload_bytes"] > 0
        assert plan["archived_at"] == archived.archived_at
        assert {(row["kind"], row["session_id"], row["reference_id"]) for row in plan["known_blockers"]} == {
            ("background_action", "child", "action-id"),
            ("checkpoint", "source", "unfinished"),
            ("child_binding", "derived", "child"),
            ("confirmation", "source", "confirm"),
            ("continuation", "child", "later"),
            ("rewind_source", "derived", "source"),
            ("rewind_source", "forked-child", "child"),
        }
        assert store.session("source") == archived
        assert store.events("source") == events


def test_prune_plan_scopes_the_target_to_the_workspace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other_workspace = tmp_path / "other"
    other_workspace.mkdir()
    state = tmp_path / "state"
    database = state / DATABASE_FILENAME
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("archived", str(workspace), revision)
        store.set_session_archived("archived", workspace=str(workspace), archived=True)
    before = database.read_bytes()

    args = ["--state-dir", str(state), "--workspace"]
    assert main([*args, str(other_workspace), "session", "prune-plan", "archived"]) == 1
    assert "belongs to another workspace" in json.loads(capsys.readouterr().out)["error"]
    assert main([*args, str(workspace), "session", "prune-plan", "archived"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["known_blockers"] == []
    assert report["session_count"] == report["event_count"] == 1
    assert database.read_bytes() == before
