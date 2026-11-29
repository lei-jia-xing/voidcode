"""Bounded MCP content projection and media safety checks."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping

from voidcode.capabilities.images import MAX_RASTER_BYTES, validate_raster_stream
from voidcode.sdk.services import ArtifactReference, ArtifactServices
from voidcode.sdk.tools import RASTER_IMAGE_MIMES, TextPart
from voidcode.sdk.views import MAX_VIEW_DATA_BYTES

from ._validation import mime_type as _mime_type
from .types import McpResourceDescriptor, McpTextResourceContents

_MAX_MCP_BINARY_BYTES = 50 * 1024 * 1024
_RESOURCE_LIST_PREVIEW_BYTES = 32 * 1024
_RESOURCE_TEXT_PREVIEW_BYTES = 16 * 1024
_MAX_RESOURCE_PREVIEWS = 100


def _utf8_preview(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _single_line(value: str | None, limit: int = 160) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split())
    if not normalized:
        return None
    return normalized if len(normalized) <= limit else normalized[: limit - 1] + "…"


def _resource_list_preview(resources: tuple[McpResourceDescriptor, ...]) -> tuple[str, bool]:
    lines: list[str] = []
    used = 0
    shown = 0
    for resource in resources:
        if shown >= _MAX_RESOURCE_PREVIEWS:
            break
        fields = [resource.uri]
        name = _single_line(resource.title) or _single_line(resource.name)
        if name:
            fields.append(f"name={name!r}")
        mime_type = _single_line(resource.mime_type, 256)
        if mime_type:
            fields.append(f"MIME={mime_type}")
        if resource.size is not None:
            fields.append(f"size={resource.size}")
        line = "- " + " | ".join(fields)
        encoded = line.encode("utf-8")
        if lines and used + len(encoded) + 1 > _RESOURCE_LIST_PREVIEW_BYTES:
            break
        lines.append(line)
        used += len(encoded) + 1
        shown += 1
    if not resources:
        return "[no resources]", False
    truncated = shown < len(resources)
    if truncated:
        lines.append(f"[showing {shown}/{len(resources)} resources; read the full result artifact for the complete list]")
    return "\n".join(lines), truncated


def _text_resource_part(
    item: McpTextResourceContents,
    *,
    index: int,
    services: ArtifactServices,
) -> tuple[TextPart, ArtifactReference | None]:
    header = f"[MCP text resource {index}: {item.uri}"
    if item.mime_type:
        header += f", MIME {item.mime_type}"
    header += "]"
    raw = item.text.encode("utf-8")
    if len(header.encode("utf-8")) + 1 + len(raw) <= MAX_VIEW_DATA_BYTES:
        return TextPart(f"{header}\n{item.text}"), None
    reference = services.spill_artifact(item.text, media_type="text/plain; charset=utf-8")
    preview = _utf8_preview(item.text, _RESOURCE_TEXT_PREVIEW_BYTES)
    return TextPart(f"{header}\n{preview}", reference=reference), reference


def _decode_base64(encoded: object, *, index: int) -> bytes:
    if not isinstance(encoded, str):
        raise ValueError(f"MCP content item {index} has invalid base64 data")
    if len(encoded) > 4 * ((_MAX_MCP_BINARY_BYTES + 2) // 3):
        raise ValueError(f"embedded content exceeds {_MAX_MCP_BINARY_BYTES} bytes")
    try:
        data = base64.b64decode(encoded, validate=True)
    except binascii.Error as exc:
        raise ValueError(f"MCP content item {index} has invalid base64 data") from exc
    if len(data) > _MAX_MCP_BINARY_BYTES:
        raise ValueError(f"embedded content exceeds {_MAX_MCP_BINARY_BYTES} bytes")
    return data


def _media_item(
    item: Mapping[str, object],
    *,
    index: int,
    services: ArtifactServices,
) -> tuple[ArtifactReference | None, str]:
    """Decode one embedded image/audio/resource item; returns (artifact, description)."""
    kind = item.get("type")
    if kind is None and ("text" in item or "blob" in item):
        kind = "resource"
    if not isinstance(kind, str) or kind not in {"image", "audio", "resource"}:
        raise ValueError(f"unsupported MCP media type {kind!r} at item {index}")
    mime_type = _mime_type(item.get("mimeType"), required=kind in {"image", "audio"})
    uri = item.get("uri")
    if uri is not None and (not isinstance(uri, str) or not uri):
        raise ValueError(f"MCP resource item {index} has an invalid URI")
    if kind == "resource" and not isinstance(uri, str):
        raise ValueError(f"MCP resource item {index} has no URI")
    description = f"[MCP {kind} item {index}"
    if mime_type is not None:
        description += f", MIME {mime_type}"
    if isinstance(uri, str):
        description += f", URI {uri}"

    text = item.get("text")
    if kind == "resource" and text is not None:
        if not isinstance(text, str):
            raise ValueError("resource text payload is invalid")
        return None, description + f"]\n{text}"

    encoded = item.get("blob") if kind == "resource" else item.get("data")
    data = _decode_base64(encoded, index=index)
    reference, description = _spill_media_bytes(
        data,
        mime_type=mime_type or "application/octet-stream",
        kind=kind,
        index=index,
        uri=uri if isinstance(uri, str) else None,
        services=services,
    )
    return reference, description


def _spill_media_bytes(
    data: bytes,
    *,
    mime_type: str,
    kind: str,
    index: int,
    uri: str | None,
    services: ArtifactServices,
) -> tuple[ArtifactReference, str]:
    if len(data) > _MAX_MCP_BINARY_BYTES:
        raise ValueError(f"embedded content exceeds {_MAX_MCP_BINARY_BYTES} bytes")
    normalized_mime = _mime_type(mime_type, required=True)
    assert normalized_mime is not None
    description = f"[MCP {kind} item {index}, MIME {normalized_mime}"
    if uri is not None:
        description += f", URI {uri}"
    if normalized_mime == "image/svg+xml":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("embedded SVG is not valid UTF-8") from exc
    elif normalized_mime in RASTER_IMAGE_MIMES:
        if kind == "resource":
            if len(data) > MAX_RASTER_BYTES:
                raise ValueError(f"embedded image size {len(data)} exceeds {MAX_RASTER_BYTES} bytes")
            normalized_mime, _width, _height = validate_raster_stream(data, expected_mime=normalized_mime)
        else:
            signature_matches = (
                (normalized_mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
                or (normalized_mime in {"image/jpeg", "image/jpg"} and data.startswith(b"\xff\xd8\xff"))
                or (normalized_mime == "image/gif" and data.startswith((b"GIF87a", b"GIF89a")))
                or (normalized_mime == "image/webp" and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            )
            if not signature_matches:
                raise ValueError(f"embedded image MIME {normalized_mime!r} does not match its bytes")
    elif kind == "image":
        raise ValueError(f"embedded image MIME {normalized_mime!r} is not supported raster media")
    elif kind == "audio" or normalized_mime.startswith("audio/"):
        if not normalized_mime.startswith("audio/"):
            raise ValueError(f"embedded audio MIME {normalized_mime!r} is not audio")
        if normalized_mime in {"audio/wav", "audio/x-wav"} and not (data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WAVE"):
            raise ValueError("embedded audio MIME declares WAV but bytes do not have a WAV signature")
    reference = services.spill_artifact(data, media_type=normalized_mime)
    return reference, description + f"; {len(data)} embedded bytes saved as output artifact]"


def _render_resource_reference(item: Mapping[str, object], *, index: int) -> str:
    uri = item.get("uri")
    if not isinstance(uri, str) or not uri:
        raise ValueError(f"MCP resource link {index} has no URI")
    fields = [f"URI={uri!r}"]
    for key in ("title", "name", "description"):
        value = item.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"MCP resource link {index} has invalid {key}")
            fields.append(f"{key}={value!r}")
    mime_type = _mime_type(item.get("mimeType"), required=False)
    if mime_type is not None:
        fields.append(f"MIME={mime_type!r}")
    text = item.get("text")
    if text is not None and not isinstance(text, str):
        raise ValueError(f"MCP resource link {index} has invalid text")
    reference = f"[MCP resource reference {index}: {', '.join(fields)}; remote resources are not fetched]"
    return reference + (f"\n{text}" if isinstance(text, str) and text else "")
