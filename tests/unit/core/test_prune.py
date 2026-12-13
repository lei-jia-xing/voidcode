from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from voidcode.cli import main
from voidcode.core.artifacts import ArtifactStore
from voidcode.core.events import EventType
from voidcode.core.state_lock import StateDirectoryBusy, state_directory_lease
from voidcode.core.storage.prune_plan import inspect_prune_plan
from voidcode.core.storage.pruning import PruneBlocked
from voidcode.core.storage.store import DATABASE_FILENAME, EventDraft, SessionStatus, SqliteStore, StagedStateUpdate, prune_state_branch


def test_prune_removes_only_the_archived_branch_and_reserves_its_ids(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    database = state / DATABASE_FILENAME
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(str(workspace), revision)
        for session in ("branch", "retained"):
            store.create_session(session, str(workspace), revision)
            store.commit_staged(
                session,
                run_id=f"run-{session}",
                revision_id=revision,
                events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": f"message for {session}"}),),
                status=SessionStatus.COMPLETED,
                staged_state=(StagedStateUpdate("probe", "session", session, {"value": 1}, 0, 1),),
            )
        store.create_child_session(
            "descendant",
            str(workspace),
            revision,
            parent_session_id="branch",
            root_session_id="branch",
            depth=1,
            birth={"root_id": "action", "root_action_budget": None},
        )
        store.set_session_archived("branch", workspace=str(workspace), archived=True)
        retained_events = store.events("retained")

    args = ["--workspace", str(workspace), "--state-dir", str(state), "session", "prune", "branch"]
    with pytest.raises(SystemExit) as failure:
        main(args)
    assert failure.value.code == 2
    capsys.readouterr()
    with state_directory_lease(state), pytest.raises(StateDirectoryBusy, match="in use"):
        prune_state_branch(state, workspace=str(workspace), session_id="branch")
    assert main([*args, "--confirm"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["session_count"] == 2
    assert receipt["event_count"] == 3
    assert receipt["event_payload_bytes"] > 0
    assert main([*args, "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out) == receipt

    with SqliteStore(database, create=False) as store:
        assert store.events("retained") == retained_events
        assert [session.session_id for session in store.sessions(str(workspace))] == ["retained"]
        for session in ("branch", "descendant"):
            with pytest.raises(KeyError, match="unknown session"):
                store.session(session)
            with pytest.raises(sqlite3.IntegrityError, match="identifier was pruned"):
                store.create_session(session, str(workspace), revision)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT session_id FROM session_state_history").fetchall() == [("retained",)]
        assert connection.execute("SELECT scope_key FROM plugin_state").fetchall() == [("retained",)]
        with pytest.raises(sqlite3.IntegrityError, match="session events are immutable"):
            connection.execute("DELETE FROM session_events WHERE session_id = 'retained'")


def test_prune_rechecks_references_added_after_preview(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = str(tmp_path / "workspace")
    another = str(tmp_path / "another")
    database = state / DATABASE_FILENAME
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.record_workspace_revision(another, revision)
        store.create_session("archive-candidate", workspace, revision)
        store.create_session("retained", another, revision)
        store.set_session_archived("archive-candidate", workspace=workspace, archived=True)
        plan = inspect_prune_plan(database, workspace=workspace, session_id="archive-candidate")
        assert plan.known_blockers == ()
        store.commit_staged(
            "retained",
            run_id="retained-run",
            revision_id=revision,
            status=SessionStatus.COMPLETED,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "See transcript://archive-candidate."}),),
        )

    with pytest.raises(PruneBlocked) as error:
        prune_state_branch(state, workspace=workspace, session_id="archive-candidate")
    (blocker,) = error.value.plan.known_blockers
    assert blocker.kind == "persisted_reference"
    assert blocker.session_id == "retained"
    assert blocker.reference_id == "archive-candidate"
    with SqliteStore(database, create=False) as store:
        assert store.session("archive-candidate").archived_at == plan.archived_at


def test_prune_follows_session_links_in_artifacts_that_will_survive(tmp_path: Path) -> None:
    database = tmp_path / DATABASE_FILENAME
    workspace = str(tmp_path / "workspace")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    spill_id, spill = artifacts.start_spill("text/plain", owner="probe")
    spill.append(b"Open transcript://archive-candidate for the preceding turn.")
    digest, _, _ = artifacts.finish(spill_id)
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        for session_id in ("archive-candidate", "retained"):
            store.create_session(session_id, workspace, revision)
        reference = EventDraft("test.output", "probe", "probe", {"ref": f"artifact://{digest}"})
        store.commit_staged("archive-candidate", run_id="root", revision_id=revision, events=(reference,), status=SessionStatus.COMPLETED)
        store.set_session_archived("archive-candidate", workspace=workspace, archived=True)
        assert inspect_prune_plan(database, workspace=workspace, session_id="archive-candidate").known_blockers == ()
        store.commit_staged("retained", run_id="other", revision_id=revision, events=(reference,), status=SessionStatus.COMPLETED)
    with pytest.raises(PruneBlocked) as exc:
        prune_state_branch(tmp_path, workspace=workspace, session_id="archive-candidate")
    (blocker,) = exc.value.plan.known_blockers
    assert blocker.kind == "state_file_reference"
    assert blocker.reference_id == "archive-candidate"
    assert blocker.state_file is not None and Path(blocker.state_file) == Path("artifacts", digest)


def test_prune_rolls_back_the_receipt_when_a_delete_fails(tmp_path: Path) -> None:
    database = tmp_path / DATABASE_FILENAME
    workspace = str(tmp_path / "workspace")
    with SqliteStore(database) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.create_session("archived", workspace, revision)
        store.set_session_archived("archived", workspace=workspace, archived=True)

    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            """
            CREATE TRIGGER test_refuse_session_delete BEFORE DELETE ON sessions
            BEGIN SELECT RAISE(ABORT, 'test deletion refused'); END
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="test deletion refused"):
            prune_state_branch(tmp_path, workspace=workspace, session_id="archived")
        assert connection.execute("SELECT count(*) FROM pruned_branches").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM pruned_sessions").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM session_events").fetchone() == (1,)
        connection.execute("DROP TRIGGER test_refuse_session_delete")

    assert prune_state_branch(tmp_path, workspace=workspace, session_id="archived").event_count == 1
