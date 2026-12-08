"""Unit tests for git worktree isolation, orphan pruning, 3-way merge, and conflict handling."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from voidcode.capabilities import worktrees as worktree_mod
from voidcode.capabilities.worktrees import (
    WorktreeRecord,
    bind_worktree_child,
    create_worktree,
    is_owner_alive,
    load_worktree_for_child,
    merge_worktree,
    prune_orphan_worktrees,
    remove_worktree,
    worktree_has_changes,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "base.txt").write_text("line 1\nline 2\nline 3\nline 4\nline 5\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "initial")


def test_worktrees_fail_visibly_outside_git_repository(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    with pytest.raises(ValueError, match="not a git repository"):
        create_worktree(non_git, base_dir=tmp_path / "wt")


def test_parallel_worktrees_disjoint_merge_and_three_way_same_file_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_dir = tmp_path / "worktrees"

    wt1 = create_worktree(repo, worktree_id="wt-one", base_dir=base_dir)
    wt2 = create_worktree(repo, worktree_id="wt-two", base_dir=base_dir)
    bind_worktree_child(wt1, "child-1", base_dir=base_dir)
    bind_worktree_child(wt2, "child-2", base_dir=base_dir)

    loaded = load_worktree_for_child(repo, "child-1", base_dir=base_dir)
    assert loaded is not None and loaded.worktree_id == "wt-one"
    assert wt1.worktree_path != repo and wt2.worktree_path != repo
    assert not worktree_has_changes(wt1)

    # Child 1 edits a new file + top of base.txt; parent stays untouched until merge.
    (wt1.worktree_path / "feature_a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (wt1.worktree_path / "base.txt").write_text("LINE 1 EDITED\nline 2\nline 3\nline 4\nline 5\n", encoding="utf-8")
    assert worktree_has_changes(wt1)

    # Child 2 edits a different new file + bottom of base.txt concurrently.
    (wt2.worktree_path / "feature_b.py").write_text("VALUE = 2\n", encoding="utf-8")
    (wt2.worktree_path / "base.txt").write_text("line 1\nline 2\nline 3\nline 4\nLINE 5 EDITED\n", encoding="utf-8")

    # Main repo still has original contents while children run.
    assert not (repo / "feature_a.py").exists()
    assert not (repo / "feature_b.py").exists()

    res1 = merge_worktree(wt1, base_dir=base_dir)
    assert res1.clean is True
    assert set(res1.merged_files) == {"feature_a.py", "base.txt"}
    assert res1.created_files == ("feature_a.py",)
    assert res1.as_payload()["created_files"] == ["feature_a.py"]
    assert not wt1.worktree_path.exists()
    assert load_worktree_for_child(repo, "child-1", base_dir=base_dir) is None

    res2 = merge_worktree(wt2, base_dir=base_dir)
    assert res2.clean is True
    assert set(res2.merged_files) == {"feature_b.py", "base.txt"}
    assert res2.created_files == ("feature_b.py",)
    assert not wt2.worktree_path.exists()

    assert (repo / "feature_a.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (repo / "feature_b.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (repo / "base.txt").read_text(encoding="utf-8") == "LINE 1 EDITED\nline 2\nline 3\nline 4\nLINE 5 EDITED\n"


def test_merge_conflict_preserves_worktree_and_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_dir = tmp_path / "worktrees"

    wt = create_worktree(repo, worktree_id="wt-conflict", base_dir=base_dir)
    bind_worktree_child(wt, "child-c", base_dir=base_dir)

    # Conflicting line-2 change between main checkout and child worktree.
    (repo / "base.txt").write_text("line 1\nMAIN LINE 2\nline 3\nline 4\nline 5\n", encoding="utf-8")
    (wt.worktree_path / "base.txt").write_text("line 1\nCHILD LINE 2\nline 3\nline 4\nline 5\n", encoding="utf-8")

    res = merge_worktree(wt, base_dir=base_dir)
    assert res.clean is False
    assert res.created_files == ()
    assert "created_files" not in res.as_payload()
    assert "base.txt" in res.conflict_files
    assert wt.worktree_path.is_dir()

    preserved = load_worktree_for_child(repo, "child-c", base_dir=base_dir)
    assert preserved is not None
    assert preserved.merge_status == "conflict"

    # Explicit cleanup works when operator is ready.
    remove_worktree(preserved, base_dir=base_dir)
    assert not wt.worktree_path.exists()


def test_orphan_pruning_respects_live_owner_start_token_and_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_dir = tmp_path / "worktrees"

    wt_live = create_worktree(repo, worktree_id="live-wt", base_dir=base_dir)
    wt_dead = create_worktree(repo, worktree_id="dead-wt", base_dir=base_dir)
    wt_conflict = create_worktree(repo, worktree_id="conflict-wt", base_dir=base_dir)

    # Simulate dead owner (nonexistent PID) on wt_dead by editing metadata.
    dead_meta = base_dir / f".{wt_dead.worktree_id}.meta.json"
    dead_payload = wt_dead.as_payload()
    dead_payload["owner_pid"] = 999_999_991
    dead_meta.write_text(worktree_mod.json.dumps(dead_payload), encoding="utf-8")

    # Simulate dead-owner conflicted worktree: must NOT be reclaimed automatically.
    conflict_meta = base_dir / f".{wt_conflict.worktree_id}.meta.json"
    conflict_payload = wt_conflict.as_payload()
    conflict_payload["owner_pid"] = 999_999_992
    conflict_payload["merge_status"] = "conflict"
    conflict_meta.write_text(worktree_mod.json.dumps(conflict_payload), encoding="utf-8")

    pruned = prune_orphan_worktrees(repo, base_dir=base_dir)
    assert pruned == ("dead-wt",)
    assert wt_live.worktree_path.is_dir()
    assert not wt_dead.worktree_path.exists()
    assert wt_conflict.worktree_path.is_dir()

    # PID reuse guard: even if owner_pid is alive, mismatched start token counts as dead.
    monkeypatch.setattr(worktree_mod, "_process_start_token", lambda _pid: "new-boot-token")
    assert is_owner_alive(os.getpid(), "old-boot-token") is False
    assert is_owner_alive(os.getpid(), "new-boot-token") is True
    assert isinstance(WorktreeRecord.from_payload(wt_live.as_payload()), WorktreeRecord)


def test_subagents_fork_effects_clean_pruned_and_cancelled_pending_worktrees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from voidcode.plugins.subagents.lifecycle import inspect_subagents_fork_effects, settle_subagents_fork_effects
    from voidcode.sdk.plugin import ForkPrunedChildContext, SessionForkContext

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    repo = tmp_path / "repo"
    _init_repo(repo)

    wt_p_def = create_worktree(repo, worktree_id="def-pruned")
    wt_c_def = create_worktree(repo, worktree_id="def-cancelled")
    wt_k_def = create_worktree(repo, worktree_id="def-conflict")
    bind_worktree_child(wt_p_def, "child-pruned")
    bind_worktree_child(wt_c_def, "child-cancelled")
    bind_worktree_child(wt_k_def, "child-conflict")
    try:
        (repo / "base.txt").write_text("main edit\n", encoding="utf-8")
        (wt_k_def.worktree_path / "base.txt").write_text("child conflict edit\n", encoding="utf-8")
        res = merge_worktree(wt_k_def)
        assert res.clean is False

        ctx = SessionForkContext(
            source_session_id="parent-src",
            target_session_id="parent-dst",
            through_sequence=2,
            pruned_children={
                "child-pruned": ForkPrunedChildContext("child-pruned", "child-pruned"),
                "child-conflict": ForkPrunedChildContext("child-conflict", "child-conflict"),
            },
            cancelled_children=("child-cancelled",),
            workspace=repo,
        )
        inspected = inspect_subagents_fork_effects(ctx)
        assert [(e.session_id, e.effects) for e in inspected] == [("child-conflict", ("worktree_conflict_preserved",))]
        # Read-only inspect left pending worktrees intact on disk.
        assert load_worktree_for_child(repo, "child-pruned") is not None
        assert load_worktree_for_child(repo, "child-cancelled") is not None

        settled = settle_subagents_fork_effects(ctx)
        assert [(e.session_id, e.effects) for e in settled] == [("child-conflict", ("worktree_conflict_preserved",))]
        assert load_worktree_for_child(repo, "child-pruned") is None
        assert load_worktree_for_child(repo, "child-cancelled") is None
        assert load_worktree_for_child(repo, "child-conflict") is not None
    finally:
        for cid in ("child-pruned", "child-cancelled", "child-conflict"):
            wt = load_worktree_for_child(repo, cid)
            if wt is not None:
                remove_worktree(wt)
