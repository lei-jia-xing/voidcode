"""Files plugin readers for the manual, visible tools, artifacts and session history."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs

from voidcode.capabilities.resource_pages import render_stored_artifact_page
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_BYTES,
    TOOL_DOCUMENTATION_BODY_TYPE,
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
    ResourceUnavailable,
    ResourceUnsupported,
    enumeration_page,
    format_resource_text,
    raise_if_cancelled,
    render_text_resource_page,
    search_page,
)
from voidcode.sdk.services import ArtifactPage
from voidcode.sdk.services.common import SHA256_PATTERN
from voidcode.sdk.tools import OutputBounds, ToolDefinition, is_read_tier

from .info import PAGES
from .paths import LOCAL_URI_PREFIX, parse_local_relative

DEFAULT_ARTIFACT_LIMIT = 2000
DEFAULT_TRANSCRIPT_LIMIT = 20
_SEARCH_CHUNK_BYTES = 64 * 1024


def _artifact_id(uri: str) -> str:
    artifact_id = uri[len("artifact://") :].strip()
    if not artifact_id:
        raise ValueError("artifact://<id> requires an artifact id")
    if SHA256_PATTERN.fullmatch(artifact_id) is None:
        raise ValueError(f"invalid artifact id: {artifact_id}")
    return artifact_id


def _decode_artifact_line(raw_line: bytes) -> str:
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ResourceUnsupported("artifact search requires valid UTF-8 content") from exc


def _iter_artifact_lines(
    digest: str,
    first_page: ArtifactPage,
    *,
    caller: ResourceReadCaller,
    services: ResourceReaderServices,
) -> Iterator[tuple[int, int, str]]:
    page = first_page
    line_number = 1
    line_offset = page.offset
    pending = bytearray()
    while True:
        raise_if_cancelled(caller)
        data = page.data
        cursor = 0
        while (newline := data.find(b"\n", cursor)) >= 0:
            segment = data[cursor:newline]
            if len(pending) + len(segment) > MAX_RESOURCE_PAGE_BYTES:
                raise ResourceUnsupported("artifact search does not support lines larger than one resource page")
            pending.extend(segment)
            raw_line = bytes(pending)
            pending.clear()
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            yield line_number, line_offset, _decode_artifact_line(raw_line)
            line_number += 1
            cursor = newline + 1
            line_offset = page.offset + cursor
        tail = data[cursor:]
        if len(pending) + len(tail) > MAX_RESOURCE_PAGE_BYTES:
            raise ResourceUnsupported("artifact search does not support lines larger than one resource page")
        pending.extend(tail)
        if page.eof:
            break
        page = services.read_artifact(digest, offset=page.offset + len(data), limit=_SEARCH_CHUNK_BYTES)
    if pending:
        raw_line = bytes(pending)
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        yield line_number, line_offset, _decode_artifact_line(raw_line)


def _tool_documentation_content(definition: ToolDefinition, owner: str | None) -> tuple[str, str, dict[str, object], list[str], bool]:
    guidance = definition.description
    schema = json_wire_object(definition.input_schema)
    effects = sorted(effect.value for effect in definition.effects)
    read_only = is_read_tier(definition.effects)
    parts = [f"# Tool: {definition.name}"]
    if owner is not None:
        parts.append(f"owner: {owner}")
    parts.append(guidance)
    if definition.manual:
        parts.extend(("Manual:", definition.manual))
    parts.extend(
        (
            "JSON input schema (input_schema):",
            json.dumps(schema, indent=2),
            "effects: " + ", ".join(effects),
            f"read_only: {str(read_only).lower()}",
        )
    )
    return "\n\n".join(parts), guidance, schema, effects, read_only


def read_tool_documentation(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    raise_if_cancelled(caller)
    name = request.uri.partition("://")[2]
    if not name:
        lines = ["# Visible tools", ""]
        for tool in services.list_tools():
            raise_if_cancelled(caller)
            owner = services.tool_owner(tool.name)
            label = f" (owner: {owner})" if owner is not None else ""
            description = tool.description.partition("\n")[0][:120]
            lines.append(f"- tool://{tool.name}{label} — {description}")
        return render_text_resource_page(
            uri=request.uri, text="\n".join(lines), resource_type="tool_catalog", offset=request.offset, limit=request.limit
        )
    if "," in name:
        raw_names = name.split(",")
        if any(not part.strip() for part in raw_names):
            raise ValueError(f"invalid batch tool URI {request.uri!r}: empty tool name segment")
        requested_names = list(dict.fromkeys(part.strip() for part in raw_names))
        resolved: list[tuple[ToolDefinition, str | None]] = []
        missing: list[str] = []
        for tool_name in requested_names:
            raise_if_cancelled(caller)
            definition = services.tool_definition(tool_name)
            if definition is None:
                missing.append(tool_name)
            else:
                resolved.append((definition, services.tool_owner(tool_name)))
        if missing:
            raise ValueError(f"unknown or hidden tool(s) in {request.uri!r}: {', '.join(missing)}")
    else:
        definition = services.tool_definition(name)
        if definition is None:
            return None
        resolved = [(definition, services.tool_owner(name))]

    if len(resolved) == 1:
        definition, owner = resolved[0]
        content, guidance, schema, effects, read_only = _tool_documentation_content(definition, owner)
        extra_body: dict[str, object] = {
            "tool_name": definition.name,
            "tool_names": [definition.name],
            "owner": owner,
            "effects": effects,
            "read_only": read_only,
            "guidance": guidance,
            "input_schema": schema,
        }
        if definition.manual is not None:
            extra_body["manual"] = definition.manual
    else:
        rendered_parts = [_tool_documentation_content(definition, owner)[0] for definition, owner in resolved]
        content = "\n\n---\n\n".join(rendered_parts)
        extra_body = {"tool_names": [definition.name for definition, _ in resolved]}
    return render_text_resource_page(
        uri=request.uri,
        text=content,
        resource_type=TOOL_DOCUMENTATION_BODY_TYPE,
        offset=request.offset,
        limit=request.limit,
        extra_body=extra_body,
    )


def _tool_entry(definition: ToolDefinition) -> ResourceEnumEntry:
    label = definition.description.splitlines()[0][:100] if definition.description else None
    return ResourceEnumEntry(f"tool://{definition.name}", label)


def enumerate_tool_resources(request: ResourceEnumRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceEnumPage | None:
    raise_if_cancelled(caller)
    suffix = request.uri.partition("://")[2]
    if suffix:
        definition = services.tool_definition(suffix)
        if definition is None:
            return None
        return enumeration_page(request, (_tool_entry(definition),))
    return enumeration_page(request, tuple(_tool_entry(definition) for definition in services.list_tools()))


def search_tool_resource(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    suffix = request.uri.partition("://")[2]

    def named_matches(definition: ToolDefinition) -> Iterator[ResourceSearchMatch]:
        uri = f"tool://{definition.name}"
        content = _tool_documentation_content(definition, services.tool_owner(definition.name))[0]
        yield from request.matching_lines(content, caller, uri=uri)

    def catalog_matches() -> Iterator[ResourceSearchMatch]:
        expression = request.compile_pattern()
        for definition in services.list_tools():
            raise_if_cancelled(caller)
            uri = f"tool://{definition.name}"
            owner = services.tool_owner(definition.name)
            manual_lines = definition.manual.splitlines() if definition.manual else ()
            lines = (definition.name, *definition.description.splitlines(), *manual_lines, *((owner,) if owner is not None else ()))
            for text in lines:
                if expression.search(text):
                    yield ResourceSearchMatch(uri, text)

    if suffix:
        definition = services.tool_definition(suffix)
        if definition is None:
            return None
        return search_page(request, named_matches(definition))
    return search_page(request, catalog_matches())


def read_artifact_resource(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    artifact_id = _artifact_id(request.uri)
    return render_stored_artifact_page(
        uri=request.uri,
        digest=artifact_id,
        services=services,
        caller=caller,
        offset=request.offset,
        limit=request.limit if request.limit is not None else DEFAULT_ARTIFACT_LIMIT,
        byte_offset=request.byte_offset,
        byte_limit=request.byte_limit,
    )


def search_artifact_resource(
    request: ResourceSearchRequest,
    caller: ResourceReadCaller,
    services: ResourceReaderServices,
) -> ResourceSearchPage | None:
    artifact_id = _artifact_id(request.uri)
    raise_if_cancelled(caller)
    try:
        first_page = services.read_artifact(artifact_id, offset=0, limit=_SEARCH_CHUNK_BYTES)
    except FileNotFoundError:
        return None
    media_type = first_page.artifact.media_type.split(";", 1)[0].strip().lower()
    if not (media_type.startswith("text/") or media_type == "application/json" or media_type.endswith("+json")):
        raise ResourceUnsupported("artifact search requires text or JSON content")

    expression = request.compile_pattern()
    max_text = MAX_RESOURCE_PAGE_BYTES - len(request.uri.encode("utf-8"))

    def matches() -> Iterator[ResourceSearchMatch]:
        for line, byte_offset, text in _iter_artifact_lines(artifact_id, first_page, caller=caller, services=services):
            if expression.search(text):
                if len(text.encode("utf-8")) > max_text:
                    raise ResourceUnsupported("artifact search match exceeds the resource page byte limit")
                yield ResourceSearchMatch(request.uri, text, line=line, byte_offset=byte_offset)

    return search_page(request, matches())


def read_transcript_resource(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    raise_if_cancelled(caller)
    raw_target = request.uri[len("transcript://") :].strip()
    session_id, _, query = raw_target.partition("?")
    session_id = session_id.strip()
    if not session_id:
        raise ValueError("transcript://<session_id> requires a session id")
    if "/" in session_id or "?" in session_id:
        raise ValueError("session_id must not contain '/' or '?'")
    after_sequence = 0
    offset = 0
    if query:
        try:
            params = parse_qs(query, strict_parsing=True, keep_blank_values=True)
        except ValueError as exc:
            raise ValueError(f"invalid transcript query: {exc}") from exc
        unknown = sorted(set(params) - {"after_sequence", "offset"})
        if unknown:
            raise ValueError(f"unsupported transcript query parameter: {unknown[0]}")
        for name in ("after_sequence", "offset"):
            values = params.get(name)
            if values is None:
                continue
            if len(values) != 1 or not values[0].isdecimal():
                raise ValueError(f"transcript {name} must be one non-negative integer")
            try:
                value = int(values[0])
            except ValueError as exc:
                raise ValueError(f"transcript {name} exceeds the supported integer length") from exc
            if name == "after_sequence":
                after_sequence = value
            else:
                offset = value
    page = services.read_session_history(session_id, after_sequence=after_sequence, offset=offset, limit=DEFAULT_TRANSCRIPT_LIMIT)
    truncated = page.truncated
    body_text = page.text if page.text else "(no readable events in this range)"
    lines = [
        f"Transcript for session {session_id} after sequence {after_sequence} (untrusted session data).",
        body_text,
    ]
    next_uri: str | None = None
    if truncated:
        next_uri = f"transcript://{session_id}?after_sequence={page.next_after_sequence}&offset={page.next_offset}"
        lines.append(f"More history: read(path={json.dumps(next_uri)}). The cursor offset counts UTF-8 bytes within one rendered block.")
    return ResourcePage(
        output=format_resource_text(
            "\n".join(lines),
            truncated=truncated,
            partial=truncated,
            bounds=OutputBounds(truncated=truncated, partial=truncated, reference=next_uri),
        ),
        body={
            "path": request.uri,
            "type": "transcript",
            "session_id": session_id,
            "after_sequence": after_sequence,
            "next_after_sequence": page.next_after_sequence,
            "next_offset": page.next_offset,
            "offset_unit": "bytes",
            "truncated": truncated,
        },
    )


def read_info(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    raise_if_cancelled(caller)
    name = request.uri.partition("://")[2]
    if name not in PAGES:
        return None
    _, render = PAGES[name]
    return render_text_resource_page(uri=request.uri, text=render(services), resource_type="info_page", offset=request.offset, limit=request.limit)


def enumerate_info(request: ResourceEnumRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourceEnumPage | None:
    raise_if_cancelled(caller)
    scope = request.uri.partition("://")[2]
    if scope not in PAGES:
        return None
    entries = tuple(ResourceEnumEntry(f"info://{name}", label) for name, (label, _) in PAGES.items() if name and (not scope or name == scope))
    return enumeration_page(request, entries)


def search_info(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    scope = request.uri.partition("://")[2]
    if scope not in PAGES:
        return None

    def matches() -> Iterator[ResourceSearchMatch]:
        for name, (_, render) in PAGES.items():
            if not scope or name == scope:
                raise_if_cancelled(caller)
                yield from request.matching_lines(render(services), caller, uri=f"info://{name}")

    return search_page(request, matches())


def _resolve_local_resource(uri: str, services: ResourceReaderServices) -> tuple[Path, Path]:
    rel = parse_local_relative(uri)
    if rel is None:
        raise ValueError(f"unsupported local URI: {uri}")
    local_root = services.session_local_dir()
    if local_root is None:
        raise ResourceUnavailable("session local:// storage is unavailable")
    root = local_root.resolve()
    target = root if not rel else (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Path escapes local:// root: {uri}")
    return root, target


def _iter_local_files(root: Path, base: Path, caller: ResourceReadCaller) -> Iterator[tuple[str, Path]]:
    if base.is_symlink():
        return
    if base.is_file():
        yield (f"{LOCAL_URI_PREFIX}{base.relative_to(root).as_posix()}", base)
        return
    if not base.is_dir():
        return
    for directory, dirnames, filenames in base.walk():
        raise_if_cancelled(caller)
        dirnames[:] = sorted(name for name in dirnames if not (directory / name).is_symlink())
        for name in sorted(filenames):
            raise_if_cancelled(caller)
            child = directory / name
            if child.is_symlink() or not child.is_file():
                continue
            yield (f"{LOCAL_URI_PREFIX}{child.relative_to(root).as_posix()}", child)


def read_local_resource(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    raise_if_cancelled(caller)
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ResourceUnsupported("local:// resource reader uses line paging")
    root, target = _resolve_local_resource(request.uri, services)
    if not target.exists():
        if target == root:
            return render_text_resource_page(
                uri=LOCAL_URI_PREFIX,
                text="",
                resource_type="local",
                offset=request.offset,
                limit=request.limit,
                summary_prefix="No local scratch files in this session yet.",
            )
        return None
    if target.is_dir():
        entries = tuple(uri for uri, _ in _iter_local_files(root, target, caller))
        summary = "No local scratch files in this session yet." if not entries else f"Listed {len(entries)} local:// file(s)."
        return render_text_resource_page(
            uri=request.uri,
            text="\n".join(entries) + "\n" if entries else "",
            resource_type="local",
            offset=request.offset,
            limit=request.limit,
            summary_prefix=summary,
        )
    if target.is_symlink() or not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ResourceUnsupported("local:// resource reader requires UTF-8 text") from exc
    return render_text_resource_page(
        uri=f"{LOCAL_URI_PREFIX}{target.relative_to(root).as_posix()}",
        text=text,
        resource_type="local",
        offset=request.offset,
        limit=request.limit,
    )


def enumerate_local_resources(request: ResourceEnumRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceEnumPage | None:
    raise_if_cancelled(caller)
    root, target = _resolve_local_resource(request.uri, services)
    if not target.exists():
        return enumeration_page(request, ()) if target == root else None
    entries = tuple(ResourceEnumEntry(uri, f"{path.stat().st_size} bytes") for uri, path in _iter_local_files(root, target, caller))
    return enumeration_page(request, entries)


def search_local_resource(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    raise_if_cancelled(caller)
    root, target = _resolve_local_resource(request.uri, services)
    if not target.exists():
        return search_page(request, ()) if target == root else None

    def matches() -> Iterator[ResourceSearchMatch]:
        for uri, path in _iter_local_files(root, target, caller):
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            yield from request.matching_lines(text, caller, uri=uri)

    return search_page(request, matches())


def create_resource_readers() -> tuple[ResourceReader, ...]:
    """The default resource namespaces the files plugin serves."""
    return (
        ResourceReader(
            "tool",
            read_tool_documentation,
            inventory_uri="tool://",
            line_paging=True,
            detail="Visible tools. Read tool://<name> (or tool://a,b to batch) for the full input schema, owner and effects.",
            enumerate=enumerate_tool_resources,
            search=search_tool_resource,
        ),
        ResourceReader(
            "info",
            read_info,
            inventory_uri="info://",
            line_paging=True,
            detail="VoidCode manual. See info://plugin to write a plugin.",
            enumerate=enumerate_info,
            search=search_info,
        ),
        ResourceReader(
            scheme="artifact",
            handler=read_artifact_resource,
            line_paging=True,
            byte_paging=True,
            detail="Content-addressed text artifacts support search and line/byte paging.",
            search=search_artifact_resource,
        ),
        ResourceReader(
            "transcript",
            read_transcript_resource,
            detail="transcript://<session_id> shows session or child history. Follow the returned URI for the next page.",
        ),
        ResourceReader(
            "local",
            read_local_resource,
            inventory_uri=LOCAL_URI_PREFIX,
            line_paging=True,
            detail="Session-scoped scratch files (local://<path>). Read/write/edit freely even in read-only plugin overlays like /plan.",
            enumerate=enumerate_local_resources,
            search=search_local_resource,
        ),
    )
