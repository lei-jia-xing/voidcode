"""Unit tests for the subagents plugin's ``conflict://`` ResourceReader."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from voidcode.capabilities.worktrees import (
    bind_worktree_child,
    create_worktree,
    load_conflict_worktree,
    merge_worktree,
    remove_worktree,
)
from voidcode.plugins.subagents.conflict_reader import CONFLICT_READER
from voidcode.sdk.provider import AbortSignal
from voidcode.sdk.resources import (
    CancelledError,
    ResourceEnumRequest,
    ResourceReadRequest,
    ResourceSearchRequest,
)
from voidcode.sdk.testing import MemoryResourceReaderServices, make_resource_caller


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")


def _create_conflict(repo: Path) -> str:
    wt = create_worktree(repo, worktree_id="wt-conflict")
    bind_worktree_child(wt, "child-conflict")
    (wt.worktree_path / "app.py").write_text("VALUE = 'child'\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 'parent'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "parent edit")
    res = merge_worktree(wt)
    assert res.clean is False
    return wt.worktree_id


def test_conflict_reader_index_summary_file_enum_and_search(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    caller = make_resource_caller(workspace=repo)
    services = MemoryResourceReaderServices()

    empty = CONFLICT_READER.handler(ResourceReadRequest(uri="conflict://"), caller, services)
    assert empty is not None
    assert "No preserved worktree merge conflicts." in empty.output.text

    wt_id = _create_conflict(repo)
    assert CONFLICT_READER.enumerate is not None
    enum_all = CONFLICT_READER.enumerate(ResourceEnumRequest(uri="conflict://"), caller, services)
    assert enum_all is not None
    uris = [entry.uri for entry in enum_all.entries]
    assert f"conflict://{wt_id}" in uris
    assert f"conflict://{wt_id}/app.py" in uris

    enum_filtered = CONFLICT_READER.enumerate(ResourceEnumRequest(uri="conflict://", pattern="*.py"), caller, services)
    assert enum_filtered is not None
    assert [entry.uri for entry in enum_filtered.entries] == [f"conflict://{wt_id}/app.py"]

    index_page = CONFLICT_READER.handler(ResourceReadRequest(uri="conflict://"), caller, services)
    assert index_page is not None
    assert f"conflict://{wt_id}" in index_page.output.text

    summary = CONFLICT_READER.handler(ResourceReadRequest(uri=f"conflict://{wt_id}"), caller, services)
    assert summary is not None
    assert f"Worktree conflict: {wt_id}" in summary.output.text
    assert f"conflict://{wt_id}/app.py" in summary.output.text

    file_page = CONFLICT_READER.handler(ResourceReadRequest(uri=f"conflict://{wt_id}/app.py"), caller, services)
    assert file_page is not None
    assert "<<<<<<<" in file_page.output.text
    assert "VALUE = 'child'" in file_page.output.text

    assert CONFLICT_READER.search is not None
    hits = CONFLICT_READER.search(ResourceSearchRequest(uri="conflict://", pattern="VALUE = 'child'"), caller, services)
    assert hits is not None
    assert any(match.uri == f"conflict://{wt_id}/app.py" for match in hits.matches)

    loaded = load_conflict_worktree(repo, wt_id)
    assert loaded is not None
    remove_worktree(loaded)


def test_conflict_reader_guards_and_errors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_id = _create_conflict(repo)
    caller = make_resource_caller(workspace=repo)
    services = MemoryResourceReaderServices()

    assert CONFLICT_READER.handler(ResourceReadRequest(uri="conflict://missing-wt"), caller, services) is None
    assert CONFLICT_READER.handler(ResourceReadRequest(uri=f"conflict://{wt_id}/missing.py"), caller, services) is None

    with pytest.raises(ValueError, match="invalid conflict file path"):
        CONFLICT_READER.handler(ResourceReadRequest(uri=f"conflict://{wt_id}/../app.py"), caller, services)

    with pytest.raises(ValueError, match="byte_offset"):
        CONFLICT_READER.handler(ResourceReadRequest(uri=f"conflict://{wt_id}", byte_offset=0), caller, services)

    signal = AbortSignal(cancelled=True)
    cancelled_caller = make_resource_caller(workspace=repo, abort_signal=signal)
    with pytest.raises(CancelledError):
        CONFLICT_READER.handler(ResourceReadRequest(uri="conflict://"), cancelled_caller, services)

    loaded = load_conflict_worktree(repo, wt_id)
    assert loaded is not None
    remove_worktree(loaded)
