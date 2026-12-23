"""Bounded file reads and typed resource URIs."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from typing import ClassVar, final

from pydantic import Field, field_validator

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import MAX_RESOURCE_PAGE_BYTES, ResourceReadRequest
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    EmptyOutput,
    OpaqueToolBody,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from ._read_io import (
    _read_failure,
    _render_file,
    _resolve_read_path,
)
from ._read_paging import (
    _LINE_TRUNCATION_SUFFIX,
    _MAX_RETAINED_LINE_BYTES,
    _READ_CHUNK_BYTES,
    BINARY_SNIFF_BYTES,
    DEFAULT_READ_LIMIT,
    MAX_LINE_LENGTH,
    MAX_PAGE_CONTENT_BYTES,
    ArtifactStreamSink,
    ReadLine,
    ReadResultBody,
    _ReadCancelled,
    _ReadOutcome,
    _with_line_numbers,
)
from ._resource_access import resource_page
from .paths import parse_local_relative, validate_non_empty

__all__ = [
    "BINARY_SNIFF_BYTES",
    "DEFAULT_READ_LIMIT",
    "MAX_LINE_LENGTH",
    "MAX_PAGE_CONTENT_BYTES",
    "ReadArgs",
    "ReadLine",
    "ReadResultBody",
    "ReadTool",
    "_LINE_TRUNCATION_SUFFIX",
    "_MAX_RETAINED_LINE_BYTES",
    "_READ_CHUNK_BYTES",
]


class ReadArgs(Arguments):
    path: str = Field(description="File path or a resource URI.")
    offset: int | None = Field(
        default=None,
        ge=1,
        description="1-based starting text line.",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        le=2000,
        description="Maximum text lines to return.",
    )
    tail: int | None = Field(
        default=None,
        ge=1,
        le=2000,
        description="Read the last N text lines of a regular file; mutually exclusive with offset, limit, byte_offset, and byte_limit.",
    )
    byte_offset: int | None = Field(
        default=None, ge=0, description="Zero-based UTF-8 byte offset for continuing a long resource line; use the returned next_byte_offset."
    )
    byte_limit: int | None = Field(
        default=None, ge=4, le=MAX_RESOURCE_PAGE_BYTES, description="Maximum UTF-8 bytes in a resource page; requires byte_offset."
    )
    line_numbers: bool = Field(
        default=False,
        description="Prefix lines with 1-based line numbers (omit prefixes when copying into edit oldString).",
    )

    _path_non_empty = field_validator("path", mode="after")(validate_non_empty)


def _read_success(outcome: _ReadOutcome) -> ToolSuccess[ReadResultBody | OpaqueToolBody]:
    output = outcome.output
    if isinstance(output, (TextOutput, EmptyOutput)):
        output = replace(output, presentation="")
    return ToolSuccess("read", output=output, body=outcome.body, coverage=outcome.coverage)


@final
class ReadTool(PydanticTool[ReadArgs]):
    """Read a regular file or a resource URI."""

    args_model = ReadArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="read",
        icon=Icon(glyph="⛁"),
        description=(
            "Read a file, local://<path>, or resource URI (info://, tool://, and enabled plugin schemes such as "
            "skill://, agent://, proc://, artifact://). Whole-file reads report sha256."
        ),
        manual=(
            "Regular files and session local://<path> files:\n"
            "- Whole-file pages report sha256; partial pages omit it.\n"
            "- Page with offset (1-based line) + limit, or read the end with tail.\n"
            "\n"
            "Resource URIs:\n"
            "- Start with info:// for runtime help, tool:// for visible tools, and local:// to list session scratch files.\n"
            "- For long lines in resource pages, continue with byte_offset and byte_limit."
        ),
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
        reads_resources=True,
    )

    @expected_failures
    def invoke_args(self, args: ReadArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(self.definition.name, error="read cancelled", execution=CONFIRMED_CANCELLED_STOP)

        try:
            local_rel = parse_local_relative(args.path)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"read could not resolve the target path {args.path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid file path or local:// URI.",
                details={"path": args.path},
            )

        if args.byte_limit is not None and args.byte_offset is None:
            raise_tool_diagnostic(
                message="byte_limit requires byte_offset",
                error_kind="tool_input_mismatch",
                reason="byte_limit_without_byte_offset",
                retry_guidance="Retry with both byte_offset and byte_limit, or omit both.",
            )

        if args.tail is not None:
            if args.offset is not None or args.limit is not None or args.byte_offset is not None or args.byte_limit is not None:
                raise_tool_diagnostic(
                    message="tail cannot be combined with offset, limit, byte_offset, or byte_limit",
                    error_kind="tool_input_mismatch",
                    reason="tail_with_page_arguments",
                    retry_guidance="Retry with tail alone, or use offset/limit without tail.",
                )
            if "://" in args.path and local_rel is None:
                raise_tool_diagnostic(
                    message="tail only supports regular file paths",
                    error_kind="tool_input_mismatch",
                    reason="tail_uri",
                    retry_guidance="Retry with a regular file path, or omit tail for resource URIs.",
                    details={"path": args.path},
                )

        if local_rel is not None:
            local_root = services.session_local_dir(create=False)
            is_local_dir = local_rel == ""
            if not is_local_dir and local_root is not None:
                resolved_root = local_root.resolve()
                resolved_target = (resolved_root / local_rel).resolve(strict=False)
                is_local_dir = resolved_target.is_relative_to(resolved_root) and resolved_target.is_dir()
            if is_local_dir:
                local_rel = None
            else:
                return self.read_workspace_file(args, context=context, artifacts=services, local_root=local_root)

        if "://" in args.path:
            if args.line_numbers:
                message = "line_numbers only supports regular file paths"
                return ToolFailure(
                    self.definition.name,
                    error=message,
                    output=TextOutput(message),
                    diagnostics=ToolDiagnostics(
                        kind="tool_input_mismatch",
                        summary=message,
                        details={"reason": "line_numbers_uri", "path": args.path},
                        guidance="Retry with a regular file path, or omit line_numbers for resource URIs.",
                    ),
                )
            page = resource_page(
                "read",
                args.path,
                context,
                lambda: services.read_resource(
                    ResourceReadRequest(
                        uri=args.path,
                        offset=args.offset or 1,
                        limit=args.limit,
                        byte_offset=args.byte_offset,
                        byte_limit=args.byte_limit,
                    )
                ),
            )
            if isinstance(page, ToolFailure):
                return page
            return _read_success(_ReadOutcome(output=page.output, body=OpaqueToolBody(dict(page.body))))
        return self.read_workspace_file(args, context=context, artifacts=services)

    @expected_failures
    def read_workspace_file(
        self,
        args: ReadArgs,
        *,
        context: ToolContext,
        artifacts: ArtifactStreamSink,
        local_root: Path | None = None,
    ) -> ToolResult:
        """Read one workspace or ``local://`` regular file page without requiring resource services."""
        if args.byte_offset is not None or args.byte_limit is not None:
            raise_tool_diagnostic(
                message="byte_offset and byte_limit require a resource URI",
                error_kind="tool_input_mismatch",
                reason="byte_arguments_require_resource_uri",
                retry_guidance="Retry with a resource URI, or omit byte_offset and byte_limit for a text file page.",
            )
        workspace = context.require_workspace()
        candidate, relative_path = _resolve_read_path(workspace, args.path, local_root=local_root)
        offset = args.offset or 1
        limit = args.limit or DEFAULT_READ_LIMIT

        if not candidate.exists():
            guidance = (
                "Retry with an existing local:// file path, or read local:// to list session scratch files."
                if local_root is not None
                else "Retry with an existing file path."
            )
            raise_tool_diagnostic(
                message=f"read target does not exist: {args.path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance=guidance,
                details={"path": args.path},
            )
        if not candidate.is_file():
            raise_tool_diagnostic(
                message=f"read only supports regular files: {args.path}",
                error_kind="tool_input_mismatch",
                reason="not_a_regular_file",
                retry_guidance="Retry with a regular file path.",
                details={"path": args.path},
            )
        try:
            outcome = _render_file(
                candidate,
                relative_path=relative_path,
                offset=offset,
                limit=limit,
                tail=args.tail,
                services=artifacts,
                context=context,
            )
        except _ReadCancelled, CancelledError:
            return ToolFailure(self.definition.name, error="read cancelled", execution=CONFIRMED_CANCELLED_STOP)
        except OSError as exc:
            _read_failure(self.definition.name, relative_path, exc)
        if isinstance(outcome, ToolFailure):
            return outcome
        if args.line_numbers:
            outcome = _with_line_numbers(outcome, relative_path=relative_path)
        return _read_success(outcome)
