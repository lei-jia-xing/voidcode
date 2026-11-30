"""Strict bounded conversion and validation for MCP prompts."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping

from mcp.types import GetPromptResult, Prompt, PromptArgument

from voidcode.sdk.json_values import json_wire_object, own_json_object

from ._validation import MAX_PROMPT_ARGUMENTS, MAX_PROMPT_NAME_CHARS, mime_type, prompt_name, resource_uri
from .types import (
    McpPromptArgumentDescriptor,
    McpPromptDescriptor,
    McpPromptMessage,
    McpPromptResult,
)

MAX_DISCOVERY_PROMPTS = 10_000
MAX_PROMPT_METADATA_BYTES = 4 * 1024 * 1024
MAX_PROMPT_MESSAGES = 1024
MAX_PROMPT_CONTENT_BYTES = 50 * 1024 * 1024
MAX_PROMPT_DESCRIPTION_CHARS = 8192
MAX_PROMPT_RESULT_DESCRIPTION_CHARS = 64 * 1024


def _bounded_text(value: object, *, field: str, limit: int, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise ValueError(f"MCP prompt {field} must be {'non-empty ' if required else ''}text or None")
    if len(value) > limit:
        raise ValueError(f"MCP prompt {field} exceeds {limit} characters")
    return value


def _argument_descriptor(argument: PromptArgument) -> McpPromptArgumentDescriptor:
    raw = argument.model_dump(mode="json", by_alias=True, exclude_none=True)
    name = _bounded_text(raw.get("name"), field="argument name", limit=MAX_PROMPT_NAME_CHARS, required=True)
    title = _bounded_text(raw.get("title"), field="argument title", limit=2048)
    description = _bounded_text(raw.get("description"), field="argument description", limit=8192)
    required = raw.get("required")
    if required is not None and type(required) is not bool:
        raise ValueError("MCP prompt argument required must be a boolean or None")
    assert name is not None
    return McpPromptArgumentDescriptor(name=name, title=title, description=description, required=required)


def prompt_descriptor(*, server_name: str, prompt: Prompt) -> McpPromptDescriptor:
    raw = prompt.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(raw, Mapping):
        raise ValueError("MCP prompt descriptor must be a JSON object")
    name = prompt_name(raw.get("name"))
    title = _bounded_text(raw.get("title"), field="title", limit=2048)
    description = _bounded_text(raw.get("description"), field="description", limit=MAX_PROMPT_DESCRIPTION_CHARS)
    raw_arguments = raw.get("arguments")
    arguments: tuple[McpPromptArgumentDescriptor, ...] | None
    if raw_arguments is None:
        arguments = None
    else:
        if not isinstance(raw_arguments, list):
            raise ValueError("MCP prompt arguments metadata must be an array or None")
        converted = tuple(_argument_descriptor(argument) for argument in prompt.arguments or ())
        if len(converted) > MAX_PROMPT_ARGUMENTS:
            raise ValueError(f"MCP prompt declares more than {MAX_PROMPT_ARGUMENTS} arguments")
        if len({argument.name for argument in converted}) != len(converted):
            raise ValueError("MCP prompt declares a duplicate argument name")
        arguments = converted
    icons = raw.get("icons", [])
    if not isinstance(icons, list) or any(not isinstance(icon, Mapping) for icon in icons):
        raise ValueError("MCP prompt icons must be JSON objects")
    meta = raw.get("_meta", {})
    if not isinstance(meta, Mapping):
        raise ValueError("MCP prompt _meta must be a JSON object")
    return McpPromptDescriptor(
        server_name=server_name,
        name=name,
        title=title,
        description=description,
        arguments=arguments,
        icons=tuple(own_json_object(icon) for icon in icons),
        meta=own_json_object(meta),
    )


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
    return McpPromptResult(description=description, messages=tuple(messages), meta=own_json_object(meta))
