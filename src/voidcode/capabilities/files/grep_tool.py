from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import ClassVar

from pydantic import Field, field_validator

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import MAX_RESOURCE_PAGE_ITEMS, ResourceSearchRequest
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    OutputBounds,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from ._resource_access import resource_page
from .gitignore import GitIgnoreMatcher
from .paths import (
    LOCAL_URI_PREFIX,
    MAX_RESULT_LIMIT,
    full_match_path,
    has_hidden_component,
    is_default_ignored,
    parse_local_relative,
    resolve_target_path,
    validate_glob_patterns,
    validate_non_empty,
)

MAX_MATCHES = 200
_MAX_LINE_CHARS = 64 * 1024


class GrepArgs(Arguments):
    pattern: str = Field(description="Text to search for; treated literally unless regex=true.")
    path: str | None = Field(
        default=None,
        description="File, directory, or searchable resource URI; defaults to workspace root ('.').",
    )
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

    _non_empty = field_validator("pattern", mode="after")(validate_non_empty)
    _glob_patterns = field_validator("include", "exclude", mode="after")(validate_glob_patterns)

    @field_validator("path", mode="after")
    @classmethod
    def _validate_path(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("path must not be empty")
        return value

    @property
    def target_path(self) -> str:
        return "." if self.path is None else self.path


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
    skipped_long_lines: int = 0
    next_offset: int | None = None
    partial_reason: str | None = None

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
        if self.skipped_long_lines:
            payload["skipped_long_lines"] = self.skipped_long_lines
        if self.next_offset is not None:
            payload["next_offset"] = self.next_offset
        if self.partial_reason is not None:
            payload["partial_reason"] = self.partial_reason
        return payload


class _LineTooLongError(Exception):
    def __init__(self, path: str, line: int) -> None:
        super().__init__(f"line {line} in {path} exceeds {_MAX_LINE_CHARS} characters")
        self.path = path
        self.line = line


class GrepTool(PydanticTool[GrepArgs]):
    args_model = GrepArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="grep",
        icon=Icon(glyph="⌕"),
        description="Search workspace files or URIs (info://, tool://). Literal unless regex=true.",
        manual=(
            "- Pass path as a file, directory (default '.'), or searchable URI (info://, tool://, artifact://<sha256>).\n"
            "- Set regex=true for regular expressions, ignore_case=true for case-insensitive search, context for surrounding file lines.\n"
            "- Standard ignored directories (.git, node_modules, tmp, logs, ...) are skipped unless named explicitly in path.\n"
            "- Pass a hit's URI and line offset or byte_offset directly to read; use offset=next_offset to page results."
        ),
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
        args: GrepArgs,
        invocation: ToolContext,
    ) -> Iterator[GrepResultMatch]:
        context = args.context
        before: deque[tuple[int, str]] = deque(maxlen=context)
        signal = invocation.abort_signal
        literal = args.pattern if not (args.regex or args.ignore_case or context) else None

        def lines() -> Iterator[tuple[int, str]]:
            if signal is not None and signal.cancelled:
                return
            with path.open("r", encoding="utf-8", newline="") as stream:
                line_number = 0
                while raw_line := stream.readline(_MAX_LINE_CHARS + 1):
                    line_number += 1
                    if signal is not None and signal.cancelled:
                        return
                    if len(raw_line) > _MAX_LINE_CHARS:
                        raise _LineTooLongError(relative_path, line_number)
                    if literal is not None and literal not in raw_line:
                        continue
                    yield line_number, raw_line.rstrip("\r\n")

        remaining = lines()
        following = deque(islice(remaining, context + 1))
        while following:
            if signal is not None and signal.cancelled:
                return
            current = following.popleft()
            if pattern.search(current[1]) is not None:
                yield GrepResultMatch(
                    relative_path,
                    current[0],
                    current[1],
                    tuple(match.start() + 1 for match in pattern.finditer(current[1])),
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
            execution=CONFIRMED_CANCELLED_STOP,
        )

    @staticmethod
    def _success(
        args: GrepArgs,
        *,
        path_display: str,
        matches: list[GrepResultMatch],
        truncated: bool,
        next_offset: int | None = None,
        partial_reason: str | None = None,
        skipped_undecodable: int = 0,
        skipped_long_lines: int = 0,
    ) -> ToolSuccess[GrepResultBody]:
        total_occurrences = sum(len(match.columns) for match in matches)
        if "://" in args.target_path:
            rendered_lines = []
            for match in matches:
                address = match.file
                if match.byte_offset is not None:
                    address += f" byte_offset={match.byte_offset}"
                elif match.line is not None:
                    address += f" offset={match.line}"
                rendered_lines.append(f"{address}  {match.text}")
        else:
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
        if next_offset is not None:
            summary += f"\nContinue with offset={next_offset}."
        if partial_reason:
            summary += f"\n{partial_reason}"
        elif truncated and next_offset is None and "://" in args.target_path:
            summary += "\nThe resource search covered only part of the scope. Read the scope for details or narrow the path."
        if rendered_lines:
            summary += "\n" + "\n".join(rendered_lines)
        if skipped_undecodable:
            summary += f"\nSkipped {skipped_undecodable} file(s) that are not UTF-8 text."
        if skipped_long_lines:
            summary += f"\nSkipped {skipped_long_lines} file(s) containing lines longer than {_MAX_LINE_CHARS} characters."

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
            skipped_long_lines=skipped_long_lines,
            next_offset=next_offset,
            partial_reason=partial_reason,
        )
        file_count = len({match.file for match in matches})
        presentation = f"{total_occurrences} match(es) in {file_count} file(s)" if total_occurrences else "No matches found."
        if truncated:
            presentation += f" {partial_reason}" if partial_reason else " (truncated)"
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
        services: PluginServices,
        pattern: re.Pattern[str],
    ) -> ToolResult:
        target = args.target_path
        if args.context or args.include is not None or args.exclude is not None or not args.include_hidden or args.respect_gitignore:
            raise_tool_diagnostic(
                message="grep resource searches do not support file context or filesystem filters",
                error_kind="tool_input_mismatch",
                reason="resource_search_arguments_unsupported",
                retry_guidance="Retry with only pattern, regex, ignore_case, offset, and limit for a resource URI.",
                details={"uri": target},
            )
        page = resource_page(
            "grep",
            target,
            context,
            lambda: services.search_resource(
                ResourceSearchRequest(
                    uri=target,
                    pattern=args.pattern,
                    regex=args.regex,
                    ignore_case=args.ignore_case,
                    offset=args.offset,
                    limit=min(args.limit, MAX_RESOURCE_PAGE_ITEMS),
                )
            ),
        )
        if isinstance(page, ToolFailure):
            return page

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
            path_display=target,
            matches=matches,
            truncated=page.truncated or page.next_offset is not None,
            next_offset=page.next_offset,
            partial_reason=page.partial_reason,
        )

    @expected_failures
    def invoke_args(
        self,
        args: GrepArgs,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        try:
            local_rel = parse_local_relative(args.target_path)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"grep could not resolve the target path {args.target_path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid file or directory path.",
                details={"path": args.target_path},
            )
        if local_rel is not None:
            try:
                local_root = services.session_local_dir(create=False)
            except (OSError, ValueError) as exc:
                raise_tool_diagnostic(
                    message=f"grep could not access local:// storage: {exc}",
                    error_kind="tool_input_mismatch",
                    reason="invalid_path",
                    retry_guidance="Retry with a valid local:// path.",
                    details={"path": args.target_path},
                )
            return self.search_workspace_files(args, context=context, local_root=local_root)
        if "://" in args.target_path:
            return self._search_resource(args, context=context, services=services, pattern=self._compile_pattern(args))
        return self.search_workspace_files(args, context=context)

    @expected_failures
    def search_workspace_files(
        self,
        args: GrepArgs,
        *,
        context: ToolContext,
        local_root: Path | None = None,
    ) -> ToolResult:
        """Search workspace or ``local://`` regular files without requiring resource services."""
        workspace = context.require_workspace()
        workspace_root = workspace.resolve()
        target_path = args.target_path
        resolved_local = local_root.resolve() if local_root is not None else None
        try:
            candidate, relative_path, is_local = resolve_target_path(
                workspace,
                target_path,
                local_root=resolved_local,
                allow_empty_local=True,
            )
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"grep could not resolve the target path {target_path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid file or directory path.",
                details={"path": target_path},
            )
        is_external = (not is_local) and (not candidate.is_relative_to(workspace_root))

        if not candidate.exists():
            if is_local and parse_local_relative(target_path) == "":
                self._compile_pattern(args)
                return self._success(args, path_display=LOCAL_URI_PREFIX, matches=[], truncated=False, next_offset=None)
            raise_tool_diagnostic(
                message=f"grep target does not exist: {target_path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing file or directory path.",
                details={"path": target_path},
            )

        if is_local and resolved_local is not None:
            effective_root = resolved_local
            gitignore = None
        else:
            effective_root = candidate if is_external and candidate.is_dir() else workspace_root
            gitignore = GitIgnoreMatcher.load(effective_root) if args.respect_gitignore else None
        pattern = self._compile_pattern(args)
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
        skipped_long_lines = 0
        files_scanned = 0
        first_long_line: _LineTooLongError | None = None
        is_directory_search = candidate.is_dir()
        try:
            for target in targets:
                files_scanned += 1
                if is_local and resolved_local is not None:
                    file_display = f"{LOCAL_URI_PREFIX}{target.relative_to(resolved_local).as_posix()}"
                elif is_external:
                    file_display = str(target.resolve())
                else:
                    file_display = target.relative_to(workspace_root).as_posix()
                try:
                    for match in self._iter_matches(target, relative_path=file_display, pattern=pattern, args=args, invocation=context):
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
                except _LineTooLongError as exc:
                    if is_directory_search:
                        skipped_long_lines += 1
                        if first_long_line is None:
                            first_long_line = exc
                        continue
                    raise_tool_diagnostic(
                        message=(f"grep line {exc.line} in {exc.path} exceeds {_MAX_LINE_CHARS} characters; use a bounded file read to inspect it."),
                        error_kind="tool_execution_error",
                        reason="line_too_long",
                        details={"path": exc.path, "line": exc.line},
                    )
                if truncated:
                    break
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"grep search failed: {exc}",
                error_kind="tool_execution_error",
                reason="search_io_error",
                details={"path": target_path},
            )

        if not matches and files_scanned > 0 and skipped_long_lines == files_scanned and first_long_line is not None:
            raise_tool_diagnostic(
                message=(
                    f"grep line {first_long_line.line} in {first_long_line.path} exceeds {_MAX_LINE_CHARS} characters; "
                    "use a bounded file read to inspect it."
                ),
                error_kind="tool_execution_error",
                reason="line_too_long",
                details={"path": first_long_line.path, "line": first_long_line.line},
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
            skipped_long_lines=skipped_long_lines,
        )
