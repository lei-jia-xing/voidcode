"""Strict bounded conversion from MCP SDK resource values to plugin-owned types."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping

from mcp.types import BlobResourceContents, ReadResourceResult, Resource, ResourceTemplate, TextResourceContents

from voidcode.sdk.json_values import json_wire_object, own_json_object

from ._validation import mime_type, resource_uri
from .types import (
    McpBlobResourceContents,
    McpResourceDescriptor,
    McpResourceReadResult,
    McpResourceTemplateDescriptor,
    McpTextResourceContents,
)

MAX_DISCOVERY_RESOURCES = 10_000
MAX_RESOURCE_METADATA_BYTES = 4 * 1024 * 1024
MAX_RESOURCE_CONTENTS = 1024
MAX_RESOURCE_CONTENT_BYTES = 50 * 1024 * 1024
MAX_RESOURCE_CURSOR_CHARS = 4096
MAX_RESOURCE_NAME_CHARS = 1024
MAX_RESOURCE_TITLE_CHARS = 2048
MAX_RESOURCE_DESCRIPTION_CHARS = 8192


def _bounded_text(value: object, *, field: str, limit: int, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise ValueError(f"MCP resource {field} must be {'non-empty text' if required else 'text or None'}")
    if len(value) > limit:
        raise ValueError(f"MCP resource {field} exceeds {limit} characters")
    return value


def resource_descriptor(*, server_name: str, resource: Resource) -> McpResourceDescriptor:
    raw = resource.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(raw, Mapping):
        raise ValueError("MCP resource descriptor must be a JSON object")
    uri = resource_uri(raw.get("uri"))
    name = _bounded_text(raw.get("name"), field="name", limit=MAX_RESOURCE_NAME_CHARS, required=True)
    title = _bounded_text(raw.get("title"), field="title", limit=MAX_RESOURCE_TITLE_CHARS)
    description = _bounded_text(raw.get("description"), field="description", limit=MAX_RESOURCE_DESCRIPTION_CHARS)
    normalized_mime = mime_type(raw.get("mimeType"), required=False)
    size = raw.get("size")
    if size is not None and (type(size) is not int or size < 0):
        raise ValueError("MCP resource size must be a non-negative integer or None")
    icons = raw.get("icons", [])
    if not isinstance(icons, list) or any(not isinstance(icon, Mapping) for icon in icons):
        raise ValueError("MCP resource icons must be JSON objects")
    annotations = raw.get("annotations", {})
    meta = raw.get("_meta", {})
    if not isinstance(annotations, Mapping) or not isinstance(meta, Mapping):
        raise ValueError("MCP resource annotations and _meta must be JSON objects")
    assert name is not None
    return McpResourceDescriptor(
        server_name=server_name,
        uri=uri,
        name=name,
        title=title,
        description=description,
        mime_type=normalized_mime,
        size=size,
        icons=tuple(own_json_object(icon) for icon in icons),
        annotations=own_json_object(annotations),
        meta=own_json_object(meta),
    )


def resource_template_descriptor(*, server_name: str, template: ResourceTemplate) -> McpResourceTemplateDescriptor:
    raw = template.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(raw, Mapping):
        raise ValueError("MCP resource template descriptor must be a JSON object")
    uri_template = resource_uri(raw.get("uriTemplate"))
    name = _bounded_text(raw.get("name"), field="name", limit=MAX_RESOURCE_NAME_CHARS, required=True)
    title = _bounded_text(raw.get("title"), field="title", limit=MAX_RESOURCE_TITLE_CHARS)
    description = _bounded_text(raw.get("description"), field="description", limit=MAX_RESOURCE_DESCRIPTION_CHARS)
    normalized_mime = mime_type(raw.get("mimeType"), required=False)
    icons = raw.get("icons", [])
    if not isinstance(icons, list) or any(not isinstance(icon, Mapping) for icon in icons):
        raise ValueError("MCP resource template icons must be JSON objects")
    annotations = raw.get("annotations", {})
    meta = raw.get("_meta", {})
    if not isinstance(annotations, Mapping) or not isinstance(meta, Mapping):
        raise ValueError("MCP resource template annotations and _meta must be JSON objects")
    assert name is not None
    return McpResourceTemplateDescriptor(
        server_name=server_name,
        uri_template=uri_template,
        name=name,
        title=title,
        description=description,
        mime_type=normalized_mime,
        icons=tuple(own_json_object(icon) for icon in icons),
        annotations=own_json_object(annotations),
        meta=own_json_object(meta),
    )


def descriptor_payload_bytes(payload: Mapping[str, object]) -> int:
    return len(json.dumps(json_wire_object(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def resource_read_result(result: ReadResourceResult) -> McpResourceReadResult:
    if getattr(result, "result_type", "complete") != "complete":
        raise ValueError("MCP resource read returned an unsupported input-required result")
    raw_contents = getattr(result, "contents", None)
    if not isinstance(raw_contents, list | tuple):
        raise ValueError("MCP resource read contents must be an array")
    if len(raw_contents) > MAX_RESOURCE_CONTENTS:
        raise ValueError(f"MCP resource read returned more than {MAX_RESOURCE_CONTENTS} content items")
    contents: list[McpTextResourceContents | McpBlobResourceContents] = []
    total_bytes = 0
    for index, item in enumerate(raw_contents):
        uri = resource_uri(getattr(item, "uri", None))
        normalized_mime = mime_type(getattr(item, "mime_type", None), required=False)
        meta = getattr(item, "meta", None)
        if meta is None:
            meta = {}
        if not isinstance(meta, Mapping):
            raise ValueError(f"MCP resource content {index} _meta must be a JSON object")
        owned_meta = own_json_object(meta)
        if isinstance(item, TextResourceContents):
            text = item.text
            total_bytes += len(text.encode("utf-8"))
            contents.append(McpTextResourceContents(uri=uri, text=text, mime_type=normalized_mime, meta=owned_meta))
        elif isinstance(item, BlobResourceContents):
            encoded = item.blob
            if not isinstance(encoded, str):
                raise ValueError(f"MCP resource content {index} blob must be base64 text")
            if len(encoded) > 4 * ((MAX_RESOURCE_CONTENT_BYTES + 2) // 3):
                raise ValueError(f"MCP resource content {index} blob exceeds {MAX_RESOURCE_CONTENT_BYTES} bytes")
            try:
                data = base64.b64decode(encoded, validate=True)
            except binascii.Error as exc:
                raise ValueError(f"MCP resource content {index} blob is not valid base64") from exc
            total_bytes += len(data)
            contents.append(McpBlobResourceContents(uri=uri, blob=data, mime_type=normalized_mime, meta=owned_meta))
        else:
            raise ValueError(f"MCP resource content {index} has an unsupported type")
        if total_bytes > MAX_RESOURCE_CONTENT_BYTES:
            raise ValueError(f"MCP resource read contents exceed {MAX_RESOURCE_CONTENT_BYTES} aggregate bytes")
    return McpResourceReadResult(contents=tuple(contents))
