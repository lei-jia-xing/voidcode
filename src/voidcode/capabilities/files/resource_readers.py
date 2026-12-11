"""Default ``tool://``, ``artifact://``, ``transcript://``, and ``docs://`` readers.

Ordinary bundled capability adapters registered by the files plugin: they
parse their own URI, choose their own defaults, and render bounded pages
through the narrow ``ResourceReaderServices`` surface. The ``read`` tool
never imports this module; registration flows through ``Plugin``.

Each reader declares which generic cursors it honors instead of ignoring
them: ``artifact://`` pages bytes by default and lines with ``offset``
(``offset_unit`` says which), ``transcript://`` pages with the URI's own
UTF-8 byte cursor and rejects ``offset``, and ``tool://`` is a single
document with no paging arguments. ``tool://`` and ``docs://`` are single
documents for reading but enumerable and searchable scopes for discovery.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence
from urllib.parse import parse_qs

from voidcode.capabilities.resource_pages import format_resource_text, raise_if_cancelled, render_stored_artifact_page
from voidcode.sdk.command_help import command_usage
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.resources import (
    DOCS_BODY_TYPE,
    MAX_RESOURCE_PAGE_BYTES,
    MAX_RESOURCE_PAGE_ITEMS,
    TOOL_DOCUMENTATION_BODY_TYPE,
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnsupported,
)
from voidcode.sdk.services import ArtifactPage
from voidcode.sdk.services.common import SHA256_PATTERN
from voidcode.sdk.tools import OutputBounds, ToolDefinition, is_read_tier

DEFAULT_ARTIFACT_LIMIT = 2000
DEFAULT_TRANSCRIPT_LIMIT = 20
MAX_EVENT_PAGE = 200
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


def _reject_byte_args(request: ResourceReadRequest, *, scheme_label: str) -> None:
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ValueError(f"byte_offset and byte_limit are not supported for {scheme_label} URIs")


def _tool_documentation_content(definition: ToolDefinition, owner: str | None) -> tuple[str, str, dict[str, object], list[str], bool]:
    guidance = definition.description
    schema = json_wire_object(definition.input_schema)
    effects = sorted(effect.value for effect in definition.effects)
    read_only = is_read_tier(definition.effects)
    parts = [f"# Tool: {definition.name}"]
    if owner is not None:
        parts.append(f"owner: {owner}")
    parts.extend(
        (
            guidance,
            "JSON input schema (input_schema):",
            json.dumps(schema, indent=2),
            "effects: " + ", ".join(effects),
            f"read_only: {str(read_only).lower()}",
        )
    )
    return "\n\n".join(parts), guidance, schema, effects, read_only


def read_tool_documentation(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    del caller
    _reject_byte_args(request, scheme_label="tool://")
    if request.offset != 1:
        raise ValueError("offset is not supported for tool:// URIs")
    if request.limit is not None:
        raise ValueError("limit is not supported for tool:// URIs")
    tool_name = request.uri[len("tool://") :].strip()
    if not tool_name:
        raise ValueError("tool://<name> requires a tool name")
    definition = services.tool_definition(tool_name)
    if definition is None:
        return None
    owner = services.tool_owner(definition.name)
    content, guidance, schema, effects, read_only = _tool_documentation_content(definition, owner)
    return ResourcePage(
        output=format_resource_text(f"Read documentation for tool {tool_name}.", raw_content=content),
        body={
            "path": request.uri,
            "type": TOOL_DOCUMENTATION_BODY_TYPE,
            "tool_name": definition.name,
            "owner": owner,
            "effects": effects,
            "read_only": read_only,
            "guidance": guidance,
            "input_schema": schema,
            "raw_content": content,
        },
    )


def _search_expression(request: ResourceSearchRequest) -> re.Pattern[str]:
    source = request.pattern if request.regex else re.escape(request.pattern)
    return re.compile(source, re.IGNORECASE if request.ignore_case else 0)


def _bounded_search_page(request: ResourceSearchRequest, matches: Iterator[ResourceSearchMatch]) -> ResourceSearchPage:
    limit = request.limit or MAX_RESOURCE_PAGE_ITEMS
    collected: list[ResourceSearchMatch] = []
    content_bytes = 0
    result_index = 0
    next_offset: int | None = None
    for match in matches:
        result_index += 1
        if result_index < request.offset:
            continue
        if len(collected) == limit:
            next_offset = request.offset + len(collected)
            break
        match_bytes = len(match.uri.encode("utf-8")) + len(match.text.encode("utf-8"))
        if match_bytes > MAX_RESOURCE_PAGE_BYTES or content_bytes + match_bytes > MAX_RESOURCE_PAGE_BYTES:
            if not collected:
                raise ResourceUnsupported("search match exceeds the resource page byte limit")
            next_offset = request.offset + len(collected)
            break
        collected.append(match)
        content_bytes += match_bytes
    return ResourceSearchPage(tuple(collected), next_offset, truncated=next_offset is not None)


def _bounded_enum_page(request: ResourceEnumRequest, entries: tuple[ResourceEnumEntry, ...]) -> ResourceEnumPage:
    start = request.offset - 1
    if start >= len(entries):
        return ResourceEnumPage(entries=(), next_offset=None, total_count=len(entries))
    limit = request.limit if request.limit is not None else MAX_RESOURCE_PAGE_ITEMS
    end = min(len(entries), start + limit)
    next_offset = end + 1 if end < len(entries) else None
    return ResourceEnumPage(entries=entries[start:end], next_offset=next_offset, total_count=len(entries))


def _tool_entry(definition: ToolDefinition) -> ResourceEnumEntry:
    label = definition.description.splitlines()[0][:100] if definition.description else None
    return ResourceEnumEntry(f"tool://{definition.name}", label)


def enumerate_tool_resources(request: ResourceEnumRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceEnumPage | None:
    del caller
    suffix = request.uri[len("tool://") :].strip().strip("/")
    if suffix:
        definition = services.tool_definition(suffix)
        if definition is None:
            return None
        return _bounded_enum_page(request, (_tool_entry(definition),))
    return _bounded_enum_page(request, tuple(_tool_entry(definition) for definition in services.list_tools()))


def search_tool_resource(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    expression = _search_expression(request)
    suffix = request.uri[len("tool://") :].strip().strip("/")

    def named_matches(definition: ToolDefinition) -> Iterator[ResourceSearchMatch]:
        uri = f"tool://{definition.name}"
        content = _tool_documentation_content(definition, services.tool_owner(definition.name))[0]
        for line_number, text in enumerate(content.splitlines(), start=1):
            raise_if_cancelled(caller)
            if expression.search(text):
                yield ResourceSearchMatch(uri, text, line=line_number)

    def catalog_matches() -> Iterator[ResourceSearchMatch]:
        for definition in services.list_tools():
            raise_if_cancelled(caller)
            uri = f"tool://{definition.name}"
            owner = services.tool_owner(definition.name)
            lines = (definition.name, *definition.description.splitlines(), *((owner,) if owner is not None else ()))
            for text in lines:
                if expression.search(text):
                    yield ResourceSearchMatch(uri, text)

    if suffix:
        definition = services.tool_definition(suffix)
        if definition is None:
            return None
        return _bounded_search_page(request, named_matches(definition))
    return _bounded_search_page(request, catalog_matches())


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

    expression_source = request.pattern if request.regex else re.escape(request.pattern)
    expression = re.compile(expression_source, re.IGNORECASE if request.ignore_case else 0)
    limit = request.limit or MAX_RESOURCE_PAGE_ITEMS
    uri_bytes = len(request.uri.encode("utf-8"))
    content_bytes = 0
    result_index = 0
    matches: list[ResourceSearchMatch] = []
    next_offset = None
    for line, byte_offset, text in _iter_artifact_lines(artifact_id, first_page, caller=caller, services=services):
        if expression.search(text) is None:
            continue
        result_index += 1
        if result_index < request.offset:
            continue
        if len(matches) == limit:
            next_offset = request.offset + len(matches)
            break
        match_bytes = uri_bytes + len(text.encode("utf-8"))
        if match_bytes > MAX_RESOURCE_PAGE_BYTES or content_bytes + match_bytes > MAX_RESOURCE_PAGE_BYTES:
            if not matches:
                raise ResourceUnsupported("artifact search match exceeds the resource page byte limit")
            next_offset = request.offset + len(matches)
            break
        matches.append(ResourceSearchMatch(request.uri, text, line=line, byte_offset=byte_offset))
        content_bytes += match_bytes
    return ResourceSearchPage(tuple(matches), next_offset, truncated=next_offset is not None)


def read_transcript_resource(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    del caller
    _reject_byte_args(request, scheme_label="transcript://")
    if request.offset != 1:
        raise ValueError("offset is not supported for transcript:// URIs; use the URI's ?offset= UTF-8 byte cursor")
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
    limit = request.limit if request.limit is not None else DEFAULT_TRANSCRIPT_LIMIT
    limit = max(1, min(limit, MAX_EVENT_PAGE))
    page = services.read_session_history(session_id, after_sequence=after_sequence, offset=offset, limit=limit)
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


_DOCS_INDEX_TEXT = """Available documentation pages (read with the read tool, e.g. path="docs://services"):

- docs://tools — every tool admitted in the active revision that this session may
  see: name, owner, description, effects. (Individual tool docs: tool://<name>.)
- docs://commands — every admitted command: canonical name, owner, slash usage
  where it has one, description.
- docs://resources — admitted resource schemes with their declared capabilities
  (enumerable/searchable/paging and inventory URI where declared).
- docs://config — the active revision's effective execution configuration:
  model, reasoning effort, policy, spawn quota, admitted plugin sources.
- docs://services — the plugin-services surface grouped by protocol, generated
  live from the SDK protocols so names cannot drift.
- docs://plugin-authoring — how to write a plugin: create_plugin, the Plugin
  fields, hooks, state lifecycle transforms, self-bootstrap staging.
- docs://eval — the eval tool: persistent cells and tool() nested calls.

Unknown pages return no page. Documentation pages are single documents:
offset/limit/byte cursors are rejected, exactly like tool://.

Pages and tool documentation are searchable scopes: grep(pattern=...,
path="docs://") searches every page's text, path="docs://<page>" one page.
grep(path="tool://") searches admitted tool names and descriptions;
path="tool://<name>" searches one tool's rendered documentation.
"""

_PLUGIN_AUTHORING_TEXT = """Writing a VoidCode plugin (distilled contract; prose contracts live in
docs/contracts/plugin-authoring.md and hot-activation.md in the source tree).

A plugin is a directory whose __init__.py exports create_plugin(config) -> Plugin.
Discovery: bundled list, workspace .voidcode/plugins/<id>/ auto-discovery, or an
explicit plugins.<id>.path in voidcode.toml. Plugins are trusted in-process code;
admission validates names/schemas and freezes one immutable generation. The
reserved core surface (reload/resume/help commands and tool names) can never be
shadowed.

Plugin fields (all optional except as noted):
- tools: Tool objects (definition + invoke(call, *, context, services)).
  ToolDefinition carries name, description, input_schema, output_schema,
  effects (READ/WRITE/EXECUTE/... drive governance), deferred (advertise a
  stub until the model reads tool://<name>), replay_policy.
- tool_source: passive callback (context, services) -> ToolContribution tuple,
  composed fresh at every dispatch (how MCP surfaces remote tools).
- commands: slash commands; providers: model backends; views: declarative UI.
- queries: read-only named cross-plugin questions (services.query; typed via
  TypedQuery bind/ask in capabilities). resource_readers: scheme:// handlers.
- context / context_transform: per-turn text contributions; only the dynamic
  segment is transformable, the static system prefix is not.
- observer + observed_facts: typed fact subscriptions (closed fact kinds).
- pre_tool (fail-closed, may rewrite args), post_tool (may replace output text),
  session_start/session_end lifecycle notes.
- state=StateSchema(version, schema): owner state is schema-checked at
  activation. migrate_state(payload) (arity 1, pure, candidate-side) converts
  older stored copies during activation; prepare_deactivate(payload, scope,
  scope_key, tip) (arity 4, pure, current-side) runs when the owner is dropped;
  prepare_fork / inspect_fork_effects / settle_fork_effects handle rewind forks.
- config_schema: JSON Schema for this plugin's own config section. The product
  layer injects config["providers"] into every factory; strict parsers accept
  and ignore it. Never publish credentials into state, events, or views.

Self-bootstrap lifecycle: write the plugin source under .voidcode/plugins/<id>/
(auto-discovered and enabled; an explicit plugins.<id> entry in voidcode.toml
overrides discovery), then activate it. Two trigger paths: the agent-author
path — call the reload tool (approval applies as for any EXECUTE tool; the
switch applies at the next turn boundary as one atomic generation swap and the
new tools are callable from the following turn); and the plugin-internal path —
a tool calls services.request_activation(reason) (read-only and hook leases
cannot stage it). Refusals are recorded durably with blockers and the live
generation keeps serving. Iterating: rewriting an existing plugin file needs
its current expectedHash (read it first); a state schema increase without
migrate_state is refused at activation. To remove a plugin, set
plugins.<id>.enabled=false in voidcode.toml and reload again so its real
prepare_deactivate runs; its tool surface disappears with the old generation.

Introspection from inside a tool: services.list_tools(), list_commands(),
list_providers(), list_views(), list_queries(), list_observers(),
list_hooks(), tool_definition_status(name) (visible/invisible/unknown),
tool_owner(name) (admitting plugin id or None), tool_definition(name),
query(name, arguments), trace() for the calling session's span projection.
"""

_EVAL_TEXT = """The eval tool runs one Python cell per call in the session's persistent
namespace, inside a generation-owned worker process. Cells share globals
across calls within the namespace_key; JSON-serializable globals persist in
plugin state across calls and generations, other values are volatile.

Inside a cell, tool(name, arguments) invokes another governed tool through
the same admission pipeline (honoring the cell's tool_allowlist when set).
Use that to inspect or drive the system: e.g.
tool("read", {"path": "docs://services"}) reads these pages, and
tool("read", {"path": "tool://<name>"}) reads one tool's full documentation.
"""


def _bounded_catalog_lines(header: Sequence[str], items: Iterable[str], *, truncated_note: str) -> str:
    lines = list(header)
    total = 0
    for line in items:
        total += len(line.encode("utf-8")) + 1
        if total > MAX_RESOURCE_PAGE_BYTES:
            lines.append(truncated_note)
            break
        lines.append(line)
    return "\n".join(lines)


def _docs_tools_page(services: ResourceReaderServices) -> str:
    def items() -> Iterator[str]:
        for definition in services.list_tools():
            description = definition.description.splitlines()[0][:120] if definition.description else ""
            effects = ", ".join(sorted(effect.value for effect in definition.effects))
            owner = services.tool_owner(definition.name)
            owner_label = f" (owner: {owner})" if owner is not None else ""
            yield f"- {definition.name}{owner_label} — {description} [{effects}]"

    return _bounded_catalog_lines(["# Admitted tools visible to this session", ""], items(), truncated_note="- (truncated: more tools exist)")


def _docs_commands_page(services: ResourceReaderServices) -> str:
    def items() -> Iterator[str]:
        for descriptor in services.list_commands():
            usage = command_usage(descriptor) if descriptor.entry is not None else "(no slash entry)"
            description = descriptor.description.splitlines()[0] if descriptor.description else ""
            yield f"- {descriptor.name} (owner: {descriptor.owner}) — {usage} — {description}"

    return _bounded_catalog_lines(["# Admitted commands", ""], items(), truncated_note="- (truncated: more commands exist)")


def _docs_resources_page(services: ResourceReaderServices) -> str:
    def items() -> Iterator[str]:
        for caps in services.resource_capabilities():
            flags = (
                f"enumerable={str(caps.enumerable).lower()} searchable={str(caps.searchable).lower()} "
                f"line_paging={str(caps.line_paging).lower()} byte_paging={str(caps.byte_paging).lower()}"
            )
            inventory = f" inventory: {caps.inventory_uri}" if caps.inventory_uri is not None else ""
            yield f"- {caps.scheme}:// — {caps.detail} [{flags}]{inventory}"

    rendered = _bounded_catalog_lines(
        ["# Admitted resource schemes (declared capabilities)", ""],
        items(),
        truncated_note="- (truncated: more schemes exist)",
    )
    return rendered + "\n\nSchemes without a capabilities declaration are omitted from this list."


def _docs_config_page(services: ResourceReaderServices) -> str:
    summary = services.config_summary()
    lines = [
        "# Effective execution configuration (this revision)",
        "",
        f"model: {summary.model if summary.model is not None else '(none configured)'}",
        f"reasoning_effort: {summary.reasoning_effort if summary.reasoning_effort is not None else '(default)'}",
        f"approval_mode: {summary.approval_mode}",
        f"read_only: {str(summary.read_only).lower()}",
        f"max_root_children: {summary.max_root_children}",
        "",
        f"## Admitted plugins ({len(summary.plugins)})",
        "",
    ]
    lines.extend(f"- {plugin.id} ({plugin.root})" for plugin in summary.plugins)
    lines.extend(
        (
            "",
            "Values come from voidcode.toml through admission; edit the file and reload to change them.",
            "Provider credentials and product-layer settings (sandbox, TUI) are not execution",
            "configuration and are never rendered here; use `auth check` for credential readiness.",
        )
    )
    return "\n".join(lines)


def _docs_services_page() -> str:
    import inspect

    from voidcode.sdk import services as sdk_services

    protocol_names = (
        "HistoryServices",
        "ToolServices",
        "ArtifactServices",
        "BudgetServices",
        "StateServices",
        "ChildServices",
        "ScheduledWorkServices",
        "ProcessServices",
        "SuspendServices",
    )
    blocks: list[str] = ["# PluginServices surface (live protocol introspection)", ""]
    for protocol_name in protocol_names:
        protocol = getattr(sdk_services, protocol_name, None)
        if protocol is None:
            continue
        lines = [f"## {protocol_name}"]
        for name in sorted(member for member in dir(protocol) if not member.startswith("_")):
            member = getattr(protocol, name)
            if not callable(member):
                continue
            doc = inspect.getdoc(member) or ""
            first = doc.splitlines()[0] if doc else ""
            lines.append(f"- {name}: {first}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def read_docs_page(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    """Serve the distilled SDK reference: static pages plus live catalog listings."""
    del caller
    _reject_byte_args(request, scheme_label="docs://")
    if request.offset != 1:
        raise ValueError("offset is not supported for docs:// URIs")
    if request.limit is not None:
        raise ValueError("limit is not supported for docs:// URIs")
    page = request.uri[len("docs://") :].strip().strip("/")
    if page in ("", "index"):
        content = _DOCS_INDEX_TEXT
        page_name = "index"
    elif page == "tools":
        content = _docs_tools_page(services)
        page_name = page
    elif page == "commands":
        content = _docs_commands_page(services)
        page_name = page
    elif page == "resources":
        content = _docs_resources_page(services)
        page_name = page
    elif page == "config":
        content = _docs_config_page(services)
        page_name = page
    elif page == "services":
        content = _docs_services_page()
        page_name = page
    elif page == "plugin-authoring":
        content = _PLUGIN_AUTHORING_TEXT
        page_name = page
    elif page == "eval":
        content = _EVAL_TEXT
        page_name = page
    else:
        return None
    return ResourcePage(
        output=format_resource_text(f"Read docs page {page_name}.", raw_content=content),
        body={"path": request.uri, "type": DOCS_BODY_TYPE, "page": page_name, "raw_content": content},
    )


def _docs_pages(services: ResourceReaderServices) -> tuple[tuple[str, str], ...]:
    return (
        ("index", _DOCS_INDEX_TEXT),
        ("tools", _docs_tools_page(services)),
        ("commands", _docs_commands_page(services)),
        ("resources", _docs_resources_page(services)),
        ("config", _docs_config_page(services)),
        ("services", _docs_services_page()),
        ("plugin-authoring", _PLUGIN_AUTHORING_TEXT),
        ("eval", _EVAL_TEXT),
    )


def enumerate_docs_resources(request: ResourceEnumRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceEnumPage | None:
    del caller
    suffix = request.uri[len("docs://") :].strip().strip("/")
    pages = _docs_pages(services)
    if suffix:
        if suffix not in {name for name, _text in pages}:
            return None
        pages = tuple(page for page in pages if page[0] == suffix)
    return _bounded_enum_page(request, tuple(ResourceEnumEntry(f"docs://{name}", name) for name, _text in pages))


def search_docs_resource(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    expression = _search_expression(request)
    suffix = request.uri[len("docs://") :].strip().strip("/")
    pages = _docs_pages(services)
    if suffix:
        pages = tuple(page for page in pages if page[0] == suffix)
        if not pages:
            return None

    def page_matches() -> Iterator[ResourceSearchMatch]:
        for name, text in pages:
            uri = f"docs://{name}"
            for line_number, line in enumerate(text.splitlines(), start=1):
                raise_if_cancelled(caller)
                if expression.search(line):
                    yield ResourceSearchMatch(uri, line, line=line_number)

    return _bounded_search_page(request, page_matches())


def create_resource_readers() -> tuple[ResourceReader, ...]:
    """The default resource namespaces the files plugin serves."""
    return (
        ResourceReader(
            "tool",
            read_tool_documentation,
            capabilities=ResourceSchemeCaps(
                scheme="tool",
                enumerable=True,
                searchable=True,
                line_paging=False,
                byte_paging=False,
                inventory_uri="tool://",
                detail=(
                    "Per-tool documentation pages: enumerate the admitted catalog and search "
                    "tool names/descriptions (or one tool's rendered documentation)."
                ),
            ),
            enumerate=enumerate_tool_resources,
            search=search_tool_resource,
        ),
        ResourceReader(
            "docs",
            read_docs_page,
            capabilities=ResourceSchemeCaps(
                scheme="docs",
                enumerable=True,
                searchable=True,
                line_paging=False,
                byte_paging=False,
                inventory_uri="docs://",
                detail="SDK reference pages: enumerate the page set and search page text.",
            ),
            enumerate=enumerate_docs_resources,
            search=search_docs_resource,
        ),
        ResourceReader(
            scheme="artifact",
            handler=read_artifact_resource,
            capabilities=ResourceSchemeCaps(
                scheme="artifact",
                enumerable=False,
                searchable=True,
                line_paging=True,
                byte_paging=True,
                detail="Content-addressed text artifacts support search and line/byte paging.",
            ),
            search=search_artifact_resource,
        ),
        ResourceReader("transcript", read_transcript_resource),
    )
