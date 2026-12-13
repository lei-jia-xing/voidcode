"""Regular-file, binary, raster, and hash-only readers backing ``ReadTool``."""

from __future__ import annotations

import hashlib
import mimetypes
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from typing import NoReturn

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    RASTER_IMAGE_MIMES,
    AttachmentOutput,
    OpaqueToolBody,
    OutputBounds,
    TextOutput,
    ToolFailure,
    sniff_raster_image_mime,
)

from ..images import ImageSafetyError, check_raster_file_size, validate_raster_stream
from ..tool_errors import raise_tool_diagnostic
from ._read_paging import (
    _READ_CHUNK_BYTES,
    BINARY_SNIFF_BYTES,
    ArtifactStreamSink,
    ReadHashBody,
    _assemble_page_outcome,
    _PageBuilder,
    _raise_recovery_changed,
    _RawLineSplitter,
    _ReadCancelled,
    _ReadOutcome,
    _scan_full_page,
    _scan_normal_page,
    _spill_verified,
)
from .paths import resolve_target_path


def _resolve_read_path(workspace: Path, raw_path: str, *, local_root: Path | None = None) -> tuple[Path, str]:
    try:
        candidate, display, _ = resolve_target_path(
            workspace,
            raw_path,
            local_root=local_root,
            allow_outside_workspace=local_root is None,
        )
        return candidate, display
    except ValueError as exc:
        raise_tool_diagnostic(
            message=f"read could not resolve the target path {raw_path!r}: {exc}",
            error_kind="tool_input_mismatch",
            reason="invalid_path",
            retry_guidance="Retry with a valid file path or resource URI.",
            details={"path": raw_path},
        )


def _read_failure(tool_name: str, path: str, exc: OSError) -> NoReturn:
    """A typed failure for filesystem or artifact I/O the read could not complete."""
    raise_tool_diagnostic(
        message=f"{tool_name} failed while reading {path}: {exc}",
        error_kind="tool_environment_error",
        reason="resource_read_failed",
        retry_guidance="Retry the read; if the failure persists, check the file's permissions and the artifact store.",
        details={"path": path},
    )


def _invalid_image(relative_path: str, detail: str, *, details: dict[str, object] | None = None) -> NoReturn:
    """Refuse a file that declares or proves a raster type but cannot be one."""
    raise_tool_diagnostic(
        message=f"read cannot use {relative_path} as a raster image: {detail}",
        error_kind="tool_input_mismatch",
        reason="invalid_image",
        retry_guidance=(
            "Retry with a valid, non-empty PNG, JPEG, GIF, or WebP file within safety limits whose extension and magic bytes agree, "
            "or remove the misleading raster extension so the file is read as text or binary."
        ),
        details={"path": relative_path, **(details or {})},
    )


def _is_binary_content(path: Path, sample: bytes) -> bool:
    suffix = path.suffix.lower()
    if suffix in {
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".exe",
        ".dll",
        ".so",
        ".class",
        ".jar",
        ".war",
        ".7z",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".bin",
        ".dat",
        ".obj",
        ".o",
        ".a",
        ".lib",
        ".wasm",
        ".pyc",
        ".pyo",
    }:
        return True

    if not sample:
        return False
    if b"\x00" in sample:
        return True

    non_printable = 0
    for byte in sample:
        # ESC is excluded: ANSI-coloured logs are text, not binaries.
        if byte < 9 or (byte > 13 and byte < 32 and byte != 0x1B):
            non_printable += 1
    return non_printable / len(sample) > 0.3


def _read_text_page(
    candidate: Path,
    *,
    relative_path: str,
    offset: int,
    limit: int,
    services: ArtifactStreamSink,
    context: ToolContext,
) -> _ReadOutcome | ToolFailure:
    try:
        with candidate.open("rb") as source:
            page, eof, needs_full_pass, content_hash, expected_prefix = _scan_normal_page(source, offset=offset, limit=limit, context=context)
        if needs_full_pass:
            with candidate.open("rb") as source:
                page, digest, bytes_read = _scan_full_page(source, offset=offset, limit=limit, context=context)
            if page.clipped and expected_prefix is not None and page.captured_prefix() != expected_prefix:
                _raise_recovery_changed(relative_path)
            artifact = (
                _spill_verified(
                    candidate,
                    expected_digest=digest,
                    expected_bytes=bytes_read,
                    services=services,
                    relative_path=relative_path,
                    context=context,
                )
                if page.clipped
                else None
            )
            return _assemble_page_outcome(
                page,
                line_count=page.total_lines,
                content_hash=None,
                recovery_reference=artifact,
                relative_path=relative_path,
                offset=offset,
                limit=limit,
            )
    except _ReadCancelled:
        return ToolFailure("read", error="read cancelled", execution=CONFIRMED_CANCELLED_STOP)

    if eof and page.total_lines < offset and not (page.total_lines == 0 and offset == 1):
        raise_tool_diagnostic(
            message=f"Offset {offset} is out of range for this file ({page.total_lines} lines)",
            error_kind="tool_input_mismatch",
            reason="offset_out_of_range",
            retry_guidance="Retry from offset 1 or a line within the file.",
            details={"offset": offset, "line_count": page.total_lines},
        )
    return _assemble_page_outcome(
        page,
        line_count=page.total_lines if eof else None,
        content_hash=content_hash,
        recovery_reference=None,
        relative_path=relative_path,
        offset=offset,
        limit=limit,
    )


def _hash_regular_file(candidate: Path, *, relative_path: str, context: ToolContext) -> _ReadOutcome | ToolFailure:
    digest = hashlib.sha256()
    size = 0
    with candidate.open("rb") as source:
        while True:
            if context.abort_signal is not None and context.abort_signal.cancelled:
                return ToolFailure("read", error="read cancelled", execution=CONFIRMED_CANCELLED_STOP)
            chunk = source.read(DEFAULT_BUFFER_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    content_hash = digest.hexdigest()
    return _ReadOutcome(
        output=TextOutput(f"SHA-256 content hash for {relative_path}: {content_hash}\nByte size: {size} bytes"),
        body=ReadHashBody(path=relative_path, sha256=content_hash, bytes=size),
    )


def _count_text_lines(candidate: Path, *, context: ToolContext) -> int:
    splitter = _RawLineSplitter()
    total_lines = 0
    with candidate.open("rb") as source:
        while True:
            if context.abort_signal is not None and context.abort_signal.cancelled:
                raise _ReadCancelled
            chunk = source.read(_READ_CHUNK_BYTES)
            eof = not chunk
            total_lines += len(splitter.feed(chunk, eof=eof))
            if eof:
                break
    return total_lines


def _render_file(
    candidate: Path,
    *,
    relative_path: str,
    offset: int,
    limit: int,
    tail: int | None = None,
    services: ArtifactStreamSink,
    context: ToolContext,
) -> _ReadOutcome | ToolFailure:
    mime, _ = mimetypes.guess_type(candidate.name)
    declared_mime = "image/jpeg" if mime == "image/jpg" else mime
    is_svg = candidate.suffix.lower() == ".svg" or declared_mime == "image/svg+xml"
    declared_raster = not is_svg and declared_mime in RASTER_IMAGE_MIMES

    with candidate.open("rb") as source:
        sample = source.read(BINARY_SNIFF_BYTES)
        source.seek(0)
        sniffed_mime = sniff_raster_image_mime(sample)
        attachment = False
        if declared_raster:
            if not sample:
                _invalid_image(relative_path, "file is empty", details={"declared": declared_mime})
            if sniffed_mime is None:
                _invalid_image(relative_path, "bytes do not carry a supported raster signature", details={"declared": declared_mime})
            if sniffed_mime != declared_mime:
                _invalid_image(
                    relative_path,
                    f"declared {declared_mime} but bytes are {sniffed_mime}",
                    details={"declared": declared_mime, "detected": sniffed_mime},
                )
            attachment = True
            effective_mime = sniffed_mime
        elif sniffed_mime is not None:
            attachment = True
            effective_mime = sniffed_mime
        else:
            effective_mime = mime or "application/octet-stream"

        if attachment:
            try:
                check_raster_file_size(source)
                source.seek(0)
                validate_raster_stream(source, expected_mime=effective_mime, verify=True)
            except ImageSafetyError as exc:
                _invalid_image(relative_path, str(exc), details={"detected": effective_mime})
            source.seek(0)

        if attachment or (not is_svg and _is_binary_content(candidate, sample)):
            artifact = services.spill_artifact_stream(iter(lambda: source.read(DEFAULT_BUFFER_SIZE), b""), media_type=effective_mime)
            uri = artifact.uri
            bounds = OutputBounds(reference=artifact, source=relative_path)
            body: dict[str, object] = {
                "path": relative_path,
                "type": "attachment" if attachment else "binary",
                "artifact": artifact.as_payload(),
            }
            if attachment:
                message = "Image read successfully"
                return _ReadOutcome(output=AttachmentOutput(effective_mime, None, presentation=message, bounds=bounds), body=OpaqueToolBody(body))
            presentation = (
                f"Binary file {relative_path} ({effective_mime}, {artifact.bytes} bytes, sha256:{artifact.sha256}). "
                f'Read full content with read(path="{uri}").'
            )
            return _ReadOutcome(output=TextOutput(presentation, bounds=bounds), body=OpaqueToolBody(body))

    if tail is not None:
        total_lines = _count_text_lines(candidate, context=context)
        offset = max(1, total_lines - tail + 1)
        limit = tail
    return _read_text_page(candidate, relative_path=relative_path, offset=offset, limit=limit, services=services, context=context)


__all__ = [
    "_PageBuilder",
    "_count_text_lines",
    "_hash_regular_file",
    "_invalid_image",
    "_is_binary_content",
    "_read_failure",
    "_read_text_page",
    "_render_file",
    "_resolve_read_path",
]
