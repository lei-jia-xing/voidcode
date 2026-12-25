"""The CLI and interactive client share one workspace-scoped reference resolver."""

from pathlib import Path

import pytest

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
        for index in range(110):
            store.create_session(f"new-{index:03}", workspace, revision)
        assert len(store.session_rows(workspace, limit=100)) == 100
        assert store.resolve_session_reference(workspace, "old") == "old-match"
        assert store.resolve_session_reference(other, "old") == "old-foreign"
        with pytest.raises(ValueError, match="ambiguous session prefix"):
            store.resolve_session_reference(workspace, "new-")
    assert inspect_session_reference(database, workspace, "old") == "old-match"
    assert inspect_session_reference(database, workspace, "old-foreign") == "old-foreign"
    assert inspect_session_reference(database, workspace, "latest") == "new-109"
