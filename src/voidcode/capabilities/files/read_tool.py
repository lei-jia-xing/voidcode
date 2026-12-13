"""Bounded file reads and typed resource URIs."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from typing import ClassVar, final

from pydantic import Field, field_validator

from voidcode.capabilities.resource_pages import MAX_RESOURCE_PAGE_BYTES
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceReadRequest
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    EmptyOutput,
    OpaqueToolBody,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from ._read_io import (
    _hash_regular_file,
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
    ReadHashBody,
    ReadLine,
    ReadResultBody,
    _ReadCancelled,
    _ReadOutcome,
)
from ._resource_access import resource_page
from .paths import parse_local_relative, validate_non_empty

__all__ = [
    "BINARY_SNIFF_BYTES",
    "DEFAULT_READ_LIMIT",
    "MAX_LINE_LENGTH",
    "MAX_PAGE_CONTENT_BYTES",
    "ReadArgs",
    "ReadHashBody",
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
        description="Read the last N text lines of a regular file; mutually exclusive with offset, limit, byte_offset, byte_limit, and hash_only.",
    )
    byte_offset: int | None = Field(
        default=None, ge=0, description="Zero-based UTF-8 byte offset for continuing a long resource line; use the returned next_byte_offset."
    )
    byte_limit: int | None = Field(
        default=None, ge=4, le=MAX_RESOURCE_PAGE_BYTES, description="Maximum UTF-8 bytes in a resource page; requires byte_offset."
    )
    hash_only: bool = Field(
        default=False,
        description="Stream the whole regular file and return only its SHA-256 and byte size; mutually exclusive with page arguments.",
    )

    _path_non_empty = field_validator("path", mode="after")(validate_non_empty)


def _read_success(outcome: _ReadOutcome) -> ToolSuccess[ReadResultBody | ReadHashBody | OpaqueToolBody]:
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
        description="Read a file, local://<path>, or resource URI (info://, tool://). Whole-file reads report sha256.",
        manual=(
            "Regular files and session local://<path> files:\n"
            "- Whole-file pages report sha256; partial pages omit it.\n"
            "- Use hash_only=true to stream a file and return only sha256 + bytes (useful before edit/write).\n"
            "- Page with offset (1-based line) + limit, or read the end with tail.\n"
            "\n"
            "Resource URIs:\n"
            "- Start with info:// for runtime help, tool:// for visible tools, and local:// to list session scratch files.\n"
            "- For long lines in resource pages, continue with byte_offset and byte_limit."
        ),
        input_schema=ReadArgs.model_json_schema(),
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
        if args.hash_only:
            local_root = services.session_local_dir(create=False) if local_rel else None
            return self._invoke_hash_only(args, context=context, local_root=local_root)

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
            if "://" in args.path and not local_rel:
                raise_tool_diagnostic(
                    message="tail only supports regular file paths",
                    error_kind="tool_input_mismatch",
                    reason="tail_uri",
                    retry_guidance="Retry with a regular file path, or omit tail for resource URIs.",
                    details={"path": args.path},
                )

        if local_rel:
            local_root = services.session_local_dir(create=False)
            return self.read_workspace_file(args, context=context, artifacts=services, local_root=local_root)

        if "://" in args.path:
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
            raise_tool_diagnostic(
                message=f"read target does not exist: {args.path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing file path.",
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
        return outcome if isinstance(outcome, ToolFailure) else _read_success(outcome)

    def _invoke_hash_only(self, args: ReadArgs, *, context: ToolContext, local_root: Path | None = None) -> ToolResult:
        if args.offset is not None or args.limit is not None or args.tail is not None or args.byte_offset is not None or args.byte_limit is not None:
            raise_tool_diagnostic(
                message="hash_only cannot be combined with offset, limit, tail, byte_offset, or byte_limit",
                error_kind="tool_input_mismatch",
                reason="hash_only_with_page_arguments",
                retry_guidance="Retry with hash_only alone, or omit hash_only to page the file.",
            )
        if "://" in args.path and local_root is None:
            raise_tool_diagnostic(
                message="hash_only only supports regular file paths",
                error_kind="tool_input_mismatch",
                reason="hash_only_uri",
                retry_guidance="Retry with a regular file path; URI resources use their own readers.",
                details={"path": args.path},
            )
        workspace = context.require_workspace()
        candidate, relative_path = _resolve_read_path(workspace, args.path, local_root=local_root)
        if not candidate.exists():
            raise_tool_diagnostic(
                message=f"read target does not exist: {args.path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing file path.",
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
            outcome = _hash_regular_file(candidate, relative_path=relative_path, context=context)
        except _ReadCancelled, CancelledError:
            return ToolFailure(self.definition.name, error="read cancelled", execution=CONFIRMED_CANCELLED_STOP)
        except OSError as exc:
            _read_failure(self.definition.name, relative_path, exc)
        return outcome if isinstance(outcome, ToolFailure) else _read_success(outcome)
