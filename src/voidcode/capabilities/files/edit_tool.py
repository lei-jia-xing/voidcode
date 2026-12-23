from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import ClassVar

from pydantic import Field

from voidcode.capabilities.atomic_file import replace_file
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    ApprovalPreviewSpec,
    Change,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    clip_utf8_bytes,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from .mutation import (
    clip_diff_text,
    enforce_content_bound,
    invalid_path_failure,
    load_text_state,
    outside_workspace_failure,
    raise_symlink_target,
    uniform_line_ending,
)
from .paths import (
    PathEscapesWorkspaceError,
    encode_line_endings,
    literal_target_path,
    normalize_line_endings,
    parse_local_relative,
    resolve_target_path,
    summarize_diff,
)


@dataclass(frozen=True, slots=True)
class EditResultBody:
    path: str
    additions: int
    deletions: int
    match_count: int
    diff: str
    content_hash: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "path": self.path,
            "additions": self.additions,
            "deletions": self.deletions,
            "match_count": self.match_count,
            "diff": self.diff,
        }
        if self.content_hash is not None:
            payload["content_hash"] = self.content_hash
        return payload


def _replace(
    content: str,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool = False,
) -> tuple[str, int]:
    if old_string == new_string:
        raise_tool_diagnostic(
            message="No changes to apply: oldString and newString are identical.",
            error_kind="no_op",
            reason="identical_old_and_new",
            retry_guidance="Provide a newString that differs from oldString, or use read to confirm the file already has the desired content.",
        )
    if not content:
        raise_tool_diagnostic(
            message="Content is empty; nothing to edit.",
            error_kind="no_op",
            reason="empty_content",
            retry_guidance="The target file is empty; use write to create content, or read it again before retrying.",
        )

    match_count = content.count(old_string) if old_string else 0
    if match_count == 0:
        near_lines = _whitespace_near_match_lines(content, old_string)
        guidance = "Read the target path and retry with exact current file text."
        details: dict[str, object] | None = None
        if near_lines:
            listed = ", ".join(str(line_no) for line_no in near_lines)
            snippet = _near_match_snippet(content, near_lines[0], old_string)
            guidance = (
                f"Whitespace-trimmed match found near line(s) {listed}. "
                "Retry with exact indentation/text from the snippet below (without line-number prefixes):\n"
                f"{snippet}"
            )
            details = {"near_match_lines": list(near_lines)}
        raise_tool_diagnostic(
            message="Exact oldString was not found in the current file text.",
            error_kind="tool_input_mismatch",
            reason="old_string_not_found",
            retry_guidance=guidance,
            details=details,
        )
    if not replace_all and match_count > 1:
        match_lines = _match_line_numbers(content, old_string)
        listed = ", ".join(str(line_no) for line_no in match_lines)
        suffix = f" ({listed}{', ...' if match_count > len(match_lines) else ''})" if match_lines else ""
        raise_tool_diagnostic(
            message=f"Multiple exact matches found at line(s){suffix}. Use replaceAll to replace every occurrence.",
            error_kind="ambiguous_match",
            reason="ambiguous_match",
            retry_guidance="Set replaceAll=true or provide longer exact text that uniquely identifies the intended location.",
            details={
                "match_count": match_count,
                "match_lines": list(match_lines),
            },
        )

    return content.replace(old_string, new_string, -1 if replace_all else 1), match_count if replace_all else 1


def _match_line_numbers(content: str, needle: str, *, limit: int = 20) -> tuple[int, ...]:
    lines: list[int] = []
    start = 0
    while len(lines) < limit:
        pos = content.find(needle, start)
        if pos < 0:
            break
        lines.append(content.count("\n", 0, pos) + 1)
        start = pos + max(1, len(needle))
    return tuple(lines)


def _whitespace_near_match_lines(content: str, needle: str, *, limit: int = 5) -> tuple[int, ...]:
    target_lines = [line.strip() for line in needle.splitlines() if line.strip()]
    if not target_lines:
        return ()
    hay_lines = [line.strip() for line in content.splitlines()]
    window = len(target_lines)
    if window > len(hay_lines):
        return ()
    found: list[int] = []
    for idx in range(len(hay_lines) - window + 1):
        if hay_lines[idx : idx + window] == target_lines:
            found.append(idx + 1)
            if len(found) >= limit:
                break
    return tuple(found)


def _near_match_snippet(
    content: str,
    start_line: int,
    needle: str,
    *,
    context_lines: int = 2,
    max_lines: int = 12,
    max_bytes: int = 1024,
) -> str:
    """Format a bounded ±context line snippet around the first near match."""
    lines = content.splitlines()
    needle_span = max(1, len([line for line in needle.splitlines() if line.strip()]))
    first_idx = max(0, start_line - 1 - context_lines)
    end_idx = min(len(lines), start_line - 1 + needle_span + context_lines)
    truncated_lines = (end_idx - first_idx) > max_lines
    if truncated_lines:
        end_idx = first_idx + max_lines
    snippet = "\n".join(f"{idx + 1}: {lines[idx]}" for idx in range(first_idx, end_idx))
    if truncated_lines:
        snippet += "\n..."
    clipped, was_clipped = clip_utf8_bytes(snippet, max_bytes)
    return clipped + "\n..." if was_clipped else clipped


class _EditArgs(Arguments):
    path: str = Field(min_length=1, pattern=r"\S", description="Workspace-relative path or local://<path> session URI.")
    oldString: str = Field(description="Exact file text to replace (copied verbatim from read output).")
    newString: str = Field(description="Replacement text.")
    replaceAll: bool = Field(default=False, description="Replace every occurrence of oldString when true.")


_EDIT_MANUAL = (
    "- Replaces exact current text in one existing workspace file or session local://<path> file.\n"
    "- Copy exact current text verbatim from read output when constructing oldString.\n"
    "- Matching is EOL-insensitive and preserves uniform LF, CRLF, or lone-CR endings; mixed-ending files and symlinks are refused.\n"
    "- Payload limit: 64 KiB of UTF-8 newString per call.\n"
    "- For multi-file or LSP-versioned 1-based line/character range edits, inspect tool://range_edit."
)


class EditTool(PydanticTool[_EditArgs]):
    args_model = _EditArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="edit",
        icon=Icon(glyph="✎"),
        description="Replace exact text in a workspace or local:// file.",
        manual=_EDIT_MANUAL,
        effects=frozenset({ToolEffect.WRITE}),
        path_argument_keys=("path",),
        supports_local_uris=True,
        approval_preview=ApprovalPreviewSpec(
            path_key="path",
            before_key="oldString",
            after_key="newString",
        ),
    )

    @expected_failures
    def invoke_args(
        self,
        args: _EditArgs,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        workspace = context.require_workspace()
        path_value = args.path
        enforce_content_bound(len(args.newString.encode("utf-8")), tool_name=self.definition.name)

        try:
            is_local = parse_local_relative(path_value) is not None
            local_root = services.session_local_dir(create=False) if is_local else None
            candidate, display_path, is_local = resolve_target_path(
                workspace,
                path_value,
                local_root=local_root,
                allow_outside_workspace=False,
            )
        except PathEscapesWorkspaceError:
            return outside_workspace_failure(self.definition.name, path_value)
        except (OSError, ValueError) as exc:
            return invalid_path_failure(self.definition.name, path_value, detail=str(exc))
        if literal_target_path(workspace, path_value, local_root=local_root).is_symlink():
            raise_symlink_target(self.definition.name, path_value)
        if not candidate.exists():
            raise_tool_diagnostic(
                message=f"edit target does not exist: {path_value}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing workspace file path.",
                details={"path": display_path},
            )
        if not candidate.is_file():
            raise_tool_diagnostic(
                message=f"edit target is not a file: {path_value}",
                error_kind="tool_input_mismatch",
                reason="not_a_regular_file",
                retry_guidance="Retry with a regular file path.",
                details={"path": display_path},
            )

        state = load_text_state(candidate, display_path, tool_name=self.definition.name)
        ending = uniform_line_ending(state.text, display_path=display_path, tool_name=self.definition.name)

        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                self.definition.name,
                error="edit cancelled before committing file",
                execution=CONFIRMED_CANCELLED_STOP,
            )

        next_content, match_count = _replace(
            normalize_line_endings(state.text),
            normalize_line_endings(args.oldString),
            normalize_line_endings(args.newString),
            replace_all=args.replaceAll,
        )

        final_text = encode_line_endings(next_content, ending)
        final_bytes = final_text.encode("utf-8")
        final_disk_hash = hashlib.sha256(final_bytes).hexdigest()
        diff, additions, deletions = summarize_diff(
            path=display_path,
            before=state.text,
            after=final_text,
        )
        # Prepare the complete result before the single commit.
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                self.definition.name,
                error="edit cancelled before committing file",
                execution=CONFIRMED_CANCELLED_STOP,
            )
        replace_file(candidate, final_bytes, expected_content=state.raw)

        content = "Edit applied successfully."
        if match_count > 1:
            content += f" ({match_count} occurrences replaced)"
        content += f"\nSHA-256 content hash: {final_disk_hash}"
        if diff:
            content += f"\n{clip_diff_text(diff)}"

        return ToolSuccess(
            self.definition.name,
            output=TextOutput(content, presentation=""),
            changes=(Change(display_path, content_hash=final_disk_hash, scratch=is_local),),
            body=EditResultBody(
                path=display_path,
                additions=additions,
                deletions=deletions,
                match_count=match_count,
                diff=diff,
                content_hash=final_disk_hash,
            ),
        )


__all__ = ["EditResultBody", "EditTool", "summarize_diff"]
