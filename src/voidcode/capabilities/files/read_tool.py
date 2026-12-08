"""Bounded file reads and typed resource URIs."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import replace
from typing import ClassVar, Protocol, final, runtime_checkable

from pydantic import Field, field_validator

from voidcode.capabilities.resource_pages import MAX_RESOURCE_PAGE_BYTES
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceContractError, ResourcePage, ResourceReadRequest, ResourceUnavailable
from voidcode.sdk.tools import (
    ConfirmedStop,
    EmptyOutput,
    OpaqueToolBody,
    PydanticTool,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from ._common import validate_non_empty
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


@runtime_checkable
class _ResourceReadServices(Protocol):
    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None: ...


@final
class ReadTool(PydanticTool[ReadArgs]):
    """Read a regular file or a resource URI."""

    args_model = ReadArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="read",
        icon=Icon(glyph="⛁"),
        description=(
            "Read a file or a resource URI. Whole-file pages report a SHA-256 content hash; partial pages do not. "
            "Use hash_only=true to stream a whole regular file and obtain only its SHA-256 for an edit."
        ),
        input_schema=ReadArgs.model_json_schema(),
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
    )

    def invoke(self, call: ToolCall, *, context: ToolContext, services: ArtifactStreamSink) -> ToolResult:
        parsed = self.parse_call_arguments(call)
        if isinstance(parsed, ToolFailure):
            return parsed
        return self.invoke_args(parsed, context=context, services=services)

    @expected_failures
    def invoke_args(self, args: ReadArgs, *, context: ToolContext, services: ArtifactStreamSink) -> ToolResult:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(self.definition.name, error="read cancelled", execution=ConfirmedStop(cancellation_signalled=True))

        if args.hash_only:
            return self._invoke_hash_only(args, context=context)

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
            if "://" in args.path:
                raise_tool_diagnostic(
                    message="tail only supports regular file paths",
                    error_kind="tool_input_mismatch",
                    reason="tail_uri",
                    retry_guidance="Retry with a regular file path, or omit tail for resource URIs.",
                    details={"path": args.path},
                )

        if "://" in args.path:
            if not isinstance(services, _ResourceReadServices):
                raise RuntimeError("read resource URIs require resource reader services")
            return self._invoke_resource_uri(args, services=services)
        return self.read_workspace_file(args, context=context, artifacts=services)

    @expected_failures
    def read_workspace_file(self, args: ReadArgs, *, context: ToolContext, artifacts: ArtifactStreamSink) -> ToolResult:
        """Read one workspace regular file page without requiring resource services."""
        if args.byte_offset is not None or args.byte_limit is not None:
            raise_tool_diagnostic(
                message="byte_offset and byte_limit require a resource URI",
                error_kind="tool_input_mismatch",
                reason="byte_arguments_require_resource_uri",
                retry_guidance="Retry with a resource URI, or omit byte_offset and byte_limit for a text file page.",
            )
        workspace = context.require_workspace()
        candidate, relative_path = _resolve_read_path(workspace, args.path)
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
            return ToolFailure(self.definition.name, error="read cancelled", execution=ConfirmedStop(cancellation_signalled=True))
        except OSError as exc:
            _read_failure(self.definition.name, relative_path, exc)
        return outcome if isinstance(outcome, ToolFailure) else _read_success(outcome)

    def _invoke_hash_only(self, args: ReadArgs, *, context: ToolContext) -> ToolResult:
        if args.offset is not None or args.limit is not None or args.tail is not None or args.byte_offset is not None or args.byte_limit is not None:
            raise_tool_diagnostic(
                message="hash_only cannot be combined with offset, limit, tail, byte_offset, or byte_limit",
                error_kind="tool_input_mismatch",
                reason="hash_only_with_page_arguments",
                retry_guidance="Retry with hash_only alone, or omit hash_only to page the file.",
            )
        if "://" in args.path:
            raise_tool_diagnostic(
                message="hash_only only supports regular file paths",
                error_kind="tool_input_mismatch",
                reason="hash_only_uri",
                retry_guidance="Retry with a regular file path; URI resources use their own readers.",
                details={"path": args.path},
            )
        workspace = context.require_workspace()
        candidate, relative_path = _resolve_read_path(workspace, args.path)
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
            return ToolFailure(self.definition.name, error="read cancelled", execution=ConfirmedStop(cancellation_signalled=True))
        except OSError as exc:
            _read_failure(self.definition.name, relative_path, exc)
        return outcome if isinstance(outcome, ToolFailure) else _read_success(outcome)

    def _invoke_resource_uri(self, args: ReadArgs, *, services: _ResourceReadServices) -> ToolResult:
        try:
            request = ResourceReadRequest(
                uri=args.path,
                offset=args.offset or 1,
                limit=args.limit,
                byte_offset=args.byte_offset,
                byte_limit=args.byte_limit,
            )
        except ValueError:
            raise_tool_diagnostic(
                message=f"unsupported resource URI: {args.path}",
                error_kind="tool_input_mismatch",
                reason="unsupported_resource_uri",
                retry_guidance="Retry with a supported resource URI.",
                details={"uri": args.path},
            )
        try:
            page = services.read_resource(request)
        except ResourceUnavailable:
            raise_tool_diagnostic(
                message=f"unsupported resource URI: {args.path}",
                error_kind="tool_input_mismatch",
                reason="unsupported_resource_uri",
                retry_guidance="Retry with a supported resource URI.",
                details={"uri": args.path},
            )
        except ResourceContractError as exc:
            raise_tool_diagnostic(
                message=f"read could not use the page returned for {args.path}: {exc}",
                error_kind="tool_execution_error",
                reason="resource_contract_violation",
                retry_guidance="The resource provider violated its SDK contract; fix the provider before retrying.",
                details={"uri": args.path},
            )
        except PermissionError as exc:
            raise_tool_diagnostic(
                message=f"read was denied {args.path}: {exc}",
                error_kind="tool_input_mismatch",
                reason="resource_access_denied",
                retry_guidance="Retry with a resource this session may read (your own session or one of its descendants).",
                details={"uri": args.path},
            )
        except FileNotFoundError as exc:
            raise_tool_diagnostic(
                message=f"read cannot resolve resource URI {args.path}: {exc}",
                error_kind="tool_environment_error",
                reason="target_not_found",
                retry_guidance="Check the resource id; it may have been removed or never stored.",
                details={"uri": args.path},
            )
        except CancelledError:
            return ToolFailure(self.definition.name, error="read cancelled", execution=ConfirmedStop(cancellation_signalled=True))
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"read failed while reading {args.path}: {exc}",
                error_kind="tool_environment_error",
                reason="resource_read_failed",
                retry_guidance="Retry the read; if the failure persists, check the resource backend.",
                details={"uri": args.path},
            )
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"read rejected resource URI {args.path}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_arguments",
                retry_guidance="Retry with the reader's supported arguments: no byte cursors for tool:// or transcript://, and only offset=1 for tool://.",
                details={"uri": args.path},
            )
        if page is None:
            raise_tool_diagnostic(
                message=f"read cannot resolve resource URI {args.path}: no such resource",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Check the resource id or name, then retry.",
                details={"uri": args.path},
            )
        return _read_success(_ReadOutcome(output=page.output, body=OpaqueToolBody(dict(page.body))))
