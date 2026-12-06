"""Cell-level round-trip editing for Jupyter ``.ipynb`` notebooks."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.atomic_file import replace_file
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ConfirmedStop, TextOutput, ToolResult, ToolSuccess

from ..tool_errors import raise_tool_diagnostic
from ._common import (
    PathEscapesWorkspaceError,
    encode_line_endings,
    make_file_change,
    normalize_line_endings,
    resolve_workspace_path,
    summarize_diff,
)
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
from .syntax_check import tree_sitter_warnings

_TOOL_NAME = "edit"
_VALID_CELL_TYPES = ("code", "markdown", "raw")


class _NotebookCellEdit(Arguments):
    """One cell operation on a Jupyter notebook's ``cells`` list."""

    cellIndex: int = Field(ge=0, description="0-based cell index in notebook.cells.")
    action: Literal["replace", "insert", "delete"] = Field(
        default="replace",
        description="replace replaces an existing cell's source (and optionally cellType); insert adds a cell; delete removes a cell.",
    )
    source: str = Field(
        default="",
        description="Cell source text for replace or insert (ignored for delete).",
    )
    cellType: Literal["code", "markdown", "raw"] | None = Field(
        default=None,
        description="Required for insert; optionally changes an existing cell's type on replace.",
    )

    @model_validator(mode="after")
    def _validate_action(self) -> _NotebookCellEdit:
        if self.action == "insert" and self.cellType is None:
            raise ValueError("notebook cell insert requires cellType ('code', 'markdown', or 'raw')")
        return self


class _NotebookEditArgs(Arguments):
    """Cell-preserving edit request for a workspace ``.ipynb`` file."""

    mode: Literal["notebook"]
    path: str = Field(min_length=1, pattern=r"\S")
    expectedHash: str = Field(description="SHA-256 of the current .ipynb bytes, as reported by read or read(hash_only=true).")
    edits: list[_NotebookCellEdit] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class NotebookEditResultBody:
    """Structured result payload for ``mode='notebook'``."""

    path: str
    content_hash: str
    byte_count: int
    cell_count: int
    diff: str
    warnings: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "path": self.path,
            "content_hash": self.content_hash,
            "byte_count": self.byte_count,
            "cell_count": self.cell_count,
            "diff": self.diff,
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


def _detect_json_indent(lf_text: str) -> int:
    match = re.search(r'\n([ \t]+)"', lf_text)
    if match is None:
        return 1
    ws = match.group(1)
    if ws.startswith("\t"):
        return 1
    return max(1, min(8, len(ws)))


def _encode_cell_source(text: str, *, as_list: bool) -> str | list[str]:
    lf = normalize_line_endings(text)
    if not as_list:
        return lf
    if lf == "":
        return []
    return lf.splitlines(keepends=True)


def _notebook_kernel_language(notebook: dict[str, object]) -> str:
    metadata = notebook.get("metadata")
    if isinstance(metadata, dict):
        kernelspec = metadata.get("kernelspec")
        if isinstance(kernelspec, dict):
            lang = kernelspec.get("language")
            if isinstance(lang, str) and lang.strip():
                return lang.strip()
        lang_info = metadata.get("language_info")
        if isinstance(lang_info, dict):
            name = lang_info.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return "python"


def _cell_template(cell_type: str, source: str, *, as_list: bool) -> dict[str, object]:
    cell: dict[str, object] = {
        "cell_type": cell_type,
        "metadata": {},
        "source": _encode_cell_source(source, as_list=as_list),
    }
    if cell_type == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    return cell


def apply_notebook_edits(
    args: _NotebookEditArgs,
    *,
    context: ToolContext,
    services: PluginServices,  # noqa: ARG001 - matches range_edit signature
) -> ToolResult:
    """Apply cell-level edits to a ``.ipynb`` file while round-tripping cell & notebook metadata."""
    if context.abort_signal is not None and context.abort_signal.cancelled:
        return ToolFailure_cancelled()

    workspace = context.require_workspace()
    enforce_content_bound(
        sum(len(edit.source.encode("utf-8")) for edit in args.edits),
        tool_name=_TOOL_NAME,
    )
    try:
        candidate, display_path = resolve_workspace_path(workspace, args.path, allow_outside_workspace=False)
    except PathEscapesWorkspaceError:
        return outside_workspace_failure(_TOOL_NAME, args.path)
    except (OSError, ValueError) as exc:
        return invalid_path_failure(_TOOL_NAME, args.path, detail=str(exc))
    if literal_target(workspace, args.path).is_symlink():
        raise_symlink_target(_TOOL_NAME, args.path)
    if not candidate.is_file():
        raise_tool_diagnostic(
            message=f"edit notebook target does not exist: {args.path}",
            error_kind="tool_input_mismatch",
            reason="target_not_found",
            retry_guidance="Retry with an existing .ipynb workspace file path.",
            details={"path": display_path},
        )
    if candidate.suffix.lower() != ".ipynb":
        raise_tool_diagnostic(
            message=f"edit mode='notebook' only supports .ipynb files: {display_path}",
            error_kind="tool_input_mismatch",
            reason="invalid_path",
            retry_guidance="Use mode='notebook' only for .ipynb files.",
            details={"path": display_path},
        )

    state = load_text_state(candidate, display_path, tool_name=_TOOL_NAME)
    check_expected_hash(state, args.expectedHash, tool_name=_TOOL_NAME)
    ending = uniform_line_ending(state.text, display_path=display_path, tool_name=_TOOL_NAME)
    lf_text = normalize_line_endings(state.text)
    trailing_newline = lf_text.endswith("\n")
    indent = _detect_json_indent(lf_text)

    try:
        notebook = json.loads(lf_text)
    except json.JSONDecodeError as exc:
        raise_tool_diagnostic(
            message=f"notebook file is not valid JSON ({display_path}): {exc}",
            error_kind="tool_input_mismatch",
            reason="invalid_arguments",
            retry_guidance="Fix malformed JSON in the .ipynb file before running notebook cell edits.",
            details={"path": display_path},
        )
    if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
        raise_tool_diagnostic(
            message=f"notebook file is missing top-level object with 'cells' array: {display_path}",
            error_kind="tool_input_mismatch",
            reason="invalid_arguments",
            retry_guidance="Ensure the .ipynb file contains a JSON object with a 'cells' array.",
            details={"path": display_path},
        )

    cells: list[object] = list(notebook["cells"])
    default_list_source = any(isinstance(c, dict) and not isinstance(c.get("source"), str) for c in cells) if cells else True
    touched_code_sources: list[tuple[int, str]] = []

    for step, edit in enumerate(args.edits, start=1):
        if edit.action == "insert":
            if edit.cellIndex > len(cells):
                raise_tool_diagnostic(
                    message=f"notebook insert cellIndex {edit.cellIndex} exceeds cell count {len(cells)} at edit #{step}",
                    error_kind="tool_input_mismatch",
                    reason="range_out_of_bounds",
                    retry_guidance=f"Pass cellIndex within 0..{len(cells)} for insert.",
                    details={"path": display_path, "cell_index": edit.cellIndex, "cell_count": len(cells)},
                )
            cell_type = edit.cellType or "code"
            new_cell = _cell_template(cell_type, edit.source, as_list=default_list_source)
            cells.insert(edit.cellIndex, new_cell)
            if cell_type == "code":
                touched_code_sources.append((edit.cellIndex, edit.source))
            continue

        if edit.cellIndex >= len(cells):
            raise_tool_diagnostic(
                message=f"notebook {edit.action} cellIndex {edit.cellIndex} out of bounds (cell count {len(cells)}) at edit #{step}",
                error_kind="tool_input_mismatch",
                reason="range_out_of_bounds",
                retry_guidance=f"Pass cellIndex within 0..{max(0, len(cells) - 1)}.",
                details={"path": display_path, "cell_index": edit.cellIndex, "cell_count": len(cells)},
            )
        if edit.action == "delete":
            del cells[edit.cellIndex]
            continue

        existing = cells[edit.cellIndex]
        if not isinstance(existing, dict) or existing.get("cell_type") not in _VALID_CELL_TYPES:
            raise_tool_diagnostic(
                message=f"notebook cell {edit.cellIndex} in {display_path} is not a valid cell object",
                error_kind="tool_input_mismatch",
                reason="invalid_arguments",
                retry_guidance="Inspect the notebook cell structure before editing.",
                details={"path": display_path, "cell_index": edit.cellIndex},
            )
        updated_cell = dict(existing)
        target_type = edit.cellType or str(existing["cell_type"])
        updated_cell["cell_type"] = target_type
        use_list = not isinstance(existing.get("source"), str)
        updated_cell["source"] = _encode_cell_source(edit.source, as_list=use_list)
        if target_type == "code":
            updated_cell.setdefault("execution_count", None)
            updated_cell.setdefault("outputs", [])
            touched_code_sources.append((edit.cellIndex, edit.source))
        else:
            updated_cell.pop("execution_count", None)
            updated_cell.pop("outputs", None)
        cells[edit.cellIndex] = updated_cell

    updated_notebook = dict(notebook)
    updated_notebook["cells"] = cells
    serialized_lf = json.dumps(updated_notebook, indent=indent, ensure_ascii=False)
    if trailing_newline:
        serialized_lf += "\n"
    final_text = encode_line_endings(serialized_lf, ending)
    final_bytes = final_text.encode("utf-8")
    final_hash = hashlib.sha256(final_bytes).hexdigest()
    diff, _, _ = summarize_diff(path=display_path, before=state.text, after=final_text)

    if context.abort_signal is not None and context.abort_signal.cancelled:
        return ToolFailure_cancelled()

    replace_file(candidate, final_bytes, expected_content=state.raw)

    kernel_lang = _notebook_kernel_language(updated_notebook)
    warnings: list[str] = []
    for cell_idx, code_src in touched_code_sources:
        for warn in tree_sitter_warnings(Path(f"{display_path}#cell-{cell_idx}"), code_src, language=kernel_lang):
            warnings.append(warn)
    unique_warnings = tuple(dict.fromkeys(warnings))

    lines = [f"Applied {len(args.edits)} notebook cell edit(s) to {display_path} ({len(cells)} cell(s))."]
    lines.append(f"SHA-256 content hash: {final_hash}")
    for warn in unique_warnings:
        lines.append(f"Warning: {warn}")
    return ToolSuccess(
        tool_name=_TOOL_NAME,
        output=TextOutput("\n".join(lines)),
        changes=(make_file_change(display_path, content_hash=final_hash),),
        body=NotebookEditResultBody(
            path=display_path,
            content_hash=final_hash,
            byte_count=len(final_bytes),
            cell_count=len(cells),
            diff=diff,
            warnings=unique_warnings,
        ),
    )


def ToolFailure_cancelled() -> ToolResult:
    from voidcode.sdk.tools import ToolFailure

    return ToolFailure(
        tool_name=_TOOL_NAME,
        error="edit notebook cancelled before committing file",
        execution=ConfirmedStop(cancellation_signalled=True),
    )
