"""Strict bounded conversion from MCP SDK resource values to plugin-owned types."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping

from mcp.types import BlobResourceContents, ReadResourceResult, Resource, ResourceTemplate, TextResourceContents

from ._validation import descriptor_fields, mime_type, resource_uri
from .types import (
    McpBlobResourceContents,
    McpResourceDescriptor,
    McpResourceReadResult,
    McpResourceTemplateDescriptor,
    McpTextResourceContents,
)

MAX_RESOURCE_CONTENTS = 1024
MAX_RESOURCE_CONTENT_BYTES = 50 * 1024 * 1024


def resource_descriptor(*, server_name: str, resource: Resource) -> McpResourceDescriptor:
    raw = resource.model_dump(mode="json", by_alias=True, exclude_none=True)
    return McpResourceDescriptor(
        server_name=server_name,
        uri=resource_uri(resource.uri),
        mime_type=mime_type(resource.mime_type, required=False),
        size=resource.size,
        annotations=raw.get("annotations", {}),
        **descriptor_fields(raw, "resource"),
    )


def resource_template_descriptor(*, server_name: str, template: ResourceTemplate) -> McpResourceTemplateDescriptor:
    raw = template.model_dump(mode="json", by_alias=True, exclude_none=True)
    return McpResourceTemplateDescriptor(
        server_name=server_name,
        uri_template=resource_uri(template.uri_template),
        mime_type=mime_type(template.mime_type, required=False),
        annotations=raw.get("annotations", {}),
        **descriptor_fields(raw, "resource"),
    )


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
        if isinstance(item, TextResourceContents):
            text = item.text
            total_bytes += len(text.encode("utf-8"))
            contents.append(McpTextResourceContents(uri=uri, text=text, mime_type=normalized_mime, meta=meta))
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
            contents.append(McpBlobResourceContents(uri=uri, blob=data, mime_type=normalized_mime, meta=meta))
        else:
            raise ValueError(f"MCP resource content {index} has an unsupported type")
        if total_bytes > MAX_RESOURCE_CONTENT_BYTES:
            raise ValueError(f"MCP resource read contents exceed {MAX_RESOURCE_CONTENT_BYTES} aggregate bytes")
    return McpResourceReadResult(contents=tuple(contents))
