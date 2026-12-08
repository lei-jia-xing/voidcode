from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import ClassVar, Protocol, runtime_checkable

from pydantic import Field, field_validator

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_ITEMS,
    ResourceContractError,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnavailable,
    ResourceUnsupported,
)
from voidcode.sdk.tools import (
    ConfirmedStop,
    OutputBounds,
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
from ._common import (
    MAX_RESULT_LIMIT,
    full_match_path,
    has_hidden_component,
    is_default_ignored,
    resolve_workspace_path,
    validate_glob_patterns,
    validate_non_empty,
)
from .gitignore import GitIgnoreMatcher

MAX_MATCHES = 200
_MAX_LINE_CHARS = 64 * 1024


class GrepArgs(Arguments):
    pattern: str = Field(description="Text to search for; treated literally unless regex=true.")
    path: str = Field(default=".", description="File, directory, or searchable resource URI; defaults to workspace root.")
    regex: bool = Field(default=False, description="Treat pattern as a regular expression; defaults to false.")
    ignore_case: bool = Field(default=False, description="Match case-insensitively; defaults to false.")
    context: int = Field(default=0, ge=0, le=100, description="Number of surrounding file lines per match; unavailable for resource URIs.")
    include: list[str] | None = Field(
        default=None,
        description="Optional glob filters for workspace files; matches workspace-relative paths (so '*.py' matches at any depth).",
    )
    exclude: list[str] | None = Field(default=None, description="Optional glob filters for workspace files.")
    include_hidden: bool = Field(
        default=True,
        description="Include hidden files and directories (name starts with '.'); defaults to true, matching glob.",
    )
    respect_gitignore: bool = Field(
        default=False,
        description=(
            "Also skip paths matched by the search root's ignore stack: .git/info/exclude, the root "
            ".gitignore, and nested .gitignore files, with deeper files and later rules overriding earlier ones; "
            "defaults to false. Global excludes are not read."
        ),
    )
    offset: int = Field(default=1, ge=1, description="1-based matching-line cursor for result paging; defaults to 1.")
    limit: int = Field(default=MAX_MATCHES, ge=1, le=MAX_RESULT_LIMIT, description="Maximum matching lines to return; defaults to 200.")

    _non_empty = field_validator("pattern", "path", mode="after")(validate_non_empty)
    _glob_patterns = field_validator("include", "exclude", mode="after")(validate_glob_patterns)


@dataclass(frozen=True, slots=True)
class GrepResultMatch:
    file: str
    line: int | None
    text: str
    columns: tuple[int, ...]
    before: tuple[tuple[int, str], ...]
    after: tuple[tuple[int, str], ...]
    byte_offset: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "file": self.file,
            "line": self.line,
            "text": self.text,
            "columns": list(self.columns),
            "before": [{"line": number, "text": text} for number, text in self.before],
            "after": [{"line": number, "text": text} for number, text in self.after],
        }
        if self.byte_offset is not None:
            payload["byte_offset"] = self.byte_offset
        return payload


@dataclass(frozen=True, slots=True)
class GrepResultBody:
    path: str
    pattern: str
    regex: bool
    ignore_case: bool
    context: int
    match_count: int
    truncated: bool
    matches: tuple[GrepResultMatch, ...]
    skipped_undecodable: int = 0
    next_offset: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "path": self.path,
            "pattern": self.pattern,
            "regex": self.regex,
            "ignore_case": self.ignore_case,
            "context": self.context,
            "match_count": self.match_count,
            "truncated": self.truncated,
            "partial": self.truncated,
            "skipped_undecodable": self.skipped_undecodable,
            "matches": [match.as_payload() for match in self.matches],
        }
        if self.next_offset is not None:
            payload["next_offset"] = self.next_offset
        return payload


@runtime_checkable
class _ResourceSearchServices(Protocol):
    def search_resource(self, request: ResourceSearchRequest) -> ResourceSearchPage | None: ...


class GrepTool(PydanticTool[GrepArgs]):
    args_model = GrepArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="grep",
        icon=Icon(glyph="⌕"),
        description=(
            "Search workspace files or resource URIs whose declared reader supports search. Pattern is literal by default; "
            "set regex=true for regular expressions and ignore_case=true for case-insensitive matching. Use offset to "
            "continue a matching-line result page. Filesystem-only context and filters are unavailable for resource URIs."
        ),
        input_schema=GrepArgs.model_json_schema(),
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
    )

    @staticmethod
    def _iter_targets(
        root: Path,
        *,
        project_root: Path,
        context: ToolContext,
        include: list[str] | None,
        exclude: list[str] | None,
        include_hidden: bool = True,
        gitignore: GitIgnoreMatcher | None = None,
    ) -> Iterator[Path]:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return
        include_patterns = include or []
        exclude_patterns = exclude or []

        def filtered(relative: str) -> bool:
            if not include_patterns and not exclude_patterns:
                return True
            if include_patterns and not any(full_match_path(relative, pattern, basename_any_depth=True) for pattern in include_patterns):
                return False
            return not any(full_match_path(relative, pattern, basename_any_depth=True) for pattern in exclude_patterns)

        if root.is_file():
            relative = root.relative_to(project_root).as_posix() if root.is_relative_to(project_root) else root.as_posix()
            if filtered(relative):
                yield root
            return

        def fail_walk(error: OSError) -> None:
            raise error

        for directory, dirnames, filenames in root.walk(top_down=True, on_error=fail_walk):
            if context.abort_signal is not None and context.abort_signal.cancelled:
                return
            directory_relative = directory.relative_to(project_root)
            # Default-ignore names are judged below the requested root, so an explicit
            # ``path`` naming one is honored; gitignore rules stay project-relative.
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not is_default_ignored((directory / name).relative_to(root), is_directory=True)
                and (include_hidden or not has_hidden_component(directory_relative / name))
                and (gitignore is None or not gitignore.is_ignored((directory_relative / name).as_posix(), is_directory=True))
            )
            for name in sorted(filenames):
                if context.abort_signal is not None and context.abort_signal.cancelled:
                    return
                candidate = directory / name
                if not candidate.is_file():
                    continue
                rel_path = candidate.relative_to(project_root)
                rel = rel_path.as_posix()
                if not include_hidden and has_hidden_component(rel_path):
                    continue
                if gitignore is not None and gitignore.is_ignored(rel, is_directory=False):
                    continue
                if not filtered(rel):
                    continue
                yield candidate

    @staticmethod
    def _iter_matches(
        path: Path,
        *,
        relative_path: str,
        pattern: re.Pattern[str],
        context: int,
        invocation: ToolContext,
    ) -> Iterator[GrepResultMatch]:
        before: deque[tuple[int, str]] = deque(maxlen=context)

        def lines() -> Iterator[tuple[int, str]]:
            if invocation.abort_signal is not None and invocation.abort_signal.cancelled:
                return
            with path.open("r", encoding="utf-8", newline="") as stream:
                for line_number, raw_line in enumerate(iter(lambda: stream.readline(_MAX_LINE_CHARS + 1), ""), 1):
                    if invocation.abort_signal is not None and invocation.abort_signal.cancelled:
                        return
                    if len(raw_line) > _MAX_LINE_CHARS:
                        raise_tool_diagnostic(
                            message=(
                                f"grep line {line_number} in {relative_path} exceeds {_MAX_LINE_CHARS} characters; "
                                "use a bounded file read to inspect it."
                            ),
                            error_kind="tool_execution_error",
                            reason="line_too_long",
                            details={"path": relative_path, "line": line_number},
                        )
                    yield line_number, raw_line.rstrip("\r\n")

        remaining = iter(lines())
        following = deque(islice(remaining, context + 1))
        while following:
            if invocation.abort_signal is not None and invocation.abort_signal.cancelled:
                return
            current = following.popleft()
            columns = tuple(match.start() + 1 for match in pattern.finditer(current[1]))
            if columns:
                yield GrepResultMatch(
                    relative_path,
                    current[0],
                    current[1],
                    columns,
                    tuple(before),
                    tuple(following),
                )
            before.append(current)
            try:
                following.append(next(remaining))
            except StopIteration:
                pass

    @staticmethod
    def _compile_pattern(args: GrepArgs) -> re.Pattern[str]:
        try:
            return re.compile(args.pattern if args.regex else re.escape(args.pattern), re.IGNORECASE if args.ignore_case else 0)
        except re.error as exc:
            raise_tool_diagnostic(
                message=(
                    "grep Validation error: pattern: invalid regex pattern "
                    f"({exc.msg}) (received str). "
                    "Please retry with corrected arguments that satisfy the tool schema."
                ),
                error_kind="tool_input_validation",
                reason="invalid_regex",
                retry_guidance="Retry with a valid regex pattern, or set regex=false for a literal search.",
                details={"pattern": args.pattern, "regex_error": exc.msg},
            )

    @staticmethod
    def _cancelled() -> ToolFailure:
        return ToolFailure(
            tool_name="grep",
            error="grep search cancelled",
            output=TextOutput("grep search cancelled", bounds=OutputBounds(partial=True)),
            execution=ConfirmedStop(cancellation_signalled=True),
        )

    @staticmethod
    def _success(
        args: GrepArgs,
        *,
        path_display: str,
        matches: list[GrepResultMatch],
        truncated: bool,
        next_offset: int | None = None,
        skipped_undecodable: int = 0,
    ) -> ToolSuccess[GrepResultBody]:
        total_occurrences = sum(len(match.columns) for match in matches)
        preview_lines: dict[tuple[str, int | None], tuple[str, tuple[int, ...]]] = {}
        for match in matches:
            for line_number, line_text in (*match.before, (match.line, match.text), *match.after):
                columns = match.columns if line_number == match.line else ()
                key = (match.file, line_number)
                if key not in preview_lines or columns:
                    preview_lines[key] = (line_text, columns)
        rendered_lines = [
            f"{file}:{line_number if line_number is not None else '-'}:{','.join(map(str, columns)) or '-'}: {text}"
            for (file, line_number), (text, columns) in preview_lines.items()
        ]
        summary = f"Found {total_occurrences} match(es) for {args.pattern!r} in {path_display}"
        if rendered_lines:
            summary += "\n" + "\n".join(rendered_lines)
        if skipped_undecodable:
            summary += f"\nSkipped {skipped_undecodable} file(s) that are not UTF-8 text."

        body = GrepResultBody(
            path=path_display,
            pattern=args.pattern,
            regex=args.regex,
            ignore_case=args.ignore_case,
            context=args.context,
            match_count=total_occurrences,
            truncated=truncated,
            matches=tuple(matches),
            skipped_undecodable=skipped_undecodable,
            next_offset=next_offset,
        )
        file_count = len({match.file for match in matches})
        presentation = (
            f"{total_occurrences} match(es) in {file_count} file(s)" + (" (truncated)" if truncated else "")
            if total_occurrences
            else "No matches found."
        )
        return ToolSuccess(
            tool_name="grep",
            output=TextOutput(summary, presentation=presentation, bounds=OutputBounds(truncated=truncated, partial=truncated)),
            body=body,
        )

    def _search_resource(
        self,
        args: GrepArgs,
        *,
        context: ToolContext,
        services: _ResourceSearchServices,
        pattern: re.Pattern[str],
    ) -> ToolResult:
        if args.context or args.include is not None or args.exclude is not None or not args.include_hidden or args.respect_gitignore:
            raise_tool_diagnostic(
                message="grep resource searches do not support file context or filesystem filters",
                error_kind="tool_input_mismatch",
                reason="resource_search_arguments_unsupported",
                retry_guidance="Retry with only pattern, regex, ignore_case, offset, and limit for a resource URI.",
                details={"uri": args.path},
            )
        try:
            request = ResourceSearchRequest(
                uri=args.path,
                pattern=args.pattern,
                regex=args.regex,
                ignore_case=args.ignore_case,
                offset=args.offset,
                limit=min(args.limit, MAX_RESOURCE_PAGE_ITEMS),
            )
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"grep rejected resource URI {args.path}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_arguments",
                retry_guidance="Retry with a valid resource URI and search cursor.",
                details={"uri": args.path},
            )
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return self._cancelled()
        try:
            page = services.search_resource(request)
        except ResourceUnavailable:
            raise_tool_diagnostic(
                message=f"grep cannot use resource URI {args.path}: no admitted reader serves its scheme",
                error_kind="tool_input_mismatch",
                reason="unsupported_resource_uri",
                retry_guidance="Retry with a resource URI whose scheme has an admitted reader.",
                details={"uri": args.path},
            )
        except ResourceUnsupported as exc:
            raise_tool_diagnostic(
                message=f"grep cannot search resource URI {args.path}: {exc}",
                error_kind="tool_input_mismatch",
                reason="resource_operation_unsupported",
                retry_guidance="Retry with a URI whose declared reader supports search.",
                details={"uri": args.path},
            )
        except ResourceContractError as exc:
            raise_tool_diagnostic(
                message=f"grep could not use search results for {args.path}: {exc}",
                error_kind="tool_execution_error",
                reason="resource_contract_violation",
                retry_guidance="The resource provider violated its SDK contract; fix the provider before retrying.",
                details={"uri": args.path},
            )
        except PermissionError as exc:
            raise_tool_diagnostic(
                message=f"grep was denied resource URI {args.path}: {exc}",
                error_kind="tool_input_mismatch",
                reason="resource_access_denied",
                retry_guidance="Retry with a resource this session may search.",
                details={"uri": args.path},
            )
        except FileNotFoundError as exc:
            raise_tool_diagnostic(
                message=f"grep cannot resolve resource URI {args.path}: {exc}",
                error_kind="tool_environment_error",
                reason="target_not_found",
                retry_guidance="Check the resource id; it may have been removed or never stored.",
                details={"uri": args.path},
            )
        except CancelledError:
            return self._cancelled()
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"grep failed while searching {args.path}: {exc}",
                error_kind="tool_environment_error",
                reason="resource_search_failed",
                retry_guidance="Retry the search; if the failure persists, check the resource backend.",
                details={"uri": args.path},
            )
        if page is None:
            raise_tool_diagnostic(
                message=f"grep cannot resolve resource URI {args.path}: no such resource",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Check the resource id or name, then retry.",
                details={"uri": args.path},
            )
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return self._cancelled()

        matches = [
            GrepResultMatch(
                file=match.uri,
                line=match.line,
                text=match.text,
                columns=tuple(found.start() + 1 for found in pattern.finditer(match.text)),
                before=(),
                after=(),
                byte_offset=match.byte_offset,
            )
            for match in page.matches
        ]
        return self._success(
            args,
            path_display=args.path,
            matches=matches,
            truncated=page.truncated or page.next_offset is not None,
            next_offset=page.next_offset,
        )

    def invoke(self, call: ToolCall, *, context: ToolContext, services: object | None = None) -> ToolResult:
        parsed = self.parse_call_arguments(call)
        if isinstance(parsed, ToolFailure):
            return parsed
        return self.invoke_args(parsed, context=context, services=services)

    @expected_failures
    def invoke_args(
        self,
        args: GrepArgs,
        *,
        context: ToolContext,
        services: object | None = None,
    ) -> ToolResult:
        if "://" in args.path:
            if not isinstance(services, _ResourceSearchServices):
                raise RuntimeError("grep resource URIs require resource search services")
            return self._search_resource(args, context=context, services=services, pattern=self._compile_pattern(args))
        return self.search_workspace_files(args, context=context)

    @expected_failures
    def search_workspace_files(self, args: GrepArgs, *, context: ToolContext) -> ToolResult:
        """Search workspace regular files without requiring resource services."""
        workspace = context.require_workspace()
        workspace_root = workspace.resolve()
        try:
            candidate, relative_path = resolve_workspace_path(workspace, args.path)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"grep could not resolve the target path {args.path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid file or directory path.",
                details={"path": args.path},
            )
        is_external = not candidate.is_relative_to(workspace_root)

        if not candidate.exists():
            raise_tool_diagnostic(
                message=f"grep target does not exist: {args.path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing file or directory path.",
                details={"path": args.path},
            )

        effective_root = candidate if is_external and candidate.is_dir() else workspace_root
        pattern = self._compile_pattern(args)
        gitignore = GitIgnoreMatcher.load(effective_root) if args.respect_gitignore else None
        targets = self._iter_targets(
            candidate,
            project_root=effective_root,
            context=context,
            include=args.include,
            exclude=args.exclude,
            include_hidden=args.include_hidden,
            gitignore=gitignore,
        )

        matches: list[GrepResultMatch] = []
        truncated = False
        next_offset = None
        result_index = 0
        skipped_undecodable = 0
        try:
            for target in targets:
                file_display = str(target.resolve()) if is_external else target.relative_to(workspace_root).as_posix()
                try:
                    for match in self._iter_matches(target, relative_path=file_display, pattern=pattern, context=args.context, invocation=context):
                        result_index += 1
                        if result_index < args.offset:
                            continue
                        if len(matches) == args.limit:
                            truncated = True
                            next_offset = args.offset + len(matches)
                            break
                        matches.append(match)
                except UnicodeDecodeError:
                    skipped_undecodable += 1
                    continue
                if truncated:
                    break
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"grep search failed: {exc}",
                error_kind="tool_execution_error",
                reason="search_io_error",
                details={"path": args.path},
            )

        if context.abort_signal is not None and context.abort_signal.cancelled:
            return self._cancelled()

        path_display = str(candidate.resolve()) if is_external else relative_path
        return self._success(
            args,
            path_display=path_display,
            matches=matches,
            truncated=truncated,
            next_offset=next_offset,
            skipped_undecodable=skipped_undecodable,
        )
