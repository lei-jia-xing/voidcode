"""Read-only ``git://`` resource reader reusing the review plugin's Git safety guards."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from voidcode.capabilities.resource_pages import raise_if_cancelled, render_text_resource_page
from voidcode.sdk.resources import (
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
)

from .workspace_review import (
    GitStatusSnapshot,
    WorkspaceReviewService,
    _clean_ref,
    _in_scope,
    _is_secret_path,
    _run_git,
    _run_git_bytes,
    _tracked_pathspecs,
    git_status_snapshot,
)

_MAX_LOG_ENTRIES = 200
_MAX_BLOB_BYTES = 1024 * 1024


def _require_git_ready(workspace: Path) -> GitStatusSnapshot:
    git = git_status_snapshot(workspace)
    if git.state == "not_git_repo":
        raise FileNotFoundError("workspace is not a Git repository")
    if git.state != "git_ready" or git.root is None:
        raise OSError(git.error or "git repository is unavailable")
    return git


def _clean_repo_path(raw: str) -> str:
    if not raw or "\x00" in raw or raw.startswith("/"):
        raise ValueError(f"invalid repository path: {raw!r}")
    posix = PurePosixPath(raw)
    if any(part in {"", ".", ".."} for part in posix.parts):
        raise ValueError(f"invalid repository path: {raw!r}")
    normalized = posix.as_posix()
    if _is_secret_path(normalized):
        raise PermissionError(f"git:// refuses to read secret file path: {normalized}")
    return normalized


def _status_text(root: Path, scope: tuple[str, ...]) -> str:
    result = _run_git(root, "status", "--short", "--branch", "--porcelain=v1", "--", *scope)
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "git status failed")
    lines: list[str] = []
    omitted_secrets = 0
    for line in result.stdout.splitlines():
        if line.startswith("?? "):
            path = line[3:].strip()
            if _is_secret_path(path):
                omitted_secrets += 1
                continue
        elif line and not line.startswith("## "):
            path = line[3:].strip().split(" -> ")[-1]
            if _is_secret_path(path):
                omitted_secrets += 1
                continue
        lines.append(line)
    if omitted_secrets:
        lines.append(f"# Omitted {omitted_secrets} likely secret path(s)")
    return "\n".join(lines) + ("\n" if lines else "")


def read_git_resource(
    request: ResourceReadRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourcePage | None:
    raise_if_cancelled(caller)
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ValueError("git:// does not support byte_offset or byte_limit")

    target = request.uri[len("git://") :].strip("/")
    if not target:
        raise ValueError("git:// URI requires a resource path: status, diff, log, show/<rev>, or blob/<rev>/<path>")

    git = _require_git_ready(caller.workspace)
    assert git.root is not None
    root = Path(git.root).resolve()
    service = WorkspaceReviewService(workspace=caller.workspace)
    scope = service._scope_pathspec(root)

    if target == "status":
        text = _status_text(root, scope)
        return render_text_resource_page(
            uri=request.uri,
            text=text,
            resource_type="git_status",
            offset=request.offset,
            limit=request.limit,
        )

    if target == "diff":
        diff = service.diff_all(git=git)
        text = diff.diff or ""
        if diff.skipped_untracked:
            text += f"\n# Omitted {len(diff.skipped_untracked)} likely secret untracked path(s)\n"
        return render_text_resource_page(
            uri=request.uri,
            text=text,
            resource_type="git_diff",
            offset=request.offset,
            limit=request.limit,
        )

    if target.startswith("diff/"):
        branch = _clean_ref(target[len("diff/") :], where="diff target")
        diff = service.diff_base_branch(branch, git=git)
        text = diff.diff or ""
        if diff.skipped_untracked:
            text += f"\n# Omitted {len(diff.skipped_untracked)} likely secret untracked path(s)\n"
        return render_text_resource_page(
            uri=request.uri,
            text=text,
            resource_type="git_diff",
            offset=request.offset,
            limit=request.limit,
            extra_body={"merge_base": diff.merge_base},
        )

    if target == "log":
        res = _run_git(root, "log", "--oneline", "--decorate", f"-n{_MAX_LOG_ENTRIES}", "--", *_tracked_pathspecs(scope))
        if res.returncode != 0:
            raise OSError(res.stderr.strip() or "git log failed")
        return render_text_resource_page(
            uri=request.uri,
            text=res.stdout,
            resource_type="git_log",
            offset=request.offset,
            limit=request.limit,
        )

    if target.startswith("show/"):
        rev = _clean_ref(target[len("show/") :], where="commit")
        sha = service._resolve_commit(root, rev, where="commit")
        header = _run_git(root, "show", "--no-patch", "--format=medium", sha)
        if header.returncode != 0:
            raise OSError(header.stderr.strip() or f"git show failed for {rev}")
        diff = service.diff_commit(sha, git=git)
        combined = header.stdout.rstrip("\n") + "\n\n" + (diff.diff or "(no non-secret file diff in workspace scope)\n")
        return render_text_resource_page(
            uri=request.uri,
            text=combined,
            resource_type="git_show",
            offset=request.offset,
            limit=request.limit,
            extra_body={"commit": sha},
        )

    if target.startswith("blob/"):
        rest = target[len("blob/") :]
        rev_part, sep, path_part = rest.partition("/")
        if not sep or not rev_part or not path_part:
            raise ValueError("git://blob URI must match git://blob/<rev>/<path>")
        rev = _clean_ref(rev_part, where="revision")
        repo_path = _clean_repo_path(path_part)
        if not _in_scope(repo_path, scope):
            raise PermissionError(f"git://blob path is outside workspace scope: {repo_path}")
        raw = _run_git_bytes(root, "cat-file", "blob", f"{rev}:{repo_path}")
        if raw.returncode != 0:
            detail = raw.stderr.decode("utf-8", errors="replace").strip()
            if "not found" in detail.lower() or "does not exist" in detail.lower() or "invalid object" in detail.lower():
                return None
            raise FileNotFoundError(detail or f"git object {rev}:{repo_path} not found")
        if len(raw.stdout) > _MAX_BLOB_BYTES:
            raise ValueError(f"git://blob exceeds {_MAX_BLOB_BYTES}-byte safety limit")
        if b"\x00" in raw.stdout[:4096]:
            raise ValueError("git://blob only supports UTF-8 text files")
        try:
            text = raw.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("git://blob only supports UTF-8 text files") from exc
        return render_text_resource_page(
            uri=request.uri,
            text=text,
            resource_type="git_blob",
            offset=request.offset,
            limit=request.limit,
            extra_body={"rev": rev, "repo_path": repo_path},
        )

    return None


def enumerate_git_resources(
    request: ResourceEnumRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourceEnumPage | None:
    raise_if_cancelled(caller)
    _require_git_ready(caller.workspace)
    all_entries = (
        ResourceEnumEntry("git://status", "Working tree & branch status"),
        ResourceEnumEntry("git://diff", "Uncommitted & untracked changes diff"),
        ResourceEnumEntry("git://log", "Recent commits on current history"),
    )
    start = request.offset - 1
    if start >= len(all_entries):
        return ResourceEnumPage(entries=(), next_offset=None, total_count=len(all_entries))
    end = len(all_entries) if request.limit is None else min(len(all_entries), start + request.limit)
    next_offset = end + 1 if end < len(all_entries) else None
    return ResourceEnumPage(entries=all_entries[start:end], next_offset=next_offset, total_count=len(all_entries))


GIT_READER = ResourceReader(
    scheme="git",
    handler=read_git_resource,
    capabilities=ResourceSchemeCaps(
        scheme="git",
        enumerable=True,
        searchable=False,
        line_paging=True,
        byte_paging=False,
        inventory_uri="git://status",
        detail="Read-only Git repository inspection (status, diff, log, show, blob).",
    ),
    enumerate=enumerate_git_resources,
)
