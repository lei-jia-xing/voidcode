"""Read-only resource completion and bounded detail preview for client ``@`` popups."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING
from uuid import uuid4

from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_ITEMS,
    MAX_RESOURCE_PREVIEW_CHARS,
    RESOURCE_COMPLETION_SCHEMES,
    ResourceCompletionEntry,
    ResourceCompletionResult,
    ResourceContractError,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourcePreview,
    ResourceReadCaller,
    ResourceReadRequest,
    ResourceUnavailable,
    ResourceUnsupported,
)
from voidcode.sdk.services.common import SHA256_PATTERN
from voidcode.sdk.tools import TextOutput

from ..artifacts import ArtifactError, ArtifactNotFoundError
from ..services._reader_view import ResourceReaderServicesView

if TYPE_CHECKING:
    from ..plugins import LeaseContext, PluginRuntime
    from . import Core

_ARTIFACT_URI_RE = re.compile(r"artifact://([0-9a-f]{64})")
_ARTIFACT_SCAN_PAGE = 200
_PREVIEW_LINE_LIMIT = 8
_PREVIEW_BYTE_LIMIT = 512


def _parse_query(query: str) -> tuple[str, str]:
    if not isinstance(query, str) or "\x00" in query:
        raise ValueError("resource completion query must be a string without NUL")
    scheme, sep, suffix = query.partition("://")
    if not sep or scheme not in RESOURCE_COMPLETION_SCHEMES:
        raise ResourceUnsupported(f"resource completion is not enabled for {query!r}")
    return scheme, suffix


def _compact_line(text: str, *, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 1)].rstrip() + "…"


def _is_textual_media_type(media_type: str) -> bool:
    base = media_type.split(";", 1)[0].strip().lower()
    return not base or base.startswith("text/") or base == "application/json" or base.endswith("+json")


def _extract_artifact_digests(value: object, found: list[str]) -> None:
    if isinstance(value, str):
        for match in _ARTIFACT_URI_RE.finditer(value):
            found.append(match.group(1))
    elif isinstance(value, Mapping):
        for item in value.values():
            _extract_artifact_digests(item, found)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            _extract_artifact_digests(item, found)


def _session_artifact_digests(core: Core, session_id: str, *, limit: int | None = None, prefix: str = "") -> tuple[list[str], bool]:
    """Collect unique stored ``artifact://`` digests referenced by this session, newest first."""
    seen: set[str] = set()
    ordered: list[str] = []
    # Collect up to limit + 1 to detect truncation honestly without scanning unrelated history.
    target = None if limit is None else limit + 1
    normalized_prefix = prefix.casefold()
    row = core.session(session_id)
    end = row.last_event_sequence
    while end > 0:
        start = max(0, end - _ARTIFACT_SCAN_PAGE)
        events = core.store.events(session_id, after_sequence=start, limit=_ARTIFACT_SCAN_PAGE)
        for event in reversed(events):
            found: list[str] = []
            _extract_artifact_digests(event.payload, found)
            for digest in reversed(found):
                if digest in seen or (normalized_prefix and not digest.startswith(normalized_prefix)):
                    continue
                seen.add(digest)
                try:
                    core._artifacts.resolve(digest)
                except ArtifactError, ArtifactNotFoundError:
                    continue
                ordered.append(digest)
                if target is not None and len(ordered) >= target:
                    return ordered[:limit], True
        if start <= 0:
            break
        end = start
    return ordered, False


def _artifact_label(core: Core, digest: str) -> str:
    try:
        path = core._artifacts.resolve(digest)
        size = path.stat().st_size
    except OSError, ArtifactError, ArtifactNotFoundError:
        return "missing"
    media_type = core._artifacts.media_type(digest)
    return f"{media_type} · {size} bytes" if media_type else f"{size} bytes"


def _fuzzy_match(text: str, needle: str) -> tuple[int, int, int] | None:
    haystack = text.casefold()
    target = needle.casefold()
    if not target:
        return (0, 0, len(haystack))
    start: int | None = None
    gaps = 0
    cursor = 0
    previous = -1
    for ch in target:
        pos = haystack.find(ch, cursor)
        if pos < 0:
            return None
        if start is None:
            start = pos
        elif previous >= 0:
            gaps += pos - previous - 1
        previous = pos
        cursor = pos + 1
    assert start is not None
    return (start, gaps, len(haystack))


def _with_reader_lease(
    core: Core,
    runtime: PluginRuntime,
    *,
    session_id: str,
    owner: str,
    operation: str,
) -> tuple[ResourceReadCaller, ResourceReaderServicesView, LeaseContext]:
    invocation_id = f"{operation}:{uuid4().hex}"
    caller = ResourceReadCaller(
        session_id=session_id,
        workspace=core.workspace,
        revision_id=runtime.revision_id,
        run_id=invocation_id,
    )
    lease = runtime._open_lease(
        owner=owner,
        session_id=session_id,
        run_id=invocation_id,
        invocation_id=invocation_id,
        readonly=True,
        actor="client",
        workspace=core.workspace,
    )
    return caller, ResourceReaderServicesView(runtime, lease), lease


def complete_resources(core: Core, session_id: str, query: str, *, limit: int = 50) -> ResourceCompletionResult:
    """List bounded ``@local://``, ``@artifact://``, or ``@skill://`` completion candidates."""
    core.session(session_id)
    if type(limit) is not int or not 1 <= limit <= MAX_RESOURCE_PAGE_ITEMS:
        raise ValueError(f"limit must be an integer between 1 and {MAX_RESOURCE_PAGE_ITEMS}")
    scheme, suffix = _parse_query(query)
    with core.dispatch("resource completion", session_id=session_id) as generation:
        runtime = generation.plugin_runtime
        reader, owner = runtime.resource_reader(scheme)
        if scheme == "artifact":
            digests, truncated = _session_artifact_digests(core, session_id, limit=limit, prefix=suffix)
            entries = tuple(ResourceCompletionEntry(uri=f"artifact://{digest}", label=_artifact_label(core, digest)) for digest in digests)
            return ResourceCompletionResult(query=query, entries=entries, truncated=truncated)
        if reader.enumerate is None:
            raise ResourceUnsupported(f"resource scheme {scheme!r} does not support completion")
        caller, services, lease = _with_reader_lease(core, runtime, session_id=session_id, owner=owner, operation="resource_complete")
        try:
            page = reader.enumerate(
                ResourceEnumRequest(f"{scheme}://", limit=MAX_RESOURCE_PAGE_ITEMS),
                caller,
                services,
            )
        finally:
            runtime._revoke_lease(lease)
    if page is None:
        return ResourceCompletionResult(query=query, entries=(), truncated=False)
    if not isinstance(page, ResourceEnumPage):
        raise ResourceContractError(f"resource reader {scheme!r} must answer with a ResourceEnumPage or None")
    query_cf = query.casefold()
    prefix_matches = [item for item in page.entries if item.uri.casefold().startswith(query_cf)]
    if prefix_matches or not suffix:
        ordered = sorted(prefix_matches, key=lambda item: item.uri.casefold())
    else:
        ranked: list[tuple[tuple[int, int, int], str, ResourceCompletionEntry]] = []
        for item in page.entries:
            item_suffix = item.uri.partition("://")[2]
            rank = _fuzzy_match(item_suffix, suffix)
            if rank is not None:
                ranked.append((rank, item.uri.casefold(), ResourceCompletionEntry(uri=item.uri, label=item.label)))
        ranked.sort(key=lambda row: (row[0], row[1]))
        entries = tuple(row[2] for row in ranked[:limit])
        return ResourceCompletionResult(query=query, entries=entries, truncated=len(ranked) > limit or page.next_offset is not None)
    entries = tuple(ResourceCompletionEntry(uri=item.uri, label=item.label) for item in ordered[:limit])
    return ResourceCompletionResult(query=query, entries=entries, truncated=len(ordered) > limit or page.next_offset is not None)


def preview_resource(core: Core, session_id: str, uri: str) -> ResourcePreview | None:
    """Read one tiny, bounded preview for a highlighted ``@`` resource candidate."""
    core.session(session_id)
    scheme, suffix = _parse_query(uri)
    with core.dispatch("resource preview", session_id=session_id) as generation:
        runtime = generation.plugin_runtime
        reader, owner = runtime.resource_reader(scheme)
        if scheme == "artifact":
            if SHA256_PATTERN.fullmatch(suffix) is None:
                raise ValueError(f"invalid artifact id: {suffix}")
            digests, _ = _session_artifact_digests(core, session_id, limit=None, prefix=suffix)
            if suffix not in digests:
                return None
            try:
                raw, total, _eof, media_type = core._artifacts.read(suffix, offset=0, limit=_PREVIEW_BYTE_LIMIT)
            except ArtifactNotFoundError:
                return None
            summary = _compact_line(f"{media_type} · {total} bytes" if media_type else f"{total} bytes", limit=MAX_RESOURCE_PREVIEW_CHARS)
            excerpt: str | None = None
            if raw and b"\x00" not in raw and _is_textual_media_type(media_type):
                compact = _compact_line(raw.decode("utf-8", errors="ignore"), limit=MAX_RESOURCE_PREVIEW_CHARS)
                if compact:
                    excerpt = compact
            return ResourcePreview(uri=uri, summary=summary, excerpt=excerpt)
        caller, services, lease = _with_reader_lease(core, runtime, session_id=session_id, owner=owner, operation="resource_preview")
        try:
            page = reader.handler(
                ResourceReadRequest(uri, offset=1, limit=_PREVIEW_LINE_LIMIT),
                caller,
                services,
            )
        except ResourceUnsupported:
            return ResourcePreview(uri=uri, summary="binary or non-UTF-8 resource", excerpt=None)
        except ResourceUnavailable:
            raise
        finally:
            runtime._revoke_lease(lease)
    if page is None:
        return None
    if not isinstance(page, ResourcePage):
        raise ResourceContractError(f"resource reader {scheme!r} must answer with a ResourcePage or None")
    body = page.body
    raw_content = body.get("raw_content") if isinstance(body, Mapping) else None
    text = raw_content if isinstance(raw_content, str) else (page.output.text if isinstance(page.output, TextOutput) else "")
    description = body.get("description") if isinstance(body, Mapping) else None
    if scheme == "skill" and isinstance(description, str) and description.strip():
        summary = _compact_line(f"skill · {description}", limit=MAX_RESOURCE_PREVIEW_CHARS)
        skill_body = text
        if skill_body.startswith("## Skill: ") and "\n\n" in skill_body:
            skill_body = skill_body.split("\n\n", 1)[1]
        excerpt = _compact_line(skill_body, limit=MAX_RESOURCE_PREVIEW_CHARS) if skill_body.strip() else None
    else:
        line_count = body.get("line_count") if isinstance(body, Mapping) else None
        summary = f"{scheme} · {line_count} lines shown" if type(line_count) is int else f"{scheme} resource"
        excerpt = _compact_line(text, limit=MAX_RESOURCE_PREVIEW_CHARS) if text.strip() else None
    return ResourcePreview(uri=uri, summary=_compact_line(summary, limit=MAX_RESOURCE_PREVIEW_CHARS), excerpt=excerpt)
