from __future__ import annotations

import heapq
import stat
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePath
from typing import ClassVar

from pydantic import Field, ValidationInfo, field_validator

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import MAX_RESOURCE_PAGE_ITEMS, ResourceEnumRequest
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    OutputBounds,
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
from ._resource_access import resource_page
from .gitignore import GitIgnoreMatcher
from .paths import (
    LOCAL_URI_PREFIX,
    MAX_RESULT_LIMIT,
    full_match_path,
    has_hidden_component,
    is_default_ignored,
    parse_local_relative,
    resolve_workspace_path,
)

LIMIT = 100


class GlobArgs(Arguments):
    pattern: str = Field(description="Glob for relative paths or the part of a URI after ://.")
    path: str | None = Field(
        default=None,
        description="Directory or enumerable URI such as tool://. Defaults to the workspace root ('.').",
    )
    include_hidden: bool = Field(
        default=True,
        description="Include hidden files and directories (name starts with '.'); defaults to true, matching grep.",
    )
    respect_gitignore: bool = Field(
        default=False,
        description=(
            "Also skip paths matched by the search root's ignore stack: .git/info/exclude, the root "
            ".gitignore, and nested .gitignore files, with deeper files and later rules overriding earlier ones; "
            "defaults to false. Global excludes are not read."
        ),
    )
    offset: int = Field(default=1, ge=1, description="For URIs, pass the returned next_offset to continue the listing.")
    limit: int = Field(
        default=LIMIT,
        ge=1,
        le=MAX_RESULT_LIMIT,
        description="Maximum files returned or URI candidates inspected before filtering (up to 200 per URI page).",
    )

    @field_validator("pattern", "path")
    @classmethod
    def _non_empty(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError(f"glob {info.field_name} must not be empty")
        if info.field_name == "pattern" and (Path(value).is_absolute() or ".." in Path(value).parts):
            raise ValueError("glob pattern must be relative to the search directory; use path to choose the directory")
        return value


@dataclass(frozen=True, slots=True)
class GlobResultBody:
    pattern: str
    path: str
    count: int
    truncated: bool
    matches: tuple[str, ...]
    search_error: str | None = None
    next_offset: int | None = None
    partial_reason: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "pattern": self.pattern,
            "path": self.path,
            "count": self.count,
            "truncated": self.truncated,
            "matches": list(self.matches),
        }
        if self.next_offset is not None:
            payload["next_offset"] = self.next_offset
        if self.search_error is not None:
            payload["search_error"] = self.search_error
        if self.partial_reason is not None:
            payload["partial_reason"] = self.partial_reason
        return payload


class GlobTool(PydanticTool[GlobArgs]):
    args_model = GlobArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="glob",
        icon=Icon(glyph="❋"),
        description="Find workspace files by glob (newest first) or enumerate URIs such as tool://.",
        manual=(
            "- Pattern is relative to path (default '.').\n"
            "- Default-ignored directories (.git, node_modules, __pycache__, dist, build, target, vendor, .venv, tmp, logs, ...)\n"
            "  are skipped unless entered via explicit path or explicit leading literal segment (e.g. 'logs/*.jsonl').\n"
            "- Hidden files are included by default; set respect_gitignore=true to honor .gitignore.\n"
            "- For URI scopes, follow next_offset even when matches is empty, and pass returned URIs to read."
        ),
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
    )

    @staticmethod
    def _find_files(
        search_dir: Path,
        pattern: str,
        *,
        project_root: Path,
        context: ToolContext,
        include_hidden: bool = True,
        gitignore: GitIgnoreMatcher | None = None,
        limit: int = LIMIT,
    ) -> tuple[list[Path], bool, str | None]:
        """Collect up to ``limit`` matches, newest first, with a deterministic tie-break.

        The limit is applied after ordering, so truncation never depends on walk
        order: the returned page is the newest ``limit`` matches (ties by path).
        """
        selected: list[tuple[float, str, Path]] = []
        matched_count = 0

        def fail_walk(error: OSError) -> None:
            raise error

        # Leading literal directory segments in ``pattern`` (e.g. ``logs/run1.jsonl``
        # or ``build/*.json``) explicitly name that directory, just like passing it as ``path``.
        explicit_prefix: list[str] = []
        for segment in PurePath(pattern).parts[:-1]:
            if any(ch in segment for ch in "*?["):
                break
            explicit_prefix.append(segment)
        explicit_prefix_tuple = tuple(explicit_prefix)

        def default_ignored_for_scan(scanned: PurePath, *, is_directory: bool) -> bool:
            if not explicit_prefix_tuple:
                return is_default_ignored(scanned, is_directory=is_directory)
            parts = scanned.parts
            if is_directory:
                if len(parts) <= len(explicit_prefix_tuple) and explicit_prefix_tuple[: len(parts)] == parts:
                    return False
                if parts[: len(explicit_prefix_tuple)] == explicit_prefix_tuple:
                    remainder = PurePath(*parts[len(explicit_prefix_tuple) :])
                    return is_default_ignored(remainder, is_directory=True)
                return is_default_ignored(scanned, is_directory=True)
            if parts[: len(explicit_prefix_tuple)] == explicit_prefix_tuple:
                remainder = PurePath(*parts[len(explicit_prefix_tuple) :])
                return is_default_ignored(remainder, is_directory=False)
            return is_default_ignored(scanned, is_directory=False)

        def excluded(path: Path, *, is_directory: bool) -> bool:
            relative = path.relative_to(project_root)
            scanned = path.relative_to(search_dir)
            return (
                default_ignored_for_scan(scanned, is_directory=is_directory)
                or (not include_hidden and has_hidden_component(relative))
                or (gitignore is not None and gitignore.is_ignored(relative.as_posix(), is_directory=is_directory))
            )

        class _ReverseStr(str):
            def __lt__(self, other: str) -> bool:
                return str.__gt__(self, other)

            def __gt__(self, other: str) -> bool:
                return str.__lt__(self, other)

            def __le__(self, other: str) -> bool:
                return str.__ge__(self, other)

            def __ge__(self, other: str) -> bool:
                return str.__le__(self, other)

        def consider(match: Path) -> None:
            nonlocal matched_count
            key_path = match.relative_to(search_dir).as_posix()
            try:
                metadata = match.stat()
            except OSError:
                return
            if not stat.S_ISREG(metadata.st_mode):
                return
            matched_count += 1
            entry = (metadata.st_mtime, _ReverseStr(key_path), match)
            if len(selected) < limit:
                heapq.heappush(selected, entry)
            elif entry > selected[0]:
                heapq.heapreplace(selected, entry)

        def collected() -> list[Path]:
            selected.sort(key=lambda item: (-item[0], str(item[1])))
            return [item[2] for item in selected]

        walk_root = search_dir
        raw_parts = pattern.split("/")
        literal_parts: list[str] = []
        for part in raw_parts[:-1]:
            if part in ("", ".", "..") or any(ch in part for ch in "*?[{"):
                break
            literal_parts.append(part)
        if literal_parts:
            narrowed = search_dir.joinpath(*literal_parts)
            if narrowed.is_dir() and not narrowed.is_symlink():
                if excluded(narrowed, is_directory=True):
                    return [], False, None
                walk_root = narrowed
            elif not narrowed.exists():
                return [], False, None

        try:
            if context.abort_signal is not None and context.abort_signal.cancelled:
                return [], False, None
            for directory, dirnames, filenames in walk_root.walk(on_error=fail_walk):
                if context.abort_signal is not None and context.abort_signal.cancelled:
                    return collected(), False, None
                dirnames[:] = sorted(name for name in dirnames if not excluded(directory / name, is_directory=True))
                for name in sorted(filenames):
                    if context.abort_signal is not None and context.abort_signal.cancelled:
                        return collected(), False, None
                    match = directory / name
                    if not full_match_path(match.relative_to(search_dir).as_posix(), pattern) or excluded(match, is_directory=False):
                        continue
                    consider(match)
        except OSError as exc:
            return collected(), matched_count > limit, str(exc)
        return collected(), matched_count > limit, None

    @staticmethod
    def _list_resources(args: GlobArgs, target_path: str, context: ToolContext, services: PluginServices) -> ToolResult:
        if not args.include_hidden or args.respect_gitignore:
            raise_tool_diagnostic(
                message="glob resource listings do not support filesystem filters",
                error_kind="tool_input_mismatch",
                reason="resource_search_arguments_unsupported",
                retry_guidance="Use only path, pattern, offset and limit for a URI.",
                details={"uri": target_path},
            )
        page = resource_page(
            "glob",
            target_path,
            context,
            lambda: services.enumerate_resource(
                ResourceEnumRequest(
                    uri=target_path,
                    pattern=args.pattern,
                    offset=args.offset,
                    limit=min(args.limit, MAX_RESOURCE_PAGE_ITEMS),
                )
            ),
        )
        if isinstance(page, ToolFailure):
            return page
        matches = tuple(entry.uri for entry in page.entries if fnmatchcase(entry.uri.partition("://")[2], args.pattern))
        partial = page.next_offset is not None or page.partial_reason is not None
        body = GlobResultBody(
            pattern=args.pattern,
            path=target_path,
            count=len(matches),
            truncated=partial,
            matches=matches,
            next_offset=page.next_offset,
            partial_reason=page.partial_reason,
        )
        text = "\n".join(matches) or "No matching URIs on this page."
        if page.next_offset is not None:
            text += f"\nContinue with offset={page.next_offset}."
        if page.partial_reason:
            text += f"\n{page.partial_reason}"
        return ToolSuccess("glob", TextOutput(text, bounds=OutputBounds(truncated=partial, partial=partial or args.offset > 1)), body=body)

    def _glob_local(
        self,
        args: GlobArgs,
        target_path: str,
        local_rel: str,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        if args.offset != 1:
            raise_tool_diagnostic(
                message="glob offset requires a resource URI",
                error_kind="tool_input_mismatch",
                reason="invalid_arguments",
                retry_guidance="Narrow the file pattern or increase limit.",
            )
        try:
            local_root = services.session_local_dir(create=False)
        except (OSError, ValueError) as exc:
            raise_tool_diagnostic(
                message=f"glob could not access local:// storage: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid local:// path.",
                details={"path": target_path},
            )
        root = local_root.resolve()
        search_path = root if not local_rel else (root / local_rel).resolve()
        if not search_path.is_relative_to(root):
            raise_tool_diagnostic(
                message=f"glob could not resolve the search path {target_path!r}: Path escapes local:// root",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid directory path.",
                details={"path": target_path},
            )
        if not search_path.exists():
            if not local_rel:
                body = GlobResultBody(
                    pattern=args.pattern,
                    path=LOCAL_URI_PREFIX,
                    count=0,
                    truncated=False,
                    matches=(),
                    search_error=None,
                )
                return ToolSuccess(
                    tool_name=self.definition.name,
                    output=TextOutput("No files found.", presentation="No files found."),
                    body=body,
                )
            raise_tool_diagnostic(
                message=f"glob path does not exist: {target_path}",
                error_kind="tool_input_mismatch",
                reason="search_path_not_found",
                retry_guidance="Retry with an existing directory path.",
                details={"path": target_path},
            )
        if not search_path.is_dir():
            raise_tool_diagnostic(
                message=f"glob path must be a directory: {target_path}",
                error_kind="tool_input_mismatch",
                reason="search_path_not_directory",
                retry_guidance="Retry with a directory path; glob searches directories, not single files.",
                details={"path": target_path},
            )
        matched, truncated, search_error = self._find_files(
            search_path,
            args.pattern,
            project_root=root,
            context=context,
            include_hidden=args.include_hidden,
            gitignore=None,
            limit=args.limit,
        )
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                tool_name=self.definition.name,
                error="glob search cancelled",
                output=TextOutput("glob search cancelled", bounds=OutputBounds(partial=True)),
                execution=CONFIRMED_CANCELLED_STOP,
            )
        relative_matches = [f"{LOCAL_URI_PREFIX}{m.relative_to(root).as_posix()}" for m in matched]
        path_display = LOCAL_URI_PREFIX if not local_rel else f"{LOCAL_URI_PREFIX}{search_path.relative_to(root).as_posix()}"
        return self._finish_filesystem_glob(
            pattern_value=args.pattern,
            path_display=path_display,
            relative_matches=relative_matches,
            truncated=truncated,
            search_error=search_error,
        )

    def _finish_filesystem_glob(
        self,
        *,
        pattern_value: str,
        path_display: str,
        relative_matches: list[str],
        truncated: bool,
        search_error: str | None,
    ) -> ToolResult:
        output = "\n".join(relative_matches) or "No files found."
        body = GlobResultBody(
            pattern=pattern_value,
            path=path_display,
            count=len(relative_matches),
            truncated=truncated,
            matches=tuple(relative_matches),
            search_error=search_error,
        )
        if search_error is not None:
            error_message = f"glob search failed: {search_error}"
            return ToolFailure(
                tool_name=self.definition.name,
                error=error_message,
                output=TextOutput(error_message, bounds=OutputBounds(truncated=truncated, partial=True)),
                body=body,
                diagnostics=ToolDiagnostics(
                    kind="tool_execution_error",
                    summary=error_message,
                    details={"reason": "search_io_error", "path": path_display},
                    guidance="Retry the search; if the failure persists, check the directory's permissions.",
                ),
            )

        presentation = f"{len(relative_matches)} match(es)" + (" (truncated)" if truncated else "") if relative_matches else "No files found."
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(output, presentation=presentation, bounds=OutputBounds(truncated=truncated, partial=truncated)),
            body=body,
        )

    @expected_failures
    def invoke_args(self, args: GlobArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        target_path = "." if args.path is None else args.path
        try:
            local_rel = parse_local_relative(target_path)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"glob could not resolve the search path {target_path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid directory path.",
                details={"path": target_path},
            )
        if local_rel is not None:
            return self._glob_local(args, target_path, local_rel, context=context, services=services)
        if "://" in target_path:
            return self._list_resources(args, target_path, context, services)
        if args.offset != 1:
            raise_tool_diagnostic(
                message="glob offset requires a resource URI",
                error_kind="tool_input_mismatch",
                reason="invalid_arguments",
                retry_guidance="Narrow the file pattern or increase limit.",
            )
        workspace = context.require_workspace()
        pattern_value = args.pattern
        include_hidden, respect_gitignore, limit = args.include_hidden, args.respect_gitignore, args.limit
        workspace_root = workspace.resolve()
        try:
            search_path, _ = resolve_workspace_path(workspace, target_path)
        except ValueError as exc:
            raise_tool_diagnostic(
                message=f"glob could not resolve the search path {target_path!r}: {exc}",
                error_kind="tool_input_mismatch",
                reason="invalid_path",
                retry_guidance="Retry with a valid directory path.",
                details={"path": target_path},
            )
        if not search_path.exists():
            raise_tool_diagnostic(
                message=f"glob path does not exist: {target_path}",
                error_kind="tool_input_mismatch",
                reason="search_path_not_found",
                retry_guidance="Retry with an existing directory path.",
                details={"path": target_path},
            )
        if not search_path.is_dir():
            raise_tool_diagnostic(
                message=f"glob path must be a directory: {target_path}",
                error_kind="tool_input_mismatch",
                reason="search_path_not_directory",
                retry_guidance="Retry with a directory path; glob searches directories, not single files.",
                details={"path": target_path},
            )
        effective_root = search_path if not search_path.is_relative_to(workspace_root) else workspace_root
        gitignore = GitIgnoreMatcher.load(effective_root) if respect_gitignore else None
        matched, truncated, search_error = self._find_files(
            search_path,
            pattern_value,
            project_root=effective_root,
            context=context,
            include_hidden=include_hidden,
            gitignore=gitignore,
            limit=limit,
        )

        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                tool_name=self.definition.name,
                error="glob search cancelled",
                output=TextOutput("glob search cancelled", bounds=OutputBounds(partial=True)),
                execution=CONFIRMED_CANCELLED_STOP,
            )

        if effective_root == workspace_root:
            relative_matches = [m.relative_to(workspace_root).as_posix() for m in matched]
            path_display = search_path.relative_to(workspace_root).as_posix()
        else:
            relative_matches = [str(m.resolve()) for m in matched]
            path_display = str(search_path)

        return self._finish_filesystem_glob(
            pattern_value=pattern_value,
            path_display=path_display,
            relative_matches=relative_matches,
            truncated=truncated,
            search_error=search_error,
        )
