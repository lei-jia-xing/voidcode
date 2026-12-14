"""Read-only ``conflict://`` resource reader for preserved subagent worktree merge conflicts."""

from __future__ import annotations

import re
from collections.abc import Iterator

from voidcode.capabilities.worktrees import (
    WorktreeRecord,
    conflict_file_paths,
    list_conflict_worktrees,
    load_conflict_worktree,
    render_conflict_file,
    render_conflict_summary,
)
from voidcode.sdk.resources import (
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
    enumeration_page,
    raise_if_cancelled,
    render_text_resource_page,
    search_page,
)


def _parse_conflict_uri(uri: str) -> tuple[str | None, str | None]:
    rest = uri.partition("://")[2]
    if "?" in rest or "#" in rest:
        raise ValueError("conflict:// does not accept URI queries or fragments")
    if not rest:
        return None, None
    worktree_id, sep, rel_path = rest.partition("/")
    if not worktree_id or worktree_id.strip() != worktree_id:
        raise ValueError("conflict://<worktree_id>[/<path>] requires a non-empty worktree id")
    if not sep:
        return worktree_id, None
    if not rel_path:
        return worktree_id, None
    return worktree_id, rel_path


def _conflict_index_text(records: tuple[WorktreeRecord, ...]) -> str:
    if not records:
        return "No preserved worktree merge conflicts.\n"
    lines = ["# Preserved worktree merge conflicts", ""]
    for record in records:
        files = conflict_file_paths(record)
        detail = ", ".join(files) if files else "see summary"
        lines.append(f"- conflict://{record.worktree_id} (branch {record.branch}; {detail})")
    return "\n".join(lines) + "\n"


def read_conflict_resource(
    request: ResourceReadRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourcePage | None:
    """Read conflict index, one worktree conflict summary, or one conflicted file view."""
    raise_if_cancelled(caller)
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ValueError("conflict:// does not support byte_offset or byte_limit")

    worktree_id, rel_path = _parse_conflict_uri(request.uri)
    if worktree_id is None:
        records = list_conflict_worktrees(caller.workspace)
        return render_text_resource_page(
            uri=request.uri,
            text=_conflict_index_text(records),
            resource_type="worktree_conflict_index",
            offset=request.offset,
            limit=request.limit,
            extra_body={"conflict_count": len(records)},
        )

    record = load_conflict_worktree(caller.workspace, worktree_id)
    if record is None:
        return None

    if rel_path is None:
        summary = render_conflict_summary(record)
        files = conflict_file_paths(record)
        return render_text_resource_page(
            uri=request.uri,
            text=summary,
            resource_type="worktree_conflict",
            offset=request.offset,
            limit=request.limit,
            extra_body={
                "worktree_id": record.worktree_id,
                "branch": record.branch,
                "conflict_files": list(files),
            },
        )

    content = render_conflict_file(record, rel_path)
    if content is None:
        return None
    return render_text_resource_page(
        uri=request.uri,
        text=content,
        resource_type="worktree_conflict_file",
        offset=request.offset,
        limit=request.limit,
        extra_body={
            "worktree_id": record.worktree_id,
            "branch": record.branch,
            "file": rel_path,
        },
    )


def _entries_for_record(record: WorktreeRecord, caller: ResourceReadCaller) -> tuple[ResourceEnumEntry, ...]:
    raise_if_cancelled(caller)
    files = conflict_file_paths(record)
    label = f"branch {record.branch} ({len(files)} file(s))"
    entries = [ResourceEnumEntry(f"conflict://{record.worktree_id}", label)]
    for rel_path in files:
        entries.append(ResourceEnumEntry(f"conflict://{record.worktree_id}/{rel_path}", f"conflict file in {record.branch}"))
    return tuple(entries)


def enumerate_conflict_resources(
    request: ResourceEnumRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourceEnumPage | None:
    """Enumerate preserved worktree conflicts and their conflicted file URIs."""
    raise_if_cancelled(caller)
    worktree_id, rel_path = _parse_conflict_uri(request.uri)
    if rel_path is not None:
        raise ValueError("conflict:// enumeration targets conflict:// or conflict://<worktree_id>")
    if worktree_id is not None:
        record = load_conflict_worktree(caller.workspace, worktree_id)
        if record is None:
            return None
        return enumeration_page(request, _entries_for_record(record, caller), apply_pattern=True)

    records = list_conflict_worktrees(caller.workspace)
    entries: list[ResourceEnumEntry] = []
    for record in records:
        entries.extend(_entries_for_record(record, caller))
    return enumeration_page(request, tuple(entries), apply_pattern=True)


def search_conflict_resources(
    request: ResourceSearchRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourceSearchPage | None:
    """Search preserved worktree conflict summaries and file diffs."""
    raise_if_cancelled(caller)
    worktree_id, rel_path = _parse_conflict_uri(request.uri)
    source = request.pattern if request.regex else re.escape(request.pattern)
    expr = re.compile(source, re.IGNORECASE if request.ignore_case else 0)

    def _emit_lines(uri: str, text: str) -> Iterator[ResourceSearchMatch]:
        for line_no, line in enumerate(text.splitlines(), start=1):
            raise_if_cancelled(caller)
            if expr.search(line):
                yield ResourceSearchMatch(uri, line, line=line_no)

    if worktree_id is not None:
        record = load_conflict_worktree(caller.workspace, worktree_id)
        if record is None:
            return None
        if rel_path is not None:
            text = render_conflict_file(record, rel_path)
            if text is None:
                return None
            return search_page(request, _emit_lines(request.uri, text))
        targets: tuple[WorktreeRecord, ...] = (record,)
    else:
        targets = list_conflict_worktrees(caller.workspace)

    def _matches() -> Iterator[ResourceSearchMatch]:
        for record in targets:
            raise_if_cancelled(caller)
            summary_uri = f"conflict://{record.worktree_id}"
            yield from _emit_lines(summary_uri, render_conflict_summary(record))
            for file_path in conflict_file_paths(record):
                text = render_conflict_file(record, file_path)
                if text is not None:
                    yield from _emit_lines(f"{summary_uri}/{file_path}", text)

    return search_page(request, _matches())


CONFLICT_READER = ResourceReader(
    scheme="conflict",
    handler=read_conflict_resource,
    line_paging=True,
    inventory_uri="conflict://",
    detail="Read-only inspection, enumeration, and search for conflicted isolated subagent worktrees (conflict://<worktree_id>[/<path>]).",
    enumerate=enumerate_conflict_resources,
    search=search_conflict_resources,
    pattern_filter=True,
)
