"""Strict bounded conversion and validation for MCP prompts."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from typing import TYPE_CHECKING

from voidcode.sdk.json_values import json_wire_object

from ._validation import MAX_PROMPT_ARGUMENTS, descriptor_fields, mime_type, optional_text, prompt_argument_name, resource_uri
from .types import (
    McpPromptArgumentDescriptor,
    McpPromptDescriptor,
    McpPromptMessage,
    McpPromptResult,
)

if TYPE_CHECKING:
    from mcp.types import GetPromptResult

MAX_PROMPT_MESSAGES = 1024
MAX_PROMPT_CONTENT_BYTES = 50 * 1024 * 1024
MAX_PROMPT_RESULT_DESCRIPTION_CHARS = 64 * 1024


def _argument_descriptor(raw: object) -> McpPromptArgumentDescriptor:
    if not isinstance(raw, Mapping):
        raise ValueError("MCP prompt argument must be an object")
    required = raw.get("required")
    if required is not None and type(required) is not bool:
        raise ValueError("MCP prompt argument required must be a boolean or None")
    return McpPromptArgumentDescriptor(
        name=prompt_argument_name(raw.get("name")),
        title=optional_text(raw.get("title"), field="prompt argument title", limit=2048),
        description=optional_text(raw.get("description"), field="prompt argument description", limit=8192),
        required=required,
    )


def prompt_descriptor(*, server_name: str, raw: object) -> McpPromptDescriptor:
    """Parse live and stored prompt metadata with the same limits as invocation."""
    if not isinstance(raw, Mapping):
        raise ValueError("MCP prompt descriptor must be a JSON object")
    raw_arguments = raw.get("arguments")
    arguments = None
    if raw_arguments is not None:
        if not isinstance(raw_arguments, list):
            raise ValueError("MCP prompt arguments metadata must be an array or None")
        if len(raw_arguments) > MAX_PROMPT_ARGUMENTS:
            raise ValueError(f"MCP prompt declares more than {MAX_PROMPT_ARGUMENTS} arguments")
        arguments = tuple(_argument_descriptor(item) for item in raw_arguments)
        if len({argument.name for argument in arguments}) != len(arguments):
            raise ValueError("MCP prompt declares a duplicate argument name")
    return McpPromptDescriptor(server_name=server_name, arguments=arguments, **descriptor_fields(raw, "prompt"))


def validate_prompt_call(descriptor: McpPromptDescriptor, arguments: dict[str, str]) -> None:
    declared = {argument.name: argument for argument in descriptor.arguments or ()}
    unknown = set(arguments) - set(declared)
    if unknown:
        raise ValueError(f"MCP prompt {descriptor.name!r} does not declare argument(s): {', '.join(sorted(unknown))}")
    missing = [name for name, argument in declared.items() if argument.required is True and name not in arguments]
    if missing:
        raise ValueError(f"MCP prompt {descriptor.name!r} requires argument(s): {', '.join(sorted(missing))}")


def _decoded_blob_size(encoded: object, *, index: int) -> int:
    if not isinstance(encoded, str):
        raise ValueError(f"MCP prompt content {index} blob must be base64 text")
    if len(encoded) > 4 * ((MAX_PROMPT_CONTENT_BYTES + 2) // 3):
        raise ValueError(f"MCP prompt content {index} blob exceeds {MAX_PROMPT_CONTENT_BYTES} bytes")
    try:
        return len(base64.b64decode(encoded, validate=True))
    except binascii.Error as exc:
        raise ValueError(f"MCP prompt content {index} blob is not valid base64") from exc


def _content_size(content: Mapping[str, object], *, index: int) -> int:
    kind = content.get("type")
    if kind == "text":
        text = content.get("text")
        if not isinstance(text, str):
            raise ValueError(f"MCP prompt content {index} text must be a string")
        return len(text.encode("utf-8"))
    if kind in {"image", "audio"}:
        normalized = mime_type(content.get("mimeType"), required=True)
        assert normalized is not None
        return _decoded_blob_size(content.get("data"), index=index)
    if kind == "resource":
        resource = content.get("resource")
        if not isinstance(resource, Mapping):
            raise ValueError(f"MCP prompt content {index} embedded resource must be an object")
        resource_uri(resource.get("uri"))
        normalized = mime_type(resource.get("mimeType"), required=False)
        if "text" in resource:
            text = resource.get("text")
            if not isinstance(text, str):
                raise ValueError(f"MCP prompt content {index} resource text must be a string")
            return len(text.encode("utf-8"))
        if "blob" in resource:
            return _decoded_blob_size(resource.get("blob"), index=index)
        raise ValueError(f"MCP prompt content {index} embedded resource has no text or blob")
    if kind == "resource_link":
        resource_uri(content.get("uri"))
        return len(json.dumps(json_wire_object(content), ensure_ascii=False, sort_keys=True).encode("utf-8"))
    raise ValueError(f"MCP prompt content {index} has unsupported type {kind!r}")


def prompt_result(result: GetPromptResult) -> McpPromptResult:
    if getattr(result, "result_type", "complete") != "complete":
        raise ValueError("MCP prompts/get returned an unsupported input-required result")
    description = result.description
    if description is not None:
        if not isinstance(description, str):
            raise ValueError("MCP prompt result description must be text or None")
        if len(description) > MAX_PROMPT_RESULT_DESCRIPTION_CHARS:
            raise ValueError(f"MCP prompt result description exceeds {MAX_PROMPT_RESULT_DESCRIPTION_CHARS} characters")
    raw_messages = result.messages
    if not isinstance(raw_messages, list | tuple):
        raise ValueError("MCP prompt result messages must be an array")
    if len(raw_messages) > MAX_PROMPT_MESSAGES:
        raise ValueError(f"MCP prompt result returned more than {MAX_PROMPT_MESSAGES} messages")
    messages: list[McpPromptMessage] = []
    total_bytes = 0
    for index, message in enumerate(raw_messages):
        role = getattr(message, "role", None)
        if role not in {"user", "assistant"}:
            raise ValueError(f"MCP prompt message {index} role must be user or assistant")
        raw_content = getattr(message, "content", None)
        if not hasattr(raw_content, "model_dump"):
            raise ValueError(f"MCP prompt message {index} content must be a typed content block")
        content = raw_content.model_dump(mode="json", by_alias=True, exclude_none=True)
        if not isinstance(content, Mapping):
            raise ValueError(f"MCP prompt message {index} content must be a JSON object")
        total_bytes += _content_size(content, index=index)
        if total_bytes > MAX_PROMPT_CONTENT_BYTES:
            raise ValueError(f"MCP prompt result contents exceed {MAX_PROMPT_CONTENT_BYTES} aggregate bytes")
        messages.append(McpPromptMessage(role=role, content=content))
    meta = result.meta
    if meta is None:
        meta = {}
    if not isinstance(meta, Mapping):
        raise ValueError("MCP prompt result _meta must be a JSON object")
    return McpPromptResult(description=description, messages=tuple(messages), meta=meta)
