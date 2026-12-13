"""Bounded text, artifact and discovery pages for resource readers."""

from __future__ import annotations

import codecs
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import CancelledError

from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_BYTES,
    MAX_RESOURCE_PAGE_ITEMS,
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
)
from voidcode.sdk.services import ArtifactPage
from voidcode.sdk.services import ArtifactPageReader as ArtifactPageReader
from voidcode.sdk.tools import RASTER_IMAGE_MIMES, AttachmentOutput, OutputBounds, TextOutput


def _page_items[Item: (ResourceEnumEntry, ResourceSearchMatch)](
    request: ResourceEnumRequest | ResourceSearchRequest, items: Iterable[Item]
) -> tuple[tuple[Item, ...], int | None]:
    remaining = MAX_RESOURCE_PAGE_BYTES
    limit = request.limit or MAX_RESOURCE_PAGE_ITEMS
    page: list[Item] = []
    for index, item in enumerate(items, 1):
        if index < request.offset:
            continue
        text = (item.label or "") if isinstance(item, ResourceEnumEntry) else item.text
        remaining -= len(item.uri.encode("utf-8")) + len(text.encode("utf-8"))
        if len(page) == limit or remaining < 0:
            return tuple(page), index
        page.append(item)
    return tuple(page), None


def enumeration_page(request: ResourceEnumRequest, entries: Sequence[ResourceEnumEntry]) -> ResourceEnumPage:
    page, cursor = _page_items(request, entries)
    return ResourceEnumPage(page, cursor, total_count=len(entries))


def search_page(request: ResourceSearchRequest, matches: Iterable[ResourceSearchMatch]) -> ResourceSearchPage:
    page, cursor = _page_items(request, matches)
    return ResourceSearchPage(page, cursor, truncated=cursor is not None)


def format_resource_text(
    content: str,
    *,
    raw_content: str | None = None,
    content_hash: str | None = None,
    next_offset: int | None = None,
    next_byte_offset: int | None = None,
    truncated: bool = False,
    partial: bool = False,
    bounds: OutputBounds | None = None,
) -> TextOutput:
    text = content
    if content_hash is not None:
        text = f"{text}\nSHA-256 content hash: {content_hash}"
    if next_offset is not None:
        text = f"{text}\nNext offset: {next_offset}"
    if next_byte_offset is not None:
        text = f"{text}\nNext byte offset: {next_byte_offset} (zero-based UTF-8 byte offset; continue with byte_offset={next_byte_offset})"
    if raw_content:
        text = f"{text}\n\n{raw_content}"
    if bounds is not None:
        return TextOutput(text, bounds=bounds)
    return TextOutput(text, bounds=OutputBounds(truncated=truncated, partial=partial))


def raise_if_cancelled(caller: ResourceReadCaller) -> None:
    """The shared cancellation check for every scheme reader/page renderer."""
    if caller.abort_signal is not None and caller.abort_signal.cancelled:
        raise CancelledError("read cancelled")


def render_stored_artifact_page(
    *,
    uri: str,
    digest: str,
    services: ArtifactPageReader,
    caller: ResourceReadCaller,
    offset: int = 1,
    limit: int = 2000,
    byte_offset: int | None = None,
    byte_limit: int | None = None,
) -> ResourcePage | None:
    """Render one bounded page of stored artifact bytes addressed by digest.

    ``None`` means the digest is not stored. Callers parse their own URI.
    Only genuine absence maps to ``None``; permission, storage, bound, and
    contract errors propagate so the runtime reports them visibly.
    """
    raise_if_cancelled(caller)

    def _window(byte_start: int, byte_length: int = MAX_RESOURCE_PAGE_BYTES) -> ArtifactPage:
        raise_if_cancelled(caller)
        return services.read_artifact(digest, offset=byte_start, limit=byte_length)

    head: ArtifactPage | None = None

    def _page(byte_start: int, byte_length: int = MAX_RESOURCE_PAGE_BYTES) -> ArtifactPage:
        nonlocal head
        if byte_start == 0 and byte_length == MAX_RESOURCE_PAGE_BYTES:
            if head is None:
                head = _window(0, byte_length)
            return head
        return _window(byte_start, byte_length)

    try:
        first_page = _page(0)
    except FileNotFoundError:
        return None
    artifact = first_page.artifact
    media_type = artifact.media_type

    if byte_offset is None and media_type in RASTER_IMAGE_MIMES:
        return ResourcePage(
            output=AttachmentOutput(
                media_type,
                None,
                presentation=f"Image artifact read successfully; full image: {uri}.",
                bounds=OutputBounds(reference=artifact, source=uri),
            ),
            body={
                "path": uri,
                "type": "attachment",
                "artifact": artifact.as_payload(),
            },
        )

    if byte_offset is not None:
        window_limit = min(byte_limit if byte_limit is not None else MAX_RESOURCE_PAGE_BYTES, MAX_RESOURCE_PAGE_BYTES)
        window = _page(byte_offset, window_limit)
        data = window.data
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        raw_content = decoder.decode(data, final=window.eof)
        if len(raw_content.encode("utf-8")) > MAX_RESOURCE_PAGE_BYTES:
            data = data[: MAX_RESOURCE_PAGE_BYTES // 3]
            decoder.reset()
            raw_content = decoder.decode(data, final=False)
        consumed = len(data) - len(decoder.getstate()[0])
        next_byte_offset = None if window.eof and consumed == len(window.data) else window.offset + consumed
        truncated = next_byte_offset is not None
        partial = byte_offset > 0 or truncated
        summary = f"Read {consumed} artifact byte(s) from byte offset {byte_offset}"
        summary += f"; continue with byte_offset={next_byte_offset}." if next_byte_offset is not None else "."
        return ResourcePage(
            output=format_resource_text(
                summary,
                raw_content=raw_content,
                content_hash=artifact.sha256,
                next_byte_offset=next_byte_offset,
                truncated=truncated,
                partial=partial,
                bounds=OutputBounds(truncated=truncated, partial=partial, reference=artifact),
            ),
            body={
                "path": uri,
                "type": "artifact",
                "artifact": artifact.as_payload(),
                "offset": byte_offset,
                "offset_unit": "bytes",
                "byte_limit": window_limit,
                "next_byte_offset": next_byte_offset,
                "truncated": truncated,
                "partial": partial,
                "byte_count": consumed,
                "raw_content": raw_content,
            },
        )

    page_limit = min(limit, 2000)
    byte_start = 0
    remaining = max(0, offset - 1)
    while remaining > 0:
        window = _page(byte_start)
        chunk = window.data
        newlines = chunk.count(b"\n")
        if newlines >= remaining:
            index = -1
            for _ in range(remaining):
                index = chunk.index(b"\n", index + 1)
            byte_start += index + 1
            break
        remaining -= newlines
        if not chunk or window.eof:
            raise ValueError(f"Offset {offset} is out of range for this artifact")
        byte_start += len(chunk)

    window = _page(byte_start)
    data = window.data
    if not window.eof:
        last_newline = data.rfind(b"\n")
        if last_newline == -1:
            return render_stored_artifact_page(
                uri=uri,
                digest=digest,
                services=services,
                caller=caller,
                offset=offset,
                limit=limit,
                byte_offset=byte_start,
            )
        data = data[: last_newline + 1]
    text = data.decode("utf-8", "replace")
    if len(text.encode("utf-8")) > MAX_RESOURCE_PAGE_BYTES:
        return render_stored_artifact_page(
            uri=uri,
            digest=digest,
            services=services,
            caller=caller,
            offset=offset,
            limit=limit,
            byte_offset=byte_start,
        )
    page_lines = text.split("\n")
    if page_lines[-1] == "":
        page_lines.pop()
    page_lines = [line[:-1] if line.endswith("\r") else line for line in page_lines]
    shown = page_lines[:page_limit]
    has_more = len(shown) < len(page_lines) or not window.eof
    partial = offset > 1 or has_more
    next_offset = offset + len(shown) if has_more else None
    raw_content = "\n".join(shown)
    if shown and (len(shown) < len(page_lines) or text.endswith("\n")):
        raw_content += "\n"
    summary = f"Read {len(shown)} line(s) from {uri}"
    if has_more:
        summary += f"; continue with offset={next_offset}." if next_offset is not None else "; output is truncated."
    else:
        summary += "."
    return ResourcePage(
        output=format_resource_text(
            summary,
            raw_content=raw_content,
            content_hash=artifact.sha256,
            next_offset=next_offset,
            truncated=has_more,
            partial=partial,
            bounds=OutputBounds(truncated=has_more, partial=partial, reference=artifact),
        ),
        body={
            "path": uri,
            "type": "artifact",
            "artifact": artifact.as_payload(),
            "offset": offset,
            "offset_unit": "lines",
            "limit": page_limit,
            "next_offset": next_offset,
            "truncated": has_more,
            "partial": partial,
            "byte_count": len(raw_content.encode("utf-8")),
            "raw_content": raw_content,
            "line_count": len(shown),
        },
    )


def render_text_resource_page(
    *,
    uri: str,
    text: str,
    resource_type: str,
    offset: int = 1,
    limit: int | None = None,
    summary_prefix: str | None = None,
    extra_body: Mapping[str, object] | None = None,
) -> ResourcePage:
    """Render one bounded line page of an already-decoded UTF-8 resource string."""
    if type(offset) is not int or offset < 1:
        raise ValueError("resource read offset must be a positive integer")
    page_limit = min(limit if limit is not None else 2000, 2000)
    if type(page_limit) is not int or page_limit < 1:
        raise ValueError("resource read limit must be a positive integer")

    lines = text.splitlines(keepends=True)
    if not lines:
        if offset > 1:
            raise ValueError(f"Offset {offset} is out of range for {uri} (0 lines)")
        body: dict[str, object] = {
            "path": uri,
            "type": resource_type,
            "offset": 1,
            "limit": page_limit,
            "next_offset": None,
            "truncated": False,
            "partial": False,
            "byte_count": 0,
            "line_count": 0,
            "raw_content": "",
            **(dict(extra_body) if extra_body else {}),
        }
        summary = summary_prefix or f"Read 0 lines from {uri}."
        return ResourcePage(output=format_resource_text(summary, bounds=OutputBounds(source=uri)), body=body)

    if offset > len(lines):
        raise ValueError(f"Offset {offset} is out of range for {uri} ({len(lines)} lines)")

    shown: list[str] = []
    bytes_used = 0
    clipped = False
    for line in lines[offset - 1 : offset - 1 + page_limit]:
        encoded = line.encode("utf-8")
        if bytes_used + len(encoded) > MAX_RESOURCE_PAGE_BYTES:
            if not shown:
                # Guarantee at least a bounded prefix if line 1 alone exceeds the byte budget.
                clipped = True
                prefix = encoded[:MAX_RESOURCE_PAGE_BYTES].decode("utf-8", errors="ignore")
                shown.append(prefix)
                bytes_used = len(prefix.encode("utf-8"))
            break
        shown.append(line)
        bytes_used += len(encoded)

    end_index = (offset - 1) + len(shown)
    has_more = end_index < len(lines) or clipped
    next_offset = end_index + 1 if end_index < len(lines) else None
    partial = offset > 1 or has_more
    raw_content = "".join(shown)
    label = summary_prefix or f"Read {len(shown)} line(s) from {uri}"
    if summary_prefix is None:
        label += f"; continue with offset={next_offset}." if next_offset is not None else (" (truncated)." if clipped else ".")
    body = {
        "path": uri,
        "type": resource_type,
        "offset": offset,
        "limit": page_limit,
        "next_offset": next_offset,
        "truncated": has_more,
        "partial": partial,
        "byte_count": bytes_used,
        "line_count": len(lines),
        "raw_content": raw_content,
        **(dict(extra_body) if extra_body else {}),
    }
    return ResourcePage(
        output=format_resource_text(
            label,
            raw_content=raw_content,
            next_offset=next_offset,
            truncated=has_more,
            partial=partial,
            bounds=OutputBounds(truncated=has_more, partial=partial, source=uri),
        ),
        body=body,
    )
