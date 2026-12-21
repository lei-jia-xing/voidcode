"""Shared validation for untrusted MCP identifiers and content metadata."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal, TypedDict

_MIME_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_MIME_TYPE_PATTERN = re.compile(rf"{_MIME_TOKEN}/{_MIME_TOKEN}\Z")
_MIME_PARAMETER_PATTERN = re.compile(_MIME_TOKEN + r"\s*=\s*(?:" + _MIME_TOKEN + r'|"(?:[^"\\\x00-\x1f\x7f]|\\.)*")\Z')
MAX_RESOURCE_URI_CHARS = 8192
MAX_MIME_CHARS = 4096
MAX_NAME_CHARS = 1024
MAX_PROMPT_ARGUMENTS = 64
MAX_PROMPT_ARGUMENT_NAME_CHARS = 256
MAX_PROMPT_ARGUMENT_VALUE_BYTES = 64 * 1024
MAX_PROMPT_ARGUMENTS_BYTES = 256 * 1024


def mime_type(value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("MCP content MIME type is missing or invalid")
    if len(value) > MAX_MIME_CHARS:
        raise ValueError(f"MCP content MIME type exceeds {MAX_MIME_CHARS} characters")
    parts: list[str] = []
    start = 0
    in_quotes = escaped = False
    for index, character in enumerate(value):
        if escaped:
            escaped = False
        elif in_quotes and character == "\\":
            escaped = True
        elif character == '"':
            in_quotes = not in_quotes
        elif character == ";" and not in_quotes:
            parts.append(value[start:index])
            start = index + 1
    if in_quotes or escaped:
        raise ValueError(f"MCP content MIME type {value!r} is invalid")
    parts.append(value[start:])
    normalized = parts[0].strip()
    if not _MIME_TYPE_PATTERN.fullmatch(normalized) or any(_MIME_PARAMETER_PATTERN.fullmatch(parameter.strip()) is None for parameter in parts[1:]):
        raise ValueError(f"MCP content MIME type {value!r} is invalid")
    return normalized.lower()


def resource_uri(value: object) -> str:
    """Validate an opaque MCP URI without parsing, decoding, or normalizing it."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("MCP resource URI must be a non-empty string")
    if len(value) > MAX_RESOURCE_URI_CHARS:
        raise ValueError(f"MCP resource URI exceeds {MAX_RESOURCE_URI_CHARS} characters")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError("MCP resource URI must not contain control characters")
    return value


def _identifier(value: object, *, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"MCP {field} must be a non-empty string")
    if len(value) > limit:
        raise ValueError(f"MCP {field} exceeds {limit} characters")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError(f"MCP {field} must not contain control characters")
    return value


def prompt_name(value: object) -> str:
    return _identifier(value, field="prompt name", limit=MAX_NAME_CHARS)


def prompt_argument_name(value: object) -> str:
    return _identifier(value, field="prompt argument name", limit=MAX_PROMPT_ARGUMENT_NAME_CHARS)


def optional_text(value: object, *, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"MCP {field} must be text or None")
    if len(value) > limit:
        raise ValueError(f"MCP {field} exceeds {limit} characters")
    return value


class _DescriptorFields(TypedDict):
    name: str
    title: str | None
    description: str | None
    icons: tuple[Mapping[str, object], ...]
    meta: Mapping[str, object]


def descriptor_fields(raw: Mapping[str, object], kind: Literal["prompt", "resource"]) -> _DescriptorFields:
    if kind == "prompt":
        name = prompt_name(raw.get("name"))
    else:
        name = optional_text(raw.get("name"), field="resource name", limit=MAX_NAME_CHARS)
        if not name:
            raise ValueError("MCP resource name must be non-empty text")
    icons = raw.get("icons", [])
    if not isinstance(icons, list) or any(not isinstance(icon, Mapping) for icon in icons):
        raise ValueError(f"MCP {kind} icons must be JSON objects")
    meta = raw.get("_meta", {})
    if not isinstance(meta, Mapping):
        raise ValueError(f"MCP {kind} _meta must be a JSON object")
    return {
        "name": name,
        "title": optional_text(raw.get("title"), field=f"{kind} title", limit=2048),
        "description": optional_text(raw.get("description"), field=f"{kind} description", limit=8192),
        "icons": tuple(icons),
        "meta": meta,
    }


def prompt_arguments(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("MCP prompt arguments must be an object of string values")
    if len(value) > MAX_PROMPT_ARGUMENTS:
        raise ValueError(f"MCP prompt arguments exceed {MAX_PROMPT_ARGUMENTS} entries")
    arguments: dict[str, str] = {}
    total_bytes = 0
    for raw_key, raw_value in value.items():
        key = prompt_argument_name(raw_key)
        if not isinstance(raw_value, str):
            raise ValueError("MCP prompt argument values must be strings")
        size = len(raw_value.encode("utf-8"))
        if size > MAX_PROMPT_ARGUMENT_VALUE_BYTES:
            raise ValueError(f"MCP prompt argument value exceeds {MAX_PROMPT_ARGUMENT_VALUE_BYTES} bytes")
        total_bytes += size
        if total_bytes > MAX_PROMPT_ARGUMENTS_BYTES:
            raise ValueError(f"MCP prompt arguments exceed {MAX_PROMPT_ARGUMENTS_BYTES} aggregate bytes")
        arguments[key] = raw_value
    return arguments
