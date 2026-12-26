"""Range-edit tool and preflight/commit logic for multi-file and coordinate edits."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from voidcode.capabilities.atomic_file import replace_file
from voidcode.capabilities.workspace_queries import DOCUMENT_STATES, DocumentState, DocumentStateRequest, PositionEncoding
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import PluginServices, QueryContractError, QueryUnavailable
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    ApprovalDiffPreview,
    Change,
    ConfirmedStop,
    OutputBounds,
    TextOutput,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    tool,
)

from ..tool_errors import ToolDiagnosticError, ToolDiagnosticKind, ToolDiagnosticReason, expected_failures, raise_tool_diagnostic
from .mutation import (
    TextFileState,
    check_expected_hash,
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

_TOOL_NAME = "range_edit"
_MAX_PREVIEW_BYTES = 256 * 1024

_RANGE_EDIT_MANUAL = (
    "- Applies 1-based line (and optional startCharacter/endCharacter) edits across workspace files or session local://<path> files.\n"
    "- Prefer whole-line edits (omit both startCharacter and endCharacter together); endLine is inclusive.\n"
    "- Do NOT include a trailing '\\n' in whole-line newText; existing line terminators are preserved automatically.\n"
    "- Character offsets are 1-based half-open [startCharacter, endCharacter): startCharacter is inclusive, endCharacter is exclusive.\n"
    "- positionEncoding='utf-8' counts UTF-8 bytes (not Unicode codepoints); utf-16 counts code units; utf-32 counts codepoints.\n"
    "- Optional expectedHash checks current bytes; optional version checks the document-state provider (workspace only).\n"
    "- Preflights all files and uniform line endings before committing; payload cap is 64 KiB of newText total."
)


class _RangeTextEdit(Arguments):
    path: str = Field(min_length=1, pattern=r"\S", description="Path relative to the workspace.")
    startLine: int = Field(ge=1, description="1-based inclusive start line.")
    startCharacter: int | None = Field(
        default=None,
        ge=1,
        description="1-based inclusive offset on startLine (UTF-8 bytes when positionEncoding='utf-8'); omit with endCharacter for whole-line edits.",
    )
    endLine: int = Field(ge=1, description="1-based inclusive end line.")
    endCharacter: int | None = Field(
        default=None,
        ge=1,
        description="1-based exclusive offset on endLine (half-open [start, end)); omit with startCharacter for whole-line edits.",
    )
    newText: str = Field(description="Replacement text; for whole-line edits omit trailing '\\n'.")
    expectedHash: str | None = Field(default=None, description="Optional SHA-256 content hash of the target file for optimistic concurrency.")
    version: int | None = Field(default=None, description="Document-state provider version; must match the active provider's answer when supplied.")

    @model_validator(mode="after")
    def _validate_character_pair(self) -> _RangeTextEdit:
        if (self.startCharacter is None) != (self.endCharacter is None):
            raise ValueError("startCharacter and endCharacter must either both be supplied or both be omitted")
        return self


class _RangeEditArgs(Arguments):
    positionEncoding: Literal["utf-8", "utf-16", "utf-32"] | None = Field(
        default=None, description="Document-state provider position encoding; defaults to the active provider's negotiated encoding or UTF-16."
    )
    edits: list[_RangeTextEdit] = Field(
        min_length=1,
        description="Multi-file range or whole-line edits (optionally guarded by expectedHash / version).",
    )


def preview_approval(arguments: Mapping[str, object], workspace: Path) -> ApprovalDiffPreview | None:
    """Build an in-memory diff preview for the first changed file, or ``None`` if unsafe/invalid."""
    try:
        args = _RangeEditArgs.model_validate(json_wire_object(arguments))
        if any(parse_local_relative(edit.path) is not None for edit in args.edits):
            return None
        staged = _stage_range_edits(
            args,
            workspace=workspace,
            local_root=None,
            all_local=False,
            services=None,
            is_cancelled=lambda: False,
            max_preview_bytes=_MAX_PREVIEW_BYTES,
        )
    except ValidationError, ToolDiagnosticError, PathEscapesWorkspaceError, OSError, UnicodeDecodeError, ValueError, TypeError:
        return None
    if isinstance(staged, ToolFailure):
        return None
    prepared, states = staged
    for item in sorted(prepared, key=lambda entry: entry.display_path):
        before = states[item.path].text
        if before != item.final_text:
            return ApprovalDiffPreview(path=item.display_path, before=before, after=item.final_text)
    return None


@tool(
    args=_RangeEditArgs,
    name=_TOOL_NAME,
    icon=Icon(glyph="✎"),
    description="Apply 1-based line/character range edits across one or more workspace or local:// files.",
    manual=_RANGE_EDIT_MANUAL,
    effects=frozenset({ToolEffect.WRITE}),
    path_argument_keys=("edits[].path",),
    supports_local_uris=True,
    deferred=True,
    preview=preview_approval,
)
@expected_failures(tool_name="range_edit")
def range_edit(
    args: _RangeEditArgs,
    *,
    context: ToolContext,
    services: PluginServices,
) -> ToolResult:
    return apply_range_edits(args, context=context, services=services)


@dataclass(frozen=True, slots=True)
class RangeEditFileResult:
    """One committed file's typed result payload."""

    path: str
    byte_count: int
    content_hash: str
    diff: str
    additions: int
    deletions: int

    def as_payload(self) -> dict[str, object]:
        return {
            "path": self.path,
            "byte_count": self.byte_count,
            "content_hash": self.content_hash,
            "diff": self.diff,
            "additions": self.additions,
            "deletions": self.deletions,
        }


@dataclass(frozen=True, slots=True)
class RangeEditResultBody:
    paths: tuple[str, ...]
    files: tuple[RangeEditFileResult, ...] = ()

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"paths": list(self.paths)}
        if self.files:
            payload["files"] = [json_wire_object(item.as_payload()) for item in self.files]
        return payload


@dataclass(frozen=True, slots=True)
class _PreparedEdit:
    """One staged file ready to commit, with its eventual result payload."""

    path: Path
    final_text: str
    final_bytes: bytes
    display_path: str
    result: RangeEditFileResult


def _diagnostic_failure(
    *,
    message: str,
    error_kind: ToolDiagnosticKind,
    reason: ToolDiagnosticReason,
    retry_guidance: str,
    details: dict[str, object] | None = None,
) -> ToolFailure:
    """Build a model-visible failure using the shared SDK diagnostics slot."""
    payload: dict[str, object] = {"reason": reason}
    if details:
        payload.update(details)
    return ToolFailure(
        tool_name=_TOOL_NAME,
        error=message,
        output=TextOutput(text=message),
        diagnostics=ToolDiagnostics(kind=error_kind, summary=message, details=payload, guidance=retry_guidance),
    )


def _query_document_state(services: PluginServices, path: Path) -> DocumentState | ToolFailure | None:
    """Ask any document-state provider; absence permits only hash-based guards."""
    try:
        return DOCUMENT_STATES.ask(services, DocumentStateRequest(path=path.as_posix()))
    except QueryUnavailable:
        return None
    except QueryContractError:
        return _diagnostic_failure(
            message=f"edit got an unreadable document version answer for {path}: the provider broke its shape contract.",
            error_kind="tool_input_mismatch",
            reason="document_answer_shape_violation",
            retry_guidance="The document-state provider violated its SDK contract; fix the provider before retrying.",
            details={"path": path.as_posix()},
        )


def _cancelled() -> ToolFailure:
    return ToolFailure(
        tool_name=_TOOL_NAME,
        error="edit range cancelled before committing files",
        execution=CONFIRMED_CANCELLED_STOP,
    )


def _is_cancelled(context: ToolContext) -> bool:
    return context.abort_signal is not None and context.abort_signal.cancelled


def _stage_range_edits(
    args: _RangeEditArgs,
    *,
    workspace: Path,
    local_root: Path | None,
    all_local: bool,
    services: PluginServices | None,
    is_cancelled: Callable[[], bool],
    max_preview_bytes: int | None = None,
) -> tuple[list[_PreparedEdit], dict[Path, TextFileState]] | ToolFailure:
    """Validate targets and compute staged file bytes in memory with zero disk writes."""
    enforce_content_bound(
        sum(len(edit.newText.encode("utf-8")) for edit in args.edits),
        tool_name=_TOOL_NAME,
    )

    requested: list[tuple[_RangeTextEdit, Path, str]] = []
    for edit in args.edits:
        if is_cancelled():
            return _cancelled()
        try:
            path, display_path, _ = resolve_target_path(
                workspace,
                edit.path,
                local_root=local_root,
                allow_outside_workspace=False,
            )
        except PathEscapesWorkspaceError:
            return outside_workspace_failure(_TOOL_NAME, edit.path)
        except (OSError, ValueError) as exc:
            return invalid_path_failure(_TOOL_NAME, edit.path, detail=str(exc))
        if literal_target_path(workspace, edit.path, local_root=local_root).is_symlink():
            raise_symlink_target(_TOOL_NAME, edit.path)
        if not path.is_file():
            raise_tool_diagnostic(
                message=f"edit range target does not exist: {edit.path}",
                error_kind="tool_input_mismatch",
                reason="target_not_found",
                retry_guidance="Retry with an existing workspace file path.",
                details={"path": edit.path},
            )
        requested.append((edit, path, display_path))

    states: dict[Path, TextFileState] = {}
    for _, path, display_path in requested:
        if path not in states:
            if max_preview_bytes is not None and path.stat().st_size > max_preview_bytes:
                raise ValueError(f"preview target exceeds {max_preview_bytes} bytes")
            state = load_text_state(path, display_path, tool_name=_TOOL_NAME)
            if max_preview_bytes is not None and b"\x00" in state.raw:
                raise ValueError("preview target contains binary bytes")
            states[path] = state

    for edit, path, _ in requested:
        if edit.expectedHash is not None:
            check_expected_hash(states[path], edit.expectedHash, tool_name=_TOOL_NAME)

    endings: dict[Path, str | None] = {}
    lf_texts: dict[Path, str] = {}
    line_starts: dict[Path, list[int]] = {}
    for path, state in states.items():
        endings[path] = uniform_line_ending(state.text, display_path=state.display_path, tool_name=_TOOL_NAME)
        lf_texts[path] = normalize_line_endings(state.text)
        lines = lf_texts[path].split("\n")
        starts = [0]
        for line in lines[:-1]:
            starts.append(starts[-1] + len(line) + 1)
        line_starts[path] = starts

    document_states: dict[Path, DocumentState | None] = {}
    grouped: dict[Path, list[tuple[int, int, str]]] = {}
    display_by_path = {path: state.display_path for path, state in states.items()}
    hashes = {path: hashlib.sha256(state.raw).hexdigest() for path, state in states.items()}
    for edit, path, _ in requested:
        actual_hash = hashes[path]
        if services is None:
            document_state = None
        else:
            if path not in document_states:
                answer = None if all_local else _query_document_state(services, path)
                if isinstance(answer, ToolFailure):
                    return answer
                document_states[path] = answer
            document_state = document_states[path]
            requested_version = edit.version
            if requested_version is not None and document_state is None:
                return _diagnostic_failure(
                    message=(
                        f"edit requested version {requested_version} for {edit.path}, "
                        "but no document-state provider has a version for it (fail-closed)."
                    ),
                    error_kind="stale_edit",
                    reason="document_version_unavailable",
                    retry_guidance=(
                        "Obtain a current document version from an enabled document-state provider before retrying this version-constrained edit."
                    ),
                    details={"path": edit.path, "expected_version": requested_version},
                )
            if document_state is not None and document_state.content_hash != actual_hash:
                return _diagnostic_failure(
                    message=f"edit rejected because the provider's document content changed for {edit.path}.",
                    error_kind="stale_edit",
                    reason="document_content_mismatch",
                    retry_guidance="Refresh the document-state result and read the current file before retrying the range edit.",
                    details={"path": edit.path, "document_hash": document_state.content_hash, "actual_hash": actual_hash},
                )
            if requested_version is not None and document_state is not None and requested_version != document_state.version:
                return _diagnostic_failure(
                    message=(
                        f"edit rejected because {edit.path} is at document version {document_state.version}, "
                        f"not requested version {requested_version}."
                    ),
                    error_kind="stale_edit",
                    reason="document_version_mismatch",
                    retry_guidance="Refresh the document-state result and retry the complete range edit against the current document version.",
                    details={"path": edit.path, "expected_version": requested_version, "actual_version": document_state.version},
                )

        # An explicit positionEncoding always wins: it names the coordinate system the caller's
        # ranges are expressed in. The negotiated encoding only supplies the default.
        encoding: PositionEncoding = args.positionEncoding or (document_state.position_encoding if document_state is not None else "utf-16")

        lines = lf_texts[path].split("\n")
        if edit.startLine > len(lines):
            raise_tool_diagnostic(
                message=f"edit range startLine {edit.startLine} is out of bounds in {edit.path}",
                error_kind="tool_input_mismatch",
                reason="start_line_out_of_range",
                retry_guidance="Retry with a 1-based start line within the file.",
                details={"path": edit.path, "start_line": edit.startLine, "line_count": len(lines)},
            )
        if edit.endLine > len(lines):
            raise_tool_diagnostic(
                message=f"edit range endLine {edit.endLine} is out of bounds in {edit.path}",
                error_kind="tool_input_mismatch",
                reason="end_line_out_of_range",
                retry_guidance="Retry with a 1-based end line within the file.",
                details={"path": edit.path, "end_line": edit.endLine, "line_count": len(lines)},
            )
        if edit.endLine < edit.startLine:
            raise_tool_diagnostic(
                message=f"edit range endLine {edit.endLine} precedes startLine {edit.startLine} in {edit.path}",
                error_kind="tool_input_mismatch",
                reason="range_reversed",
                retry_guidance="Retry with endLine at or after startLine.",
                details={"path": edit.path, "start_line": edit.startLine, "end_line": edit.endLine},
            )

        starts = line_starts[path]
        if edit.startCharacter is None or edit.endCharacter is None:
            start = starts[edit.startLine - 1]
            end = starts[edit.endLine - 1] + len(lines[edit.endLine - 1])
            if edit.startLine == 1 and lf_texts[path].startswith("\ufeff") and not edit.newText.startswith("\ufeff"):
                start = 1
        else:
            start = starts[edit.startLine - 1] + _position_to_offset(
                lines[edit.startLine - 1],
                edit.startCharacter,
                encoding=encoding,
                file_path=edit.path,
                line_number=edit.startLine,
            )
            end = starts[edit.endLine - 1] + _position_to_offset(
                lines[edit.endLine - 1],
                edit.endCharacter,
                encoding=encoding,
                file_path=edit.path,
                line_number=edit.endLine,
            )
        if start < 0 or end < start or end > len(lf_texts[path]):
            raise_tool_diagnostic(
                message=f"edit range is out of bounds: {edit.path}",
                error_kind="tool_input_mismatch",
                reason="range_out_of_bounds",
                retry_guidance="Retry with a range inside the current file.",
                details={"path": edit.path, "start_line": edit.startLine, "end_line": edit.endLine},
            )
        grouped.setdefault(path, []).append((start, end, normalize_line_endings(edit.newText)))

    staged: dict[Path, str] = {}
    for path, edits in grouped.items():
        sorted_edits = sorted(edits, key=lambda item: (item[0], item[1]))
        for i in range(len(sorted_edits) - 1):
            current_start, current_end, _ = sorted_edits[i]
            next_start, next_end, _ = sorted_edits[i + 1]
            if current_end > next_start or (current_start == next_start and current_end == next_end):
                raise_tool_diagnostic(
                    message=f"edit range contains overlapping edits: {display_by_path[path]}",
                    error_kind="tool_input_mismatch",
                    reason="overlapping_edits",
                    retry_guidance="Retry with non-overlapping ranges.",
                    details={"path": display_by_path[path]},
                )

        content = lf_texts[path]
        for start, end, new_text in reversed(sorted_edits):
            content = content[:start] + new_text + content[end:]
        staged[path] = content

    prepared: list[_PreparedEdit] = []
    for path, final_lf in staged.items():
        state = states[path]
        final_text = encode_line_endings(final_lf, endings[path])
        final_bytes = final_text.encode("utf-8")
        display_path = display_by_path[path]
        diff, additions, deletions = summarize_diff(path=display_path, before=state.text, after=final_text)
        prepared.append(
            _PreparedEdit(
                path=path,
                final_text=final_text,
                final_bytes=final_bytes,
                display_path=display_path,
                result=RangeEditFileResult(
                    path=display_path,
                    byte_count=len(final_bytes),
                    content_hash=hashlib.sha256(final_bytes).hexdigest(),
                    diff=diff,
                    additions=additions,
                    deletions=deletions,
                ),
            )
        )
    return prepared, states


def apply_range_edits(
    args: _RangeEditArgs,
    *,
    context: ToolContext,
    services: PluginServices,
) -> ToolResult:
    """Validate every path/range, then commit each changed file atomically."""
    workspace = context.require_workspace()

    # Resolve and existence-check every path before reading or writing anything.
    local_flags = [parse_local_relative(edit.path) is not None for edit in args.edits]
    if any(local_flags) and not all(local_flags):
        raise_tool_diagnostic(
            message="range_edit cannot mix local:// URIs and workspace paths in a single call",
            error_kind="tool_input_mismatch",
            reason="mixed_edit_scopes",
            retry_guidance="Split local:// edits and workspace edits into separate range_edit calls.",
        )
    all_local = all(local_flags)
    try:
        local_root = services.session_local_dir(create=False) if all_local else None
    except (OSError, ValueError, PermissionError, RuntimeError) as exc:
        return invalid_path_failure(_TOOL_NAME, args.edits[0].path, detail=str(exc))

    staged = _stage_range_edits(
        args,
        workspace=workspace,
        local_root=local_root,
        all_local=all_local,
        services=services,
        is_cancelled=lambda: _is_cancelled(context),
    )
    if isinstance(staged, ToolFailure):
        return staged
    prepared, states = staged

    applied_paths: list[str] = []
    applied_files: list[RangeEditFileResult] = []
    error: str | None = None
    cancelled = False
    for item in prepared:
        if _is_cancelled(context):
            cancelled = True
            error = "edit range cancelled before committing the next file"
            break
        try:
            replace_file(item.path, item.final_bytes, expected_content=states[item.path].raw)
        except OSError as exc:
            error = f"edit range failed during write on {item.display_path}: {exc}"
            break
        applied_paths.append(item.display_path)
        applied_files.append(item.result)

    if error is not None:
        applied_set = set(applied_paths)
        remaining = [item.display_path for item in prepared if item.display_path not in applied_set]
        applied_labels = [f"{item.path} SHA-256 {item.content_hash}" for item in applied_files]
        message = f"{error}. Applied prefix: {applied_labels}; uncommitted remaining: {remaining}"
        return ToolFailure(
            tool_name=_TOOL_NAME,
            error=message,
            output=TextOutput(message, bounds=OutputBounds(partial=True)),
            body=RangeEditResultBody(paths=tuple(applied_paths), files=tuple(applied_files)),
            changes=tuple(Change(item.path, content_hash=item.content_hash, scratch=all_local) for item in applied_files),
            execution=ConfirmedStop(cancellation_signalled=cancelled),
        )

    applied_files_by_path = {item.path: item for item in applied_files}
    ordered_paths = tuple(sorted(applied_files_by_path))
    content = [f"Applied {len(args.edits)} range edit(s) across {len(ordered_paths)} file(s)."]
    content.extend(f"SHA-256 content hash ({path}): {applied_files_by_path[path].content_hash}" for path in ordered_paths)
    diff_chunks = [applied_files_by_path[path].diff.rstrip("\n") for path in ordered_paths if applied_files_by_path[path].diff]
    if diff_chunks:
        content.append(clip_diff_text("\n".join(diff_chunks)))
    unchanged = sum(not item.diff for item in applied_files)
    presentation = ""
    if unchanged == len(applied_files):
        presentation = "No file contents changed."
    elif unchanged:
        presentation = f"{unchanged} file(s) unchanged."
    return ToolSuccess(
        tool_name=_TOOL_NAME,
        output=TextOutput("\n".join(content), presentation=presentation),
        changes=tuple(Change(path, content_hash=applied_files_by_path[path].content_hash, scratch=all_local) for path in ordered_paths),
        body=RangeEditResultBody(
            paths=ordered_paths,
            files=tuple(applied_files_by_path[path] for path in ordered_paths),
        ),
    )


def position_to_offset(
    line_text: str,
    character_1based: int,
    *,
    encoding: PositionEncoding,
    file_path: str,
    line_number: int,
    clamp_end: bool = False,
) -> int:
    col = character_1based - 1
    if col < 0:
        raise ValueError(f"edit range character must be >= 1 at {file_path}:{line_number}")

    if encoding == "utf-16":
        curr_u16 = 0
        for char_idx, ch in enumerate(line_text):
            units = 2 if ord(ch) > 0xFFFF else 1
            if curr_u16 == col:
                return char_idx
            if curr_u16 < col < curr_u16 + units:
                raise_tool_diagnostic(
                    message=f"edit range character lands mid-surrogate at {file_path}:{line_number}:{character_1based}",
                    error_kind="tool_input_mismatch",
                    reason="character_mid_surrogate",
                    retry_guidance="Retry with a UTF-16 character boundary.",
                    details={"path": file_path, "line": line_number, "character": character_1based},
                )
            curr_u16 += units
        if col == curr_u16 or clamp_end:
            return len(line_text)
        raise_tool_diagnostic(
            message=f"edit range character {character_1based} is out of bounds for line {line_number} in {file_path} (max {curr_u16 + 1})",
            error_kind="tool_input_mismatch",
            reason="character_out_of_range",
            retry_guidance="Retry with a character within the line.",
            details={"path": file_path, "line": line_number, "character": character_1based},
        )

    elif encoding == "utf-8":
        curr_u8 = 0
        for char_idx, ch in enumerate(line_text):
            ch_bytes = len(ch.encode("utf-8"))
            if curr_u8 == col:
                return char_idx
            if curr_u8 < col < curr_u8 + ch_bytes:
                raise_tool_diagnostic(
                    message=f"edit range character lands inside multi-byte UTF-8 sequence at {file_path}:{line_number}:{character_1based}",
                    error_kind="tool_input_mismatch",
                    reason="character_mid_utf8",
                    retry_guidance="Retry with a UTF-8 character boundary.",
                    details={"path": file_path, "line": line_number, "character": character_1based},
                )
            curr_u8 += ch_bytes
        if col == curr_u8 or clamp_end:
            return len(line_text)
        raise_tool_diagnostic(
            message=f"edit range character {character_1based} is out of bounds for line {line_number} in {file_path} (max {curr_u8 + 1})",
            error_kind="tool_input_mismatch",
            reason="character_out_of_range",
            retry_guidance="Retry with a character within the line.",
            details={"path": file_path, "line": line_number, "character": character_1based},
        )

    else:
        if col > len(line_text):
            if clamp_end:
                return len(line_text)
            raise_tool_diagnostic(
                message=f"edit range character {character_1based} is out of bounds for line {line_number} in {file_path} (max {len(line_text) + 1})",
                error_kind="tool_input_mismatch",
                reason="character_out_of_range",
                retry_guidance="Retry with a character within the line.",
                details={"path": file_path, "line": line_number, "character": character_1based},
            )
        return col


_position_to_offset = position_to_offset


__all__ = [
    "RangeEditFileResult",
    "RangeEditResultBody",
    "range_edit",
    "_RangeEditArgs",
    "apply_range_edits",
    "position_to_offset",
]
