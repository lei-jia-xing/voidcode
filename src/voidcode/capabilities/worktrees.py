"""Git worktree isolation, PID/start-time orphan recovery, and parent-side merge."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

import psutil

_MAX_CONFLICT_FILE_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class WorktreeRecord:
    """Durable metadata for one isolated subagent git worktree checkout."""

    worktree_id: str
    repo_root: Path
    worktree_path: Path
    branch: str
    base_commit: str
    owner_pid: int
    owner_started_at: str | None
    created_at_ms: int
    child_session_id: str | None = None
    merge_status: str = "pending"
    conflict_files: tuple[str, ...] = ()
    conflict_error: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "worktree_id": self.worktree_id,
            "repo_root": str(self.repo_root),
            "worktree_path": str(self.worktree_path),
            "branch": self.branch,
            "base_commit": self.base_commit,
            "owner_pid": self.owner_pid,
            "owner_started_at": self.owner_started_at,
            "created_at_ms": self.created_at_ms,
            "child_session_id": self.child_session_id,
            "merge_status": self.merge_status,
        }
        if self.conflict_files:
            payload["conflict_files"] = list(self.conflict_files)
        if self.conflict_error is not None:
            payload["conflict_error"] = self.conflict_error
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> WorktreeRecord:
        wt_id = str(payload["worktree_id"])
        repo_root = Path(str(payload["repo_root"]))
        wt_path = Path(str(payload["worktree_path"]))
        branch = str(payload["branch"])
        base_commit = str(payload["base_commit"])
        raw_pid = payload["owner_pid"]
        if type(raw_pid) is not int:
            raise ValueError("worktree owner_pid must be an integer")
        raw_start = payload.get("owner_started_at")
        started_at = raw_start if isinstance(raw_start, str) and raw_start else None
        raw_created = payload["created_at_ms"]
        if type(raw_created) is not int:
            raise ValueError("worktree created_at_ms must be an integer")
        raw_child = payload.get("child_session_id")
        child_id = raw_child if isinstance(raw_child, str) and raw_child else None
        raw_status = payload.get("merge_status", "pending")
        merge_status = raw_status if isinstance(raw_status, str) and raw_status else "pending"
        raw_conflicts = payload.get("conflict_files")
        conflict_files = tuple(item for item in raw_conflicts if isinstance(item, str) and item) if isinstance(raw_conflicts, list) else ()
        raw_error = payload.get("conflict_error")
        conflict_error = raw_error if isinstance(raw_error, str) and raw_error else None
        return cls(
            worktree_id=wt_id,
            repo_root=repo_root,
            worktree_path=wt_path,
            branch=branch,
            base_commit=base_commit,
            owner_pid=raw_pid,
            owner_started_at=started_at,
            created_at_ms=raw_created,
            child_session_id=child_id,
            merge_status=merge_status,
            conflict_files=conflict_files,
            conflict_error=conflict_error,
        )


@dataclass(frozen=True, slots=True)
class WorktreeMergeResult:
    """Outcome of merging one isolated child worktree back into its parent checkout."""

    worktree_id: str
    worktree_path: Path
    branch: str
    merged_files: tuple[str, ...]
    clean: bool
    created_files: tuple[str, ...] = ()
    conflict_files: tuple[str, ...] = ()
    error: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "worktree_id": self.worktree_id,
            "worktree_path": str(self.worktree_path),
            "branch": self.branch,
            "merged_files": list(self.merged_files),
            "clean": self.clean,
        }
        if self.created_files:
            payload["created_files"] = list(self.created_files)
        if self.conflict_files:
            payload["conflict_files"] = list(self.conflict_files)
        if self.error is not None:
            payload["error"] = self.error
        return payload


def _process_start_token(pid: int) -> str | None:
    """Return cross-platform process start-time token to prevent PID reuse spoofing."""
    if pid <= 0:
        return None
    try:
        return f"{psutil.Process(pid).create_time():.6f}"
    except psutil.Error, OSError:
        return None


def is_owner_alive(owner_pid: int, owner_started_at: str | None) -> bool:
    """Whether ``owner_pid`` is still the exact live process that created this worktree."""
    if owner_pid <= 0:
        return False
    try:
        proc = psutil.Process(owner_pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.Error, OSError:
        return False
    if owner_started_at is not None:
        current_token = _process_start_token(owner_pid)
        if current_token is not None and current_token != owner_started_at:
            return False
    return True


def default_worktree_base(repo_root: Path) -> Path:
    """Return the host state path outside ``repo_root`` where worktree checkouts live."""
    xdg_state = (os.environ.get("XDG_STATE_HOME") or (os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None) or "").strip()
    state_root = Path(xdg_state) if xdg_state else Path.home() / ".local" / "state"
    digest = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:16]
    return state_root / "voidcode" / "worktrees" / digest


def _run_git(
    cwd: Path,
    *args: str,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or proc.stdout.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {detail or f'exit {proc.returncode}'}")
    return proc


def git_repo_root(workspace: Path) -> Path:
    """Resolve the enclosing git repository root, failing visibly outside git repos."""
    resolved = workspace.resolve()
    proc = _run_git(resolved, "rev-parse", "--show-toplevel")
    root_text = proc.stdout.decode("utf-8", errors="replace").strip()
    if not root_text:
        raise ValueError(f"workspace is not a git repository: {resolved}")
    return Path(root_text).resolve()


def _meta_path(base: Path, worktree_id: str) -> Path:
    return base / f".{worktree_id}.meta.json"


def _child_ref_path(base: Path, child_session_id: str) -> Path:
    return base / f".child-{child_session_id}.ref.json"


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def create_worktree(
    workspace: Path,
    *,
    worktree_id: str | None = None,
    base_dir: Path | None = None,
    base_ref: str = "HEAD",
) -> WorktreeRecord:
    """Create a fresh branch + isolated ``git worktree`` outside the workspace."""
    repo_root = git_repo_root(workspace)
    head_proc = _run_git(repo_root, "rev-parse", "--verify", base_ref, check=False)
    if head_proc.returncode != 0:
        raise ValueError(f"git repository at {repo_root} has no valid {base_ref}; commit once before isolating worktrees")
    base_commit = head_proc.stdout.decode("utf-8", errors="replace").strip()
    wt_id = worktree_id or uuid4().hex[:12]
    base = (base_dir or default_worktree_base(repo_root)).resolve()
    prune_orphan_worktrees(repo_root, base_dir=base)
    wt_path = (base / wt_id).resolve()
    if wt_path.exists():
        raise ValueError(f"worktree path already exists: {wt_path}")
    branch = f"voidcode/wt/{wt_id}"
    base.mkdir(parents=True, exist_ok=True)
    _run_git(repo_root, "branch", branch, base_commit)
    try:
        _run_git(repo_root, "worktree", "add", str(wt_path), branch)
    except Exception:
        _run_git(repo_root, "branch", "-D", branch, check=False)
        raise
    resolved_wt = wt_path.resolve(strict=True)
    record = WorktreeRecord(
        worktree_id=wt_id,
        repo_root=repo_root,
        worktree_path=resolved_wt,
        branch=branch,
        base_commit=base_commit,
        owner_pid=os.getpid(),
        owner_started_at=_process_start_token(os.getpid()),
        created_at_ms=int(time.time() * 1000),
    )
    _write_json_atomic(_meta_path(base, wt_id), record.as_payload())
    return record


def bind_worktree_child(
    record: WorktreeRecord,
    child_session_id: str,
    *,
    base_dir: Path | None = None,
) -> WorktreeRecord:
    """Associate a spawned ``child_session_id`` with an already-created worktree."""
    base = (base_dir or record.worktree_path.parent).resolve()
    updated = WorktreeRecord(
        worktree_id=record.worktree_id,
        repo_root=record.repo_root,
        worktree_path=record.worktree_path,
        branch=record.branch,
        base_commit=record.base_commit,
        owner_pid=record.owner_pid,
        owner_started_at=record.owner_started_at,
        created_at_ms=record.created_at_ms,
        child_session_id=child_session_id,
        merge_status=record.merge_status,
    )
    _write_json_atomic(_meta_path(base, record.worktree_id), updated.as_payload())
    _write_json_atomic(_child_ref_path(base, child_session_id), {"worktree_id": record.worktree_id})
    return updated


def load_worktree_for_child(
    workspace: Path,
    child_session_id: str,
    *,
    base_dir: Path | None = None,
) -> WorktreeRecord | None:
    """Load persisted worktree metadata for ``child_session_id``, if any."""
    try:
        repo_root = git_repo_root(workspace)
    except ValueError:
        return None
    base = (base_dir or default_worktree_base(repo_root)).resolve()
    ref_file = _child_ref_path(base, child_session_id)
    if not ref_file.is_file():
        return None
    try:
        ref_data = json.loads(ref_file.read_text(encoding="utf-8"))
        wt_id = str(ref_data["worktree_id"])
        meta_file = _meta_path(base, wt_id)
        if not meta_file.is_file():
            return None
        payload = json.loads(meta_file.read_text(encoding="utf-8"))
        return WorktreeRecord.from_payload(payload)
    except OSError, ValueError, KeyError, TypeError:
        return None


def _snapshot_worktree_commit(record: WorktreeRecord) -> None:
    """Commit any uncommitted child edits onto its temporary worktree branch."""
    if not record.worktree_path.is_dir():
        return
    status = _run_git(record.worktree_path, "status", "--porcelain")
    if not status.stdout.strip():
        return
    _run_git(record.worktree_path, "add", "-A")
    _run_git(
        record.worktree_path,
        "-c",
        "user.name=VoidCode",
        "-c",
        "user.email=voidcode@local",
        "commit",
        "--quiet",
        "--no-gpg-sign",
        "-m",
        f"voidcode isolated task {record.worktree_id}",
    )


def merge_worktree(
    record: WorktreeRecord,
    *,
    remove_on_clean: bool = True,
    base_dir: Path | None = None,
) -> WorktreeMergeResult:
    """Merge changes made inside ``record.worktree_path`` back into ``record.repo_root``."""
    base = (base_dir or record.worktree_path.parent).resolve()
    if record.worktree_path.is_dir():
        _snapshot_worktree_commit(record)

    changed_proc = _run_git(record.repo_root, "diff", "--name-only", record.base_commit, record.branch)
    changed_files = tuple(line for line in changed_proc.stdout.decode("utf-8", errors="replace").splitlines() if line)
    if not changed_files:
        if remove_on_clean:
            remove_worktree(record, base_dir=base)
        return WorktreeMergeResult(
            worktree_id=record.worktree_id,
            worktree_path=record.worktree_path,
            branch=record.branch,
            merged_files=(),
            clean=True,
        )

    created_files = tuple(rel for rel in changed_files if not (record.repo_root / rel).exists() and not (record.repo_root / rel).is_symlink())
    patch_proc = _run_git(record.repo_root, "diff", "--binary", record.base_commit, record.branch)
    patch_bytes = patch_proc.stdout

    # Try clean working-tree patch first so index staging is untouched when disjoint.
    direct_check = _run_git(record.repo_root, "apply", "--check", input_bytes=patch_bytes, check=False)
    if direct_check.returncode == 0:
        _run_git(record.repo_root, "apply", input_bytes=patch_bytes)
        if remove_on_clean:
            remove_worktree(record, base_dir=base)
        return WorktreeMergeResult(
            worktree_id=record.worktree_id,
            worktree_path=record.worktree_path,
            branch=record.branch,
            merged_files=changed_files,
            clean=True,
            created_files=created_files,
        )

    three_way = _run_git(record.repo_root, "apply", "--3way", input_bytes=patch_bytes, check=False)
    if three_way.returncode == 0:
        if remove_on_clean:
            remove_worktree(record, base_dir=base)
        return WorktreeMergeResult(
            worktree_id=record.worktree_id,
            worktree_path=record.worktree_path,
            branch=record.branch,
            merged_files=changed_files,
            clean=True,
            created_files=created_files,
        )

    unmerged_proc = _run_git(record.repo_root, "diff", "--name-only", "--diff-filter=U", check=False)
    conflict_files = tuple(line for line in unmerged_proc.stdout.decode("utf-8", errors="replace").splitlines() if line)
    detail = three_way.stderr.decode("utf-8", errors="replace").strip() or "git apply --3way reported conflicts"
    recorded_conflicts = conflict_files or changed_files
    preserved = WorktreeRecord(
        worktree_id=record.worktree_id,
        repo_root=record.repo_root,
        worktree_path=record.worktree_path,
        branch=record.branch,
        base_commit=record.base_commit,
        owner_pid=record.owner_pid,
        owner_started_at=record.owner_started_at,
        created_at_ms=record.created_at_ms,
        child_session_id=record.child_session_id,
        merge_status="conflict",
        conflict_files=recorded_conflicts,
        conflict_error=detail,
    )
    _write_json_atomic(_meta_path(base, record.worktree_id), preserved.as_payload())
    return WorktreeMergeResult(
        worktree_id=record.worktree_id,
        worktree_path=record.worktree_path,
        branch=record.branch,
        merged_files=(),
        clean=False,
        conflict_files=recorded_conflicts,
        error=detail,
    )


def worktree_has_changes(record: WorktreeRecord) -> bool:
    """Whether ``record`` has committed or uncommitted changes relative to ``base_commit``."""
    if record.worktree_path.is_dir():
        status = _run_git(record.worktree_path, "status", "--porcelain", check=False)
        if status.returncode == 0 and status.stdout.strip():
            return True
    diff = _run_git(record.repo_root, "diff", "--name-only", record.base_commit, record.branch, check=False)
    return diff.returncode == 0 and bool(diff.stdout.strip())


def remove_worktree(record: WorktreeRecord, *, base_dir: Path | None = None, force: bool = True) -> None:
    """Remove a child worktree checkout, temporary branch, and metadata files."""
    base = (base_dir or record.worktree_path.parent).resolve()
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(record.worktree_path))
    removed = _run_git(record.repo_root, *args, check=False)
    if removed.returncode != 0 and record.worktree_path.exists():
        shutil.rmtree(record.worktree_path, ignore_errors=True)
    _run_git(record.repo_root, "worktree", "prune", check=False)
    _run_git(record.repo_root, "branch", "-D", record.branch, check=False)
    _meta_path(base, record.worktree_id).unlink(missing_ok=True)
    if record.child_session_id is not None:
        _child_ref_path(base, record.child_session_id).unlink(missing_ok=True)


def prune_orphan_worktrees(workspace: Path, *, base_dir: Path | None = None) -> tuple[str, ...]:
    """Reclaim orphan worktrees left behind by crashed owner processes."""
    repo_root = git_repo_root(workspace)
    base = (base_dir or default_worktree_base(repo_root)).resolve()
    if not base.is_dir():
        return ()
    reclaimed: list[str] = []
    for meta in sorted(base.glob(".*.meta.json")):
        try:
            payload = json.loads(meta.read_text(encoding="utf-8"))
            record = WorktreeRecord.from_payload(payload)
        except OSError, ValueError, KeyError, TypeError:
            continue
        if is_owner_alive(record.owner_pid, record.owner_started_at):
            continue
        # Only reclaim orphans with no unresolved conflict or missing owner process.
        if record.merge_status == "conflict":
            continue
        remove_worktree(record, base_dir=base, force=True)
        reclaimed.append(record.worktree_id)
    return tuple(reclaimed)


def _valid_worktree_id(worktree_id: str) -> str:
    if not worktree_id or worktree_id.strip() != worktree_id or any(ch in worktree_id for ch in ("/", "\\", "\x00")) or worktree_id.startswith("."):
        raise ValueError(f"invalid worktree id: {worktree_id!r}")
    return worktree_id


def _clean_conflict_rel_path(raw: str) -> str:
    if not raw or "\x00" in raw or raw.startswith("/"):
        raise ValueError(f"invalid conflict file path: {raw!r}")
    posix = PurePosixPath(raw)
    if any(part in {"", ".", ".."} for part in posix.parts):
        raise ValueError(f"invalid conflict file path: {raw!r}")
    return posix.as_posix()


def list_conflict_worktrees(workspace: Path, *, base_dir: Path | None = None) -> tuple[WorktreeRecord, ...]:
    """Return preserved worktrees whose merge stopped with conflicts, ordered newest-first."""
    try:
        repo_root = git_repo_root(workspace)
    except ValueError:
        return ()
    base = (base_dir or default_worktree_base(repo_root)).resolve()
    if not base.is_dir():
        return ()
    records: list[WorktreeRecord] = []
    for meta in sorted(base.glob(".*.meta.json")):
        try:
            payload = json.loads(meta.read_text(encoding="utf-8"))
            record = WorktreeRecord.from_payload(payload)
        except OSError, ValueError, KeyError, TypeError:
            continue
        if record.merge_status == "conflict":
            records.append(record)
    records.sort(key=lambda item: (-item.created_at_ms, item.worktree_id))
    return tuple(records)


def load_conflict_worktree(workspace: Path, worktree_id: str, *, base_dir: Path | None = None) -> WorktreeRecord | None:
    """Load one preserved conflicted worktree by id, returning ``None`` when absent or clean."""
    clean_id = _valid_worktree_id(worktree_id)
    try:
        repo_root = git_repo_root(workspace)
    except ValueError:
        return None
    base = (base_dir or default_worktree_base(repo_root)).resolve()
    meta = _meta_path(base, clean_id)
    if not meta.is_file():
        return None
    try:
        payload = json.loads(meta.read_text(encoding="utf-8"))
        record = WorktreeRecord.from_payload(payload)
    except OSError, ValueError, KeyError, TypeError:
        return None
    return record if record.merge_status == "conflict" else None


def conflict_file_paths(record: WorktreeRecord) -> tuple[str, ...]:
    """Return conflicted/changed repo-relative paths for ``record``."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(path: str) -> None:
        cleaned = path.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    for path in record.conflict_files:
        _add(path)
    unmerged = _run_git(record.repo_root, "diff", "--name-only", "--diff-filter=U", check=False)
    if unmerged.returncode == 0:
        for line in unmerged.stdout.decode("utf-8", errors="replace").splitlines():
            _add(line)
    branch_changed = _run_git(record.repo_root, "diff", "--name-only", record.base_commit, record.branch, check=False)
    if branch_changed.returncode == 0:
        for line in branch_changed.stdout.decode("utf-8", errors="replace").splitlines():
            _add(line)

    return tuple(candidates)


def render_conflict_summary(record: WorktreeRecord) -> str:
    """Render a read-only summary for one preserved conflicted worktree."""
    files = conflict_file_paths(record)
    lines = [
        f"Worktree conflict: {record.worktree_id}",
        f"branch: {record.branch}",
        f"base_commit: {record.base_commit}",
        f"worktree_path: {record.worktree_path}",
    ]
    if record.child_session_id:
        lines.append(f"child_session_id: {record.child_session_id}")
    if record.conflict_error:
        lines.append(f"error: {record.conflict_error}")
    if files:
        lines.append("")
        lines.append("Conflicted / changed files:")
        for rel_path in files:
            lines.append(f"- conflict://{record.worktree_id}/{rel_path}")
    stat = _run_git(record.repo_root, "diff", "--stat", record.base_commit, record.branch, check=False)
    stat_text = stat.stdout.decode("utf-8", errors="replace").strip()
    if stat_text:
        lines.extend(("", "Branch diff stat:", stat_text))
    return "\n".join(lines) + "\n"


def _read_workspace_conflict_excerpt(repo_root: Path, rel_path: str) -> str:
    target = (repo_root / rel_path).resolve()
    resolved_root = repo_root.resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise PermissionError(f"conflict file resolves outside repository root: {rel_path}") from exc
    if not target.exists():
        return "(file not present in workspace)"
    if not target.is_file():
        return "(non-regular file in workspace)"
    raw = target.read_bytes()
    if len(raw) > _MAX_CONFLICT_FILE_BYTES:
        return f"(workspace file exceeds {_MAX_CONFLICT_FILE_BYTES}-byte preview limit; inspect directly with read)"
    if b"\x00" in raw[:4096]:
        return "(binary file in workspace)"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "(non-UTF-8 file in workspace)"
    lines = text.splitlines()
    markers = [idx for idx, line in enumerate(lines, 1) if line.startswith(("<<<<<<<", "=======", ">>>>>>>"))]
    numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, 1))
    if not markers:
        return f"(no active conflict markers in workspace; {len(lines)} line(s))\n{numbered}" if numbered else "(empty workspace file)"
    return numbered


def render_conflict_file(record: WorktreeRecord, rel_path: str) -> str | None:
    """Render workspace conflict markers and branch patch for one file in ``record``."""
    clean_path = _clean_conflict_rel_path(rel_path)
    files = conflict_file_paths(record)
    if clean_path not in files:
        return None
    workspace_section = _read_workspace_conflict_excerpt(record.repo_root, clean_path)
    patch = _run_git(record.repo_root, "diff", record.base_commit, record.branch, "--", clean_path, check=False)
    patch_text = patch.stdout.decode("utf-8", errors="replace").strip()
    if len(patch_text.encode("utf-8")) > _MAX_CONFLICT_FILE_BYTES:
        patch_text = "(branch diff exceeds preview limit)"
    lines = [
        f"Conflict file: {clean_path} (worktree {record.worktree_id}, branch {record.branch})",
        "",
        "## Workspace state",
        workspace_section,
        "",
        "## Isolated branch diff",
        patch_text or "(no diff against base commit)",
    ]
    return "\n".join(lines) + "\n"
