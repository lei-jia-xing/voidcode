"""Worktree isolation and parent-side merge helpers for subagents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from voidcode.capabilities.agent_queries import AgentDefinition
from voidcode.capabilities.worktrees import (
    WorktreeRecord,
    bind_worktree_child,
    create_worktree,
    load_worktree_for_child,
    merge_worktree,
    remove_worktree,
    worktree_has_changes,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import Change


def _create_isolated_worktree(
    context: ToolContext,
    services: PluginServices,
    *,
    profile: AgentDefinition | None,
    where: str,
) -> WorktreeRecord:
    """Provision an isolated git worktree when caller and profile are writable."""
    if context.origin_readonly is True or services.session_read_only() or (profile is not None and profile.readonly):
        raise PermissionError(f"{where} isolate=true requires a writable session and profile")
    return create_worktree(context.workspace)


def _bind_or_cleanup(worktree: WorktreeRecord, child_id: str) -> None:
    bind_worktree_child(worktree, child_id)


def _cleanup_failed_worktree(worktree: WorktreeRecord) -> None:
    remove_worktree(worktree)


def _settle_child_worktree(
    context: ToolContext,
    services: PluginServices,
    *,
    task_id: str,
    status: str,
) -> dict[str, object] | None:
    """Merge a completed isolated child worktree back, or report preserved state."""
    wt = load_worktree_for_child(context.workspace, task_id)
    if wt is None:
        return None
    if status in ("running", "waiting"):
        return {
            "worktree_id": wt.worktree_id,
            "worktree_path": str(wt.worktree_path),
            "branch": wt.branch,
            "status": "active",
        }
    if wt.merge_status == "conflict":
        return {
            "worktree_id": wt.worktree_id,
            "worktree_path": str(wt.worktree_path),
            "branch": wt.branch,
            "status": "conflict",
            "conflict_uri": f"conflict://{wt.worktree_id}",
            **({"conflict_files": list(wt.conflict_files)} if wt.conflict_files else {}),
            **({"error": wt.conflict_error} if wt.conflict_error else {}),
        }
    if status == "completed" and not services.session_read_only() and context.origin_readonly is not True:
        merged = merge_worktree(wt, remove_on_clean=True)
        payload: dict[str, object] = {
            **merged.as_payload(),
            "status": "merged" if merged.clean else "conflict",
        }
        if not merged.clean:
            payload["conflict_uri"] = f"conflict://{wt.worktree_id}"
        return payload
    if not worktree_has_changes(wt) and context.origin_readonly is not True and not services.session_read_only():
        remove_worktree(wt)
        return {
            "worktree_id": wt.worktree_id,
            "branch": wt.branch,
            "status": "discarded_empty",
        }
    return {
        "worktree_id": wt.worktree_id,
        "worktree_path": str(wt.worktree_path),
        "branch": wt.branch,
        "status": "preserved",
    }


def _cleanup_cancelled_worktree(context: ToolContext, *, task_id: str) -> bool:
    wt = load_worktree_for_child(context.workspace, task_id)
    if wt is None or wt.merge_status == "conflict":
        return False
    remove_worktree(wt)
    return True


def _worktree_lines(wt: Mapping[str, object] | None) -> tuple[str, ...]:
    if not wt:
        return ()
    status = str(wt.get("status", ""))
    branch = str(wt.get("branch", ""))
    wt_path = str(wt.get("worktree_path", ""))
    if status == "merged":
        raw_files = wt.get("merged_files")
        files = [str(item) for item in raw_files] if isinstance(raw_files, (list, tuple)) else []
        detail = f"{len(files)} file(s): {', '.join(files)}" if files else "no file changes"
        return (f"worktree: merged cleanly from {branch} ({detail})",)
    if status == "conflict":
        raw_conflicts = wt.get("conflict_files")
        conflicts = [str(item) for item in raw_conflicts] if isinstance(raw_conflicts, (list, tuple)) else []
        file_note = f" (files: {', '.join(conflicts)})" if conflicts else ""
        error = wt.get("error")
        err_note = f": {error}" if isinstance(error, str) and error else ""
        wt_id = str(wt.get("worktree_id", ""))
        conflict_uri = str(wt.get("conflict_uri") or (f"conflict://{wt_id}" if wt_id else ""))
        uri_note = f"; inspect via {conflict_uri}" if conflict_uri else ""
        return (f"worktree: merge CONFLICT from {branch}{file_note}{err_note}; preserved at {wt_path}{uri_note}",)
    if status == "preserved":
        return (f"worktree: unmerged changes preserved at {wt_path} (branch {branch})",)
    if status == "discarded_empty":
        return (f"worktree: cleaned up {branch} (no file changes)",)
    if status == "active":
        return (f"worktree: active at {wt_path} (branch {branch})",)
    return ()


def _worktree_changes(summaries: Sequence[Mapping[str, object] | None]) -> tuple[Change, ...]:
    """Convert cleanly merged isolated worktree summaries into SDK ``Change`` entries."""
    by_path: dict[str, Change] = {}
    for summary in summaries:
        if not isinstance(summary, Mapping) or summary.get("status") != "merged":
            continue
        raw_merged = summary.get("merged_files")
        if not isinstance(raw_merged, (list, tuple)):
            continue
        raw_created = summary.get("created_files")
        created = {str(item) for item in raw_created} if isinstance(raw_created, (list, tuple)) else set()
        for raw_path in raw_merged:
            rel_path = str(raw_path)
            if not rel_path:
                continue
            op = "create" if rel_path in created else "update"
            existing = by_path.get(rel_path)
            if existing is None or existing.operation != "create":
                by_path[rel_path] = Change(path=rel_path, operation=op)
    return tuple(by_path.values())
