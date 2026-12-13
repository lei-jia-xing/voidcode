from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import ClassVar

from pydantic import Field, TypeAdapter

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
)

from ..tool_errors import ToolDiagnosticError, expected_failures, raise_tool_diagnostic
from .mutation import (
    check_expected_hash,
    enforce_content_bound,
    invalid_path_failure,
    literal_target,
    load_text_state,
    outside_workspace_failure,
    raise_symlink_target,
    uniform_line_ending,
)
from .paths import (
    PathEscapesWorkspaceError,
    encode_line_endings,
    normalize_line_endings,
    resolve_workspace_path,
    summarize_diff,
)
from .range_edit import NotebookEditResultBody, RangeEditResultBody, _NotebookEditArgs, _RangeEditArgs, apply_notebook_edits, apply_range_edits
from .syntax_check import tree_sitter_warnings


@dataclass(frozen=True, slots=True)
class EditResultBody:
    path: str
    additions: int
    deletions: int
    match_count: int
    diff: str
    content_hash: str | None = None
    warnings: tuple[str, ...] = ()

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
        if self.warnings:
            payload["warnings"] = list(self.warnings)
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
        raise_tool_diagnostic(
            message="Exact oldString was not found in the current file text.",
            error_kind="tool_input_mismatch",
            reason="old_string_not_found",
            retry_guidance="Read the target path and retry with exact current file text, without line-number prefixes.",
        )
    if not replace_all and match_count > 1:
        raise_tool_diagnostic(
            message="Multiple exact matches found. Use replaceAll to replace every occurrence.",
            error_kind="ambiguous_match",
            reason="ambiguous_match",
            retry_guidance="Set replaceAll=true or provide longer exact text that uniquely identifies the intended location.",
            details={
                "match_count": match_count,
            },
        )

    return content.replace(old_string, new_string, -1 if replace_all else 1), match_count if replace_all else 1


class _Replacement(Arguments):
    oldString: str
    newString: str
    replaceAll: bool = False


class _SingleEdit(_Replacement):
    path: str = Field(min_length=1, pattern=r"\S")
    expectedHash: str = Field(description="SHA-256 of the current file bytes, as reported by read or read(hash_only=true).")


class _BatchEdit(Arguments):
    path: str = Field(min_length=1, pattern=r"\S")
    expectedHash: str = Field(description="SHA-256 of the current file bytes, as reported by read or read(hash_only=true).")
    edits: list[_Replacement] = Field(min_length=1)


_EDIT_ARGS = TypeAdapter(_SingleEdit | _BatchEdit | _RangeEditArgs | _NotebookEditArgs)

_EDIT_DESCRIPTION = (
    "Edit files. Pass ONLY the keys for one mutually exclusive mode (do not combine keys from different modes): "
    "(1) text single replacement: {path, expectedHash, oldString, newString, replaceAll?}; "
    "(2) text batch replacements: {path, expectedHash, edits: [{oldString, newString, replaceAll?}]}; "
    "(3) range mode: {mode: 'range', edits: [{path, expectedHash, startLine, endLine, newText, "
    "startCharacter?, endCharacter?, version?}], positionEncoding?}; "
    "(4) notebook mode: {mode: 'notebook', path, expectedHash, edits: [{cellIndex, action?, source?, cellType?}]}. "
    "Text modes check only expectedHash. Range mode asks any active document-state provider and refuses stale hashes or versions. "
    "Notebook mode edits .ipynb cells while round-tripping cell and notebook metadata. "
    "One call may supply at most 64 KiB of replacement text in total. Symlinks are refused. "
    "When constructing oldString from read output, omit any leading line-number prefix such as '42: ' and pass only the file's actual text. "
    "Line endings are matched EOL-insensitively; mixed-ending files are refused."
)


class EditTool(PydanticTool[_SingleEdit | _BatchEdit | _RangeEditArgs | _NotebookEditArgs]):
    args_adapter = _EDIT_ARGS

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="edit",
        icon=Icon(glyph="✎"),
        description=_EDIT_DESCRIPTION,
        input_schema={"type": "object", **_EDIT_ARGS.json_schema()},
        effects=frozenset({ToolEffect.WRITE}),
        path_argument_keys=("path", "edits[].path"),
        approval_preview=ApprovalPreviewSpec(
            path_key="path",
            before_key="oldString",
            after_key="newString",
            batch_key="edits",
        ),
    )

    @expected_failures
    def invoke_args(
        self,
        args: _SingleEdit | _BatchEdit | _RangeEditArgs | _NotebookEditArgs,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        if isinstance(args, _RangeEditArgs):
            return apply_range_edits(args, context=context, services=services)
        if isinstance(args, _NotebookEditArgs):
            return apply_notebook_edits(args, context=context, services=services)
        return self._invoke_replacements(args, context=context)

    def _invoke_replacements(self, args: _SingleEdit | _BatchEdit, *, context: ToolContext) -> ToolResult:
        workspace = context.require_workspace()
        path_value = args.path
        batch = isinstance(args, _BatchEdit)
        parsed_edits = args.edits if isinstance(args, _BatchEdit) else (args,)
        enforce_content_bound(
            sum(len(item.newString.encode("utf-8")) for item in parsed_edits),
            tool_name=self.definition.name,
        )

        try:
            candidate, display_path = resolve_workspace_path(workspace, path_value, allow_outside_workspace=False)
        except PathEscapesWorkspaceError:
            return outside_workspace_failure(self.definition.name, path_value)
        except (OSError, ValueError) as exc:
            return invalid_path_failure(self.definition.name, path_value, detail=str(exc))
        if literal_target(workspace, path_value).is_symlink():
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
        check_expected_hash(state, args.expectedHash, tool_name=self.definition.name)
        ending = uniform_line_ending(state.text, display_path=display_path, tool_name=self.definition.name)

        # Preflight all edits against LF-normalized current text entirely in memory.
        current_content = normalize_line_endings(state.text)
        total_matches = 0

        for idx, item in enumerate(parsed_edits, start=1):
            if context.abort_signal is not None and context.abort_signal.cancelled:
                return ToolFailure(
                    self.definition.name,
                    error="edit cancelled before committing file",
                    execution=CONFIRMED_CANCELLED_STOP,
                )
            try:
                next_content, match_count = _replace(
                    current_content,
                    normalize_line_endings(item.oldString),
                    normalize_line_endings(item.newString),
                    replace_all=item.replaceAll,
                )
            except ValueError as exc:
                if not batch:
                    raise
                message = (
                    f"edit failed at edit #{idx} of {len(parsed_edits)} for {display_path}.\n"
                    f"Prepared edits before failure: {idx - 1}; no file changes were written.\n"
                    "Retry guidance: correct the failing edit and retry the complete batch against the unchanged file.\n"
                    f"Underlying edit diagnostic:\n{exc}"
                )
                cause_details: dict[str, object] = {}
                if isinstance(exc, ToolDiagnosticError):
                    cause_details = {
                        "error_kind": exc.error_kind,
                        "error_details": exc.error_details,
                        "retry_guidance": exc.retry_guidance,
                    }
                raise ToolDiagnosticError(
                    message=message,
                    error_kind="tool_input_mismatch",
                    retry_guidance=("No batch edits were written. Correct the failing edit and retry the complete batch with the current file hash."),
                    error_details={
                        "reason": "edit_failed",
                        "path": display_path,
                        "failed_edit_index": idx,
                        "prepared_edits": idx - 1,
                        "applied_edits": 0,
                        "remaining_edits": len(parsed_edits) - idx + 1,
                        "cause": cause_details,
                    },
                ) from exc

            current_content = next_content
            total_matches += match_count

        final_text = encode_line_endings(current_content, ending)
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

        syntax_warnings = tree_sitter_warnings(display_path, final_text)

        if batch:
            content = f"Applied {len(parsed_edits)} edits to {display_path}"
        else:
            content = "Edit applied successfully."
            if match_count > 1:
                content += f" ({match_count} occurrences replaced)"
        content += f"\nSHA-256 content hash: {final_disk_hash}"
        for warn in syntax_warnings:
            content += f"\nWarning: {warn}"

        presentation = "\n".join(f"Warning: {warn}" for warn in syntax_warnings)

        return ToolSuccess(
            self.definition.name,
            output=TextOutput(content, presentation=presentation),
            changes=(Change(display_path, content_hash=final_disk_hash),),
            body=EditResultBody(
                path=display_path,
                additions=additions,
                deletions=deletions,
                match_count=total_matches,
                diff=diff,
                content_hash=final_disk_hash,
                warnings=syntax_warnings,
            ),
        )


__all__ = ["EditResultBody", "EditTool", "NotebookEditResultBody", "RangeEditResultBody", "summarize_diff"]
