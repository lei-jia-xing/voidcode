"""Isolated eval-only edit tool plugins for multi-arm edit benchmarks (`snapshot_tag`, `apply_patch`)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from voidcode.capabilities.atomic_file import replace_file
from voidcode.capabilities.files.mutation import clip_diff_text
from voidcode.capabilities.files.paths import (
    MAX_MUTATION_CONTENT_BYTES,
    PathEscapesWorkspaceError,
    encode_line_endings,
    line_ending_kinds,
    literal_target_path,
    normalize_line_endings,
    resolve_workspace_path,
    summarize_diff,
)
from voidcode.sdk import (
    Arguments,
    Change,
    ConfirmedStop,
    Plugin,
    PluginServices,
    PydanticTool,
    ReadObservation,
    TextOutput,
    ToolContext,
    ToolDefinition,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    bounded_text_output,
)

EvalPluginArm = Literal["snapshot_tag", "apply_patch"]

_TAG_HEADER_RE = re.compile(r"^\[(?P<path>.+)#(?P<tag>[0-9A-Fa-f]{4})\]$")
_PUT_RANGE_RE = re.compile(r"^PUT (?P<start>\d+)\.=(?P<end>\d+):$")
_PUT_SINGLE_RE = re.compile(r"^PUT (?P<line>\d+):$")
_PUT_BEFORE_RE = re.compile(r"^PUT <(?P<line>\d+):$")
_PUT_AFTER_RE = re.compile(r"^PUT >(?P<line>\d+):$")
_CUT_RANGE_RE = re.compile(r"^CUT (?P<start>\d+)\.=(?P<end>\d+)$")
_CUT_SINGLE_RE = re.compile(r"^CUT (?P<line>\d+)$")
_UNIFIED_HUNK_HEADER_RE = re.compile(r"^-\d+(?:,\d+)? \+\d+(?:,\d+)?$")

_BEGIN_PATCH = "*** Begin Patch"
_END_PATCH = "*** End Patch"
_UPDATE_FILE_PREFIX = "*** Update File: "
_END_OF_FILE = "*** End of File"


def _short_tag(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:4].upper()


def _failure(
    tool_name: str,
    message: str,
    *,
    kind: Literal["tool_input_mismatch", "stale_edit"],
    reason: str,
    guidance: str,
    details: dict[str, object] | None = None,
) -> ToolFailure:
    payload: dict[str, object] = {"reason": reason}
    if details:
        payload.update(details)
    return ToolFailure(
        tool_name=tool_name,
        error=message,
        output=TextOutput(text=message),
        diagnostics=ToolDiagnostics(kind=kind, summary=message, details=payload, guidance=guidance),
    )


@dataclass(frozen=True, slots=True)
class _TextDoc:
    path: Path
    display_path: str
    raw: bytes
    text: str
    has_bom: bool
    ending: str | None
    has_trailing_nl: bool
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _FileEditResult:
    path: str
    byte_count: int
    content_hash: str
    snapshot_tag: str
    diff: str

    def as_payload(self) -> dict[str, object]:
        return {
            "path": self.path,
            "byte_count": self.byte_count,
            "content_hash": self.content_hash,
            "snapshot_tag": self.snapshot_tag,
            "diff": self.diff,
        }


@dataclass(frozen=True, slots=True)
class _BatchEditBody:
    paths: tuple[str, ...]
    files: tuple[_FileEditResult, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "paths": list(self.paths),
            "files": [item.as_payload() for item in self.files],
        }


@dataclass(frozen=True, slots=True)
class _PreparedFile:
    doc: _TextDoc
    final_bytes: bytes
    result: _FileEditResult


def _resolve_existing_file(workspace: Path, raw_path: str, tool_name: str) -> tuple[Path, str] | ToolFailure:
    if "\0" in raw_path:
        return _failure(
            tool_name,
            f"{tool_name} rejected invalid path containing NUL: {raw_path!r}",
            kind="tool_input_mismatch",
            reason="invalid_path",
            guidance="Retry with a valid workspace-relative path.",
            details={"path": raw_path},
        )
    try:
        path, display_path = resolve_workspace_path(workspace, raw_path, allow_outside_workspace=False)
    except PathEscapesWorkspaceError:
        return _failure(
            tool_name,
            f"{tool_name} may only access paths inside the workspace: {raw_path}",
            kind="tool_input_mismatch",
            reason="outside_workspace",
            guidance="Retry with a workspace-relative path.",
            details={"path": raw_path},
        )
    except (OSError, ValueError) as exc:
        return _failure(
            tool_name,
            f"{tool_name} could not resolve {raw_path!r}: {exc}",
            kind="tool_input_mismatch",
            reason="invalid_path",
            guidance="Retry with a valid workspace-relative path.",
            details={"path": raw_path},
        )
    if literal_target_path(workspace, raw_path).is_symlink():
        return _failure(
            tool_name,
            f"{tool_name} refuses to operate on a symlink: {raw_path}",
            kind="tool_input_mismatch",
            reason="symlink_target",
            guidance="Retry with the real file path inside the workspace.",
            details={"path": raw_path},
        )
    if not path.is_file():
        return _failure(
            tool_name,
            f"{tool_name} target does not exist: {raw_path}",
            kind="tool_input_mismatch",
            reason="target_not_found",
            guidance="Retry with an existing workspace file path.",
            details={"path": raw_path},
        )
    return path, display_path


def _load_doc(path: Path, display_path: str, tool_name: str) -> _TextDoc | ToolFailure:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _failure(
            tool_name,
            f"{tool_name} only supports UTF-8 text files: {display_path}",
            kind="tool_input_mismatch",
            reason="unsupported_encoding",
            guidance="Retry with a UTF-8 text file.",
            details={"path": display_path},
        )
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    kinds = line_ending_kinds(body)
    if len(kinds) > 1:
        return _failure(
            tool_name,
            f"{tool_name} rejected because {display_path} mixes line endings.",
            kind="tool_input_mismatch",
            reason="mixed_line_endings",
            guidance="Normalize the file to one uniform line ending before editing.",
            details={"path": display_path, "line_endings": sorted(kinds)},
        )
    ending = next(iter(kinds), None)
    lf_body = normalize_line_endings(body)
    has_trailing_nl = lf_body.endswith("\n")
    if not lf_body:
        lines: tuple[str, ...] = ()
    elif has_trailing_nl:
        lines = tuple(lf_body[:-1].split("\n"))
    else:
        lines = tuple(lf_body.split("\n"))
    return _TextDoc(
        path=path,
        display_path=display_path,
        raw=raw,
        text=text,
        has_bom=has_bom,
        ending=ending,
        has_trailing_nl=has_trailing_nl,
        lines=lines,
    )


def _render_doc(doc: _TextDoc, lines: Sequence[str]) -> tuple[str, bytes]:
    lf_body = "" if not lines else "\n".join(lines) + ("\n" if doc.has_trailing_nl else "")
    body = encode_line_endings(lf_body, doc.ending)
    text = ("\ufeff" + body) if doc.has_bom else body
    return text, text.encode("utf-8")


def _commit_prepared(tool_name: str, prepared: Sequence[_PreparedFile], context: ToolContext, summary_header: str) -> ToolResult:
    applied: list[_FileEditResult] = []
    error: str | None = None
    cancelled = False
    for item in prepared:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            cancelled = True
            error = f"{tool_name} cancelled before committing the next file"
            break
        try:
            replace_file(item.doc.path, item.final_bytes, expected_content=item.doc.raw)
        except OSError as exc:
            error = f"{tool_name} failed during write on {item.doc.display_path}: {exc}"
            break
        applied.append(item.result)

    if error is not None:
        applied_paths = {item.path for item in applied}
        remaining = [item.doc.display_path for item in prepared if item.doc.display_path not in applied_paths]
        message = f"{error}. Applied prefix: {[item.path for item in applied]}; uncommitted remaining: {remaining}"
        return ToolFailure(
            tool_name=tool_name,
            error=message,
            output=TextOutput(text=message),
            body=_BatchEditBody(paths=tuple(item.path for item in applied), files=tuple(applied)),
            changes=tuple(Change(item.path, content_hash=item.content_hash) for item in applied),
            execution=ConfirmedStop(cancellation_signalled=cancelled),
        )

    ordered = sorted(applied, key=lambda item: item.path)
    out = [summary_header]
    out.extend(f"[{item.path}#{item.snapshot_tag}] SHA-256: {item.content_hash}" for item in ordered)
    diffs = [item.diff.rstrip("\n") for item in ordered if item.diff]
    if diffs:
        out.append(clip_diff_text("\n".join(diffs)))
    return ToolSuccess(
        tool_name=tool_name,
        output=TextOutput(text="\n".join(out)),
        changes=tuple(Change(item.path, content_hash=item.content_hash) for item in ordered),
        body=_BatchEditBody(paths=tuple(item.path for item in ordered), files=tuple(ordered)),
    )


# ---------------------------------------------------------------------------
# Arm 1: snapshot_tag (tagged_read + tag_edit)
# ---------------------------------------------------------------------------


class _TaggedReadArgs(Arguments):
    path: str = Field(min_length=1, pattern=r"\S", description="Workspace-relative path to read.")
    offset: int | None = Field(default=None, ge=1, description="Optional 1-based start line.")
    limit: int | None = Field(default=None, ge=1, description="Optional maximum number of lines to return.")


class TaggedReadTool(PydanticTool[_TaggedReadArgs]):
    args_model = _TaggedReadArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="tagged_read",
        description="Read a UTF-8 workspace file prefixed with `[path#4HEX]` whole-file snapshot tag and 1-based line numbers.",
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
    )

    def invoke_args(self, args: _TaggedReadArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace = context.require_workspace()
        resolved = _resolve_existing_file(workspace, args.path, "tagged_read")
        if isinstance(resolved, ToolFailure):
            return resolved
        path, display_path = resolved
        doc = _load_doc(path, display_path, "tagged_read")
        if isinstance(doc, ToolFailure):
            return doc

        tag = _short_tag(doc.raw)
        start_idx = (args.offset - 1) if args.offset is not None else 0
        end_idx = len(doc.lines) if args.limit is None else min(len(doc.lines), start_idx + args.limit)
        if start_idx > len(doc.lines):
            return _failure(
                "tagged_read",
                f"tagged_read offset {args.offset} is past end of file ({len(doc.lines)} line(s)): {display_path}",
                kind="tool_input_mismatch",
                reason="offset_out_of_range",
                guidance="Retry with an offset within the file's line count.",
                details={"path": display_path, "offset": args.offset, "line_count": len(doc.lines)},
            )
        shown = doc.lines[start_idx:end_idx]
        body_lines = [f"[{display_path}#{tag}]"]
        body_lines.extend(f"{line_no}: {line}" for line_no, line in enumerate(shown, start=start_idx + 1))
        output, ref = bounded_text_output("\n".join(body_lines), services=services, source=display_path)
        sha256_hex = hashlib.sha256(doc.raw).hexdigest()
        shown_nums = tuple(range(start_idx + 1, start_idx + 1 + len(shown)))
        whole_file = start_idx == 0 and end_idx == len(doc.lines)
        return ToolSuccess(
            tool_name="tagged_read",
            output=output,
            result_reference=ref,
            coverage=(
                ReadObservation(
                    path=display_path,
                    content_hash=sha256_hex,
                    lines=shown_nums,
                    line_count=len(doc.lines),
                    whole_file=whole_file,
                    clipped=output.bounds.truncated,
                ),
            ),
        )


@dataclass(frozen=True, slots=True)
class _TagOp:
    kind: Literal["replace", "cut", "insert_before", "insert_after"]
    start: int
    end: int
    new_lines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _TagFileBlock:
    path: str
    tag: str
    ops: tuple[_TagOp, ...]


def _parse_tag_edit_input(raw_input: str) -> tuple[_TagFileBlock, ...] | ToolFailure:
    if len(raw_input.encode("utf-8")) > MAX_MUTATION_CONTENT_BYTES:
        return _failure(
            "tag_edit",
            f"tag_edit input exceeds {MAX_MUTATION_CONTENT_BYTES} bytes limit.",
            kind="tool_input_mismatch",
            reason="input_too_large",
            guidance="Split the edits into smaller tag_edit calls.",
        )
    lines = normalize_line_endings(raw_input).removesuffix("\n").split("\n")
    blocks: list[_TagFileBlock] = []
    current_path: str | None = None
    current_tag: str | None = None
    current_ops: list[_TagOp] = []

    def flush() -> ToolFailure | None:
        if current_path is None or current_tag is None:
            return None
        if not current_ops:
            return _failure(
                "tag_edit",
                f"tag_edit block [{current_path}#{current_tag}] contains no PUT/CUT operations.",
                kind="tool_input_mismatch",
                reason="empty_file_block",
                guidance="Add at least one PUT or CUT operation under the file header.",
            )
        blocks.append(_TagFileBlock(path=current_path, tag=current_tag.upper(), ops=tuple(current_ops)))
        return None

    idx = 0
    while idx < len(lines):
        directive = lines[idx].rstrip(" \t")
        if not directive:
            idx += 1
            continue
        header = _TAG_HEADER_RE.match(directive)
        if header is not None:
            err = flush()
            if err is not None:
                return err
            parsed_path = header.group("path").strip()
            if not parsed_path:
                return _failure(
                    "tag_edit",
                    f"tag_edit header on line {idx + 1} has an empty path.",
                    kind="tool_input_mismatch",
                    reason="invalid_syntax",
                    guidance="Use `[path#4HEX]` with a non-empty workspace-relative path.",
                )
            current_path = parsed_path
            current_tag = header.group("tag")
            current_ops = []
            idx += 1
            continue

        if current_path is None:
            return _failure(
                "tag_edit",
                f"tag_edit expected `[path#4HEX]` header on line {idx + 1}, got: {directive!r}",
                kind="tool_input_mismatch",
                reason="invalid_syntax",
                guidance="Start each file section with `[path#4HEX]` from `tagged_read`.",
            )

        put_range = _PUT_RANGE_RE.match(directive)
        put_single = _PUT_SINGLE_RE.match(directive)
        put_before = _PUT_BEFORE_RE.match(directive)
        put_after = _PUT_AFTER_RE.match(directive)
        cut_range = _CUT_RANGE_RE.match(directive)
        cut_single = _CUT_SINGLE_RE.match(directive)

        if cut_range is not None:
            current_ops.append(_TagOp(kind="cut", start=int(cut_range.group("start")), end=int(cut_range.group("end"))))
            idx += 1
            continue
        if cut_single is not None:
            line_no = int(cut_single.group("line"))
            current_ops.append(_TagOp(kind="cut", start=line_no, end=line_no))
            idx += 1
            continue

        if put_range is not None:
            op_kind: Literal["replace", "insert_before", "insert_after"] = "replace"
            start_no = int(put_range.group("start"))
            end_no = int(put_range.group("end"))
        elif put_single is not None:
            op_kind = "replace"
            start_no = int(put_single.group("line"))
            end_no = start_no
        elif put_before is not None:
            op_kind = "insert_before"
            start_no = int(put_before.group("line"))
            end_no = start_no
        elif put_after is not None:
            op_kind = "insert_after"
            start_no = int(put_after.group("line"))
            end_no = start_no
        else:
            return _failure(
                "tag_edit",
                f"tag_edit unrecognized directive on line {idx + 1}: {directive!r}",
                kind="tool_input_mismatch",
                reason="invalid_syntax",
                guidance="Use `PUT N.=M:`, `PUT N:`, `PUT <N:`, `PUT >N:`, `CUT N.=M`, or `CUT N`.",
            )

        idx += 1
        new_lines: list[str] = []
        while idx < len(lines) and lines[idx].startswith("+"):
            new_lines.append(lines[idx][1:])
            idx += 1
        if not new_lines:
            return _failure(
                "tag_edit",
                f"tag_edit directive `{directive}` requires at least one `+` line.",
                kind="tool_input_mismatch",
                reason="invalid_syntax",
                guidance="Prefix every replacement/inserted line with `+`, or use `CUT N.=M` to delete lines.",
            )
        current_ops.append(_TagOp(kind=op_kind, start=start_no, end=end_no, new_lines=tuple(new_lines)))

    err = flush()
    if err is not None:
        return err
    if not blocks:
        return _failure(
            "tag_edit",
            "tag_edit input contained no `[path#4HEX]` file blocks.",
            kind="tool_input_mismatch",
            reason="invalid_syntax",
            guidance="Provide at least one `[path#4HEX]` block with PUT/CUT operations.",
        )
    return tuple(blocks)


def _apply_tag_ops(doc: _TextDoc, ops: Sequence[_TagOp]) -> list[str] | ToolFailure:
    line_count = len(doc.lines)
    slices: list[tuple[int, int, tuple[str, ...]]] = []
    for op in ops:
        if op.kind in {"replace", "cut"}:
            if op.start < 1 or op.end < op.start or op.end > line_count:
                return _failure(
                    "tag_edit",
                    f"tag_edit line range {op.start}..{op.end} is out of bounds for {doc.display_path} ({line_count} line(s)).",
                    kind="tool_input_mismatch",
                    reason="line_out_of_range",
                    guidance="Re-check 1-based line numbers from `tagged_read` and ensure 1 <= start <= end <= line_count.",
                    details={"path": doc.display_path, "start": op.start, "end": op.end, "line_count": line_count},
                )
            slices.append((op.start - 1, op.end, op.new_lines))
        elif op.kind == "insert_before":
            if op.start < 1 or op.start > line_count + 1:
                return _failure(
                    "tag_edit",
                    f"tag_edit insert anchor `<{op.start}` is out of bounds for {doc.display_path} ({line_count} line(s)).",
                    kind="tool_input_mismatch",
                    reason="line_out_of_range",
                    guidance="Use `PUT <N:` with 1 <= N <= line_count + 1.",
                    details={"path": doc.display_path, "line": op.start, "line_count": line_count},
                )
            slices.append((op.start - 1, op.start - 1, op.new_lines))
        else:
            if op.start < 0 or op.start > line_count:
                return _failure(
                    "tag_edit",
                    f"tag_edit insert anchor `>{op.start}` is out of bounds for {doc.display_path} ({line_count} line(s)).",
                    kind="tool_input_mismatch",
                    reason="line_out_of_range",
                    guidance="Use `PUT >N:` with 0 <= N <= line_count.",
                    details={"path": doc.display_path, "line": op.start, "line_count": line_count},
                )
            slices.append((op.start, op.start, op.new_lines))

    ordered = sorted(slices, key=lambda item: (item[0], item[1]))
    for idx in range(len(ordered) - 1):
        cur_start, cur_end, _ = ordered[idx]
        next_start, next_end, _ = ordered[idx + 1]
        if cur_end > next_start or (cur_start == next_start and cur_end == next_end):
            return _failure(
                "tag_edit",
                f"tag_edit contains overlapping operations in {doc.display_path}.",
                kind="tool_input_mismatch",
                reason="overlapping_edits",
                guidance="Combine overlapping PUT/CUT edits into non-overlapping operations.",
                details={"path": doc.display_path},
            )

    updated = list(doc.lines)
    for start_idx, end_idx, new_lines in reversed(ordered):
        updated[start_idx:end_idx] = list(new_lines)
    return updated


class _TagEditArgs(Arguments):
    input: str = Field(
        min_length=1,
        description=(
            "Tagged line-edit script:\n"
            "[path#4HEX]\n"
            "PUT N.=M:\n"
            "+replacement line\n"
            "(also supports PUT N:, PUT <N: insert before, PUT >N: insert after, CUT N.=M, CUT N)."
        ),
    )


class TagEditTool(PydanticTool[_TagEditArgs]):
    args_model = _TagEditArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="tag_edit",
        description=(
            "Apply whole-file tag-verified line edits using `[path#4HEX]` from `tagged_read` "
            "with `PUT N.=M:` / `PUT <N:` / `PUT >N:` / `CUT N.=M`. Preserves CRLF/LF and BOM; atomic preflight."
        ),
        effects=frozenset({ToolEffect.WRITE}),
    )

    def invoke_args(self, args: _TagEditArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        del services
        workspace = context.require_workspace()
        blocks = _parse_tag_edit_input(args.input)
        if isinstance(blocks, ToolFailure):
            return blocks

        seen_paths: set[Path] = set()
        prepared: list[_PreparedFile] = []
        total_ops = 0
        for block in blocks:
            resolved = _resolve_existing_file(workspace, block.path, "tag_edit")
            if isinstance(resolved, ToolFailure):
                return resolved
            path, display_path = resolved
            if path in seen_paths:
                return _failure(
                    "tag_edit",
                    f"tag_edit received duplicate file block for {display_path}.",
                    kind="tool_input_mismatch",
                    reason="duplicate_file_block",
                    guidance="Group all PUT/CUT operations for one file under a single `[path#4HEX]` header.",
                    details={"path": display_path},
                )
            seen_paths.add(path)

            doc = _load_doc(path, display_path, "tag_edit")
            if isinstance(doc, ToolFailure):
                return doc
            actual_tag = _short_tag(doc.raw)
            if block.tag != actual_tag:
                return _failure(
                    "tag_edit",
                    f"tag_edit rejected stale snapshot tag for {display_path}: expected #{block.tag}, current file tag is #{actual_tag}.",
                    kind="stale_edit",
                    reason="snapshot_tag_mismatch",
                    guidance="Call `tagged_read` again to get the current `[path#4HEX]` tag and line numbers before retrying.",
                    details={"path": display_path, "expected_tag": block.tag, "actual_tag": actual_tag},
                )
            updated = _apply_tag_ops(doc, block.ops)
            if isinstance(updated, ToolFailure):
                return updated
            final_text, final_bytes = _render_doc(doc, updated)
            diff_text = summarize_diff(path=display_path, before=doc.text, after=final_text)[0]
            prepared.append(
                _PreparedFile(
                    doc=doc,
                    final_bytes=final_bytes,
                    result=_FileEditResult(
                        path=display_path,
                        byte_count=len(final_bytes),
                        content_hash=hashlib.sha256(final_bytes).hexdigest(),
                        snapshot_tag=_short_tag(final_bytes),
                        diff=diff_text,
                    ),
                )
            )
            total_ops += len(block.ops)

        return _commit_prepared("tag_edit", prepared, context, f"Applied {total_ops} tag edit(s) across {len(prepared)} file(s).")


def create_snapshot_tag_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    del config
    return Plugin(tools=(TaggedReadTool(), TagEditTool()))


# ---------------------------------------------------------------------------
# Arm 2: apply_patch (Codex V4A-style `*** Begin Patch` ... `*** End Patch`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PatchHunk:
    hint: str | None
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    at_eof: bool = False


@dataclass(frozen=True, slots=True)
class _PatchFileSection:
    path: str
    hunks: tuple[_PatchHunk, ...]


def _parse_apply_patch(raw_patch: str) -> tuple[_PatchFileSection, ...] | ToolFailure:
    if len(raw_patch.encode("utf-8")) > MAX_MUTATION_CONTENT_BYTES:
        return _failure(
            "apply_patch",
            f"apply_patch input exceeds {MAX_MUTATION_CONTENT_BYTES} bytes limit.",
            kind="tool_input_mismatch",
            reason="input_too_large",
            guidance="Split the patch into smaller apply_patch calls.",
        )
    lines = normalize_line_endings(raw_patch).removesuffix("\n").split("\n")
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    end = len(lines) - 1
    while end >= start and not lines[end].strip():
        end -= 1
    if start > end or lines[start].rstrip(" \t") != _BEGIN_PATCH or lines[end].rstrip(" \t") != _END_PATCH:
        return _failure(
            "apply_patch",
            "apply_patch requires `*** Begin Patch` first and `*** End Patch` last.",
            kind="tool_input_mismatch",
            reason="invalid_patch_envelope",
            guidance="Wrap file sections in `*** Begin Patch` and `*** End Patch`.",
        )

    sections: list[_PatchFileSection] = []
    idx = start + 1
    while idx < end:
        line = lines[idx].rstrip(" \t")
        if not line:
            idx += 1
            continue
        if not line.startswith(_UPDATE_FILE_PREFIX):
            return _failure(
                "apply_patch",
                f"apply_patch unsupported or unexpected header on line {idx + 1}: {line!r}",
                kind="tool_input_mismatch",
                reason="invalid_patch_header",
                guidance="Use `*** Update File: <workspace-relative-path>` sections.",
            )
        rel_path = line[len(_UPDATE_FILE_PREFIX) :].strip()
        if not rel_path:
            return _failure(
                "apply_patch",
                f"apply_patch missing file path on line {idx + 1}.",
                kind="tool_input_mismatch",
                reason="invalid_patch_header",
                guidance="Provide a workspace-relative path after `*** Update File: `.",
            )
        idx += 1
        hunks: list[_PatchHunk] = []
        while idx < end:
            cur = lines[idx].rstrip(" \t")
            if not cur:
                idx += 1
                continue
            if cur.startswith("*** "):
                break
            if not cur.startswith("@@"):
                return _failure(
                    "apply_patch",
                    f"apply_patch expected `@@` hunk header in {rel_path} on line {idx + 1}, got: {cur!r}",
                    kind="tool_input_mismatch",
                    reason="invalid_hunk_header",
                    guidance="Start each hunk with `@@` (optionally followed by an anchor line).",
                )
            raw_hint = cur[2:].strip()
            hint = None if (not raw_hint or _UNIFIED_HUNK_HEADER_RE.match(raw_hint)) else raw_hint
            idx += 1
            old_lines: list[str] = []
            new_lines: list[str] = []
            at_eof = False
            while idx < end:
                body_line = lines[idx]
                stripped_body = body_line.rstrip(" \t")
                if stripped_body == _END_OF_FILE:
                    at_eof = True
                    idx += 1
                    break
                if stripped_body.startswith("@@") or stripped_body.startswith("*** "):
                    break
                if body_line == "":
                    # Allow blank separator lines only immediately before the next hunk/section header.
                    look = idx + 1
                    while look < end and lines[look] == "":
                        look += 1
                    if look >= end or lines[look].rstrip(" \t").startswith(("@@", "*** ")):
                        idx = look
                        break
                    return _failure(
                        "apply_patch",
                        f"apply_patch encountered unprefixed blank line inside hunk for {rel_path} on line {idx + 1}.",
                        kind="tool_input_mismatch",
                        reason="invalid_hunk_line",
                        guidance="Prefix blank context lines inside a hunk with a single leading space `' '`.",
                    )
                prefix = body_line[0]
                if prefix == " ":
                    old_lines.append(body_line[1:])
                    new_lines.append(body_line[1:])
                elif prefix == "-":
                    old_lines.append(body_line[1:])
                elif prefix == "+":
                    new_lines.append(body_line[1:])
                else:
                    return _failure(
                        "apply_patch",
                        f"apply_patch invalid hunk prefix {prefix!r} in {rel_path} on line {idx + 1}.",
                        kind="tool_input_mismatch",
                        reason="invalid_hunk_line",
                        guidance="Prefix every hunk line with `' '` (context), `'-'` (remove), or `'+'` (add).",
                    )
                idx += 1
            if not old_lines:
                return _failure(
                    "apply_patch",
                    f"apply_patch hunk #{len(hunks) + 1} in {rel_path} has no context or removed lines.",
                    kind="tool_input_mismatch",
                    reason="empty_hunk_context",
                    guidance="Include at least one context (`' '`) or removed (`'-'`) line in every hunk.",
                )
            hunks.append(_PatchHunk(hint=hint, old_lines=tuple(old_lines), new_lines=tuple(new_lines), at_eof=at_eof))

        if not hunks:
            return _failure(
                "apply_patch",
                f"apply_patch section for {rel_path} contains no hunks.",
                kind="tool_input_mismatch",
                reason="empty_file_section",
                guidance="Add at least one `@@` hunk under each `*** Update File:` header.",
            )
        sections.append(_PatchFileSection(path=rel_path, hunks=tuple(hunks)))

    if not sections:
        return _failure(
            "apply_patch",
            "apply_patch contains no `*** Update File:` sections.",
            kind="tool_input_mismatch",
            reason="empty_patch",
            guidance="Add at least one `*** Update File: <path>` section inside the patch.",
        )
    return tuple(sections)


def _format_context_hint(file_lines: Sequence[str], old_lines: Sequence[str]) -> str:
    if not file_lines:
        return "Nearest file content: (file is empty)"
    m = len(old_lines)
    max_start = len(file_lines) - m
    if max_start < 0:
        lo, hi = 0, len(file_lines)
    elif max_start > 500:
        first_key = old_lines[0].strip()
        candidate_indices = [i for i in range(max_start + 1) if first_key and file_lines[i].strip() == first_key]
        if not candidate_indices:
            candidate_indices = list(range(0, max_start + 1, max(1, max_start // 200)))
        best_idx = candidate_indices[0]
        best_ratio = -1.0
        target = "\n".join(old_lines)
        for idx in candidate_indices:
            window = "\n".join(file_lines[idx : idx + m])
            ratio = difflib.SequenceMatcher(None, target, window).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_idx = idx
        lo = max(0, best_idx - 2)
        hi = min(len(file_lines), best_idx + m + 2)
    else:
        best_idx = 0
        best_ratio = -1.0
        target = "\n".join(old_lines)
        for idx in range(max_start + 1):
            window = "\n".join(file_lines[idx : idx + m])
            if difflib.SequenceMatcher(None, target, window).quick_ratio() > best_ratio:
                ratio = difflib.SequenceMatcher(None, target, window).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_idx = idx
        lo = max(0, best_idx - 2)
        hi = min(len(file_lines), best_idx + m + 2)

    snippet = [f"  {line_no}: {file_lines[line_no - 1]}" for line_no in range(lo + 1, hi + 1)]
    return f"Nearest file content (lines {lo + 1}-{hi}):\n" + "\n".join(snippet)


def _match_patch_hunk(display_path: str, file_lines: Sequence[str], hunk: _PatchHunk, hunk_num: int, cursor: int) -> int | ToolFailure:
    old = hunk.old_lines
    m = len(old)
    max_start = len(file_lines) - m
    matches = [idx for idx in range(cursor, max_start + 1) if tuple(file_lines[idx : idx + m]) == old] if max_start >= cursor else []

    if hunk.at_eof:
        if max_start >= cursor and tuple(file_lines[max_start : max_start + m]) == old:
            return max_start
        matches = []

    if len(matches) > 1 and hunk.hint is not None:
        hint_pos = next(
            (i for i in range(cursor, len(file_lines)) if file_lines[i] == hunk.hint or file_lines[i].strip() == hunk.hint),
            None,
        )
        if hint_pos is not None:
            narrowed = [idx for idx in matches if idx >= hint_pos]
            if narrowed:
                matches = [narrowed[0]] if len(narrowed) == 1 or narrowed[0] == hint_pos else narrowed

    if len(matches) == 1:
        return matches[0]

    if len(matches) > 1:
        line_nums = [idx + 1 for idx in matches]
        return _failure(
            "apply_patch",
            f"apply_patch hunk #{hunk_num} in {display_path} is ambiguous (matches at lines {line_nums}).",
            kind="tool_input_mismatch",
            reason="ambiguous_hunk_context",
            guidance="Include more surrounding context lines or an `@@ <unique header>` anchor so the hunk matches exactly once.",
            details={"path": display_path, "hunk": hunk_num, "matching_lines": line_nums},
        )

    earlier = [idx + 1 for idx in range(0, min(cursor, max_start + 1)) if tuple(file_lines[idx : idx + m]) == old] if max_start >= 0 else []
    order_note = f" Found matching text earlier at line(s) {earlier}; order hunks top-to-bottom." if earlier else ""
    hint_block = _format_context_hint(file_lines, old)
    return _failure(
        "apply_patch",
        f"apply_patch failed to match hunk #{hunk_num} in {display_path}.{order_note}\n{hint_block}",
        kind="tool_input_mismatch",
        reason="context_mismatch",
        guidance="Re-read the nearby lines shown above and retry with exact context (including indentation and trailing spaces).",
        details={"path": display_path, "hunk": hunk_num},
    )


class _ApplyPatchArgs(Arguments):
    patch: str = Field(
        min_length=1,
        description=("Codex V4A-style patch:\n*** Begin Patch\n*** Update File: path/to/file\n@@\n context\n-old\n+new\n*** End Patch"),
    )


class ApplyPatchTool(PydanticTool[_ApplyPatchArgs]):
    args_model = _ApplyPatchArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="apply_patch",
        description=(
            "Apply a Codex V4A-style `*** Begin Patch` / `*** Update File:` / `@@` / `-old` / `+new` / `*** End Patch` "
            "patch atomically across one or more workspace files. Preserves CRLF/LF and BOM."
        ),
        effects=frozenset({ToolEffect.WRITE}),
    )

    def invoke_args(self, args: _ApplyPatchArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        del services
        workspace = context.require_workspace()
        sections = _parse_apply_patch(args.patch)
        if isinstance(sections, ToolFailure):
            return sections

        docs_by_path: dict[Path, _TextDoc] = {}
        staged_lines: dict[Path, list[str]] = {}
        cursors: dict[Path, int] = {}
        total_hunks = 0
        for section in sections:
            resolved = _resolve_existing_file(workspace, section.path, "apply_patch")
            if isinstance(resolved, ToolFailure):
                return resolved
            path, display_path = resolved
            if path not in docs_by_path:
                doc = _load_doc(path, display_path, "apply_patch")
                if isinstance(doc, ToolFailure):
                    return doc
                docs_by_path[path] = doc
                staged_lines[path] = list(doc.lines)
                cursors[path] = 0

            lines_buf = staged_lines[path]
            cursor = cursors[path]
            for hunk_num, hunk in enumerate(section.hunks, start=1):
                match_idx = _match_patch_hunk(display_path, lines_buf, hunk, hunk_num, cursor)
                if isinstance(match_idx, ToolFailure):
                    return match_idx
                lines_buf[match_idx : match_idx + len(hunk.old_lines)] = list(hunk.new_lines)
                cursor = match_idx + len(hunk.new_lines)
                total_hunks += 1
            cursors[path] = cursor

        prepared: list[_PreparedFile] = []
        for path, doc in docs_by_path.items():
            final_text, final_bytes = _render_doc(doc, staged_lines[path])
            diff_text = summarize_diff(path=doc.display_path, before=doc.text, after=final_text)[0]
            prepared.append(
                _PreparedFile(
                    doc=doc,
                    final_bytes=final_bytes,
                    result=_FileEditResult(
                        path=doc.display_path,
                        byte_count=len(final_bytes),
                        content_hash=hashlib.sha256(final_bytes).hexdigest(),
                        snapshot_tag=_short_tag(final_bytes),
                        diff=diff_text,
                    ),
                )
            )

        return _commit_prepared("apply_patch", prepared, context, f"Applied {total_hunks} patch hunk(s) across {len(prepared)} file(s).")


def create_apply_patch_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    del config
    return Plugin(tools=(ApplyPatchTool(),))


# ---------------------------------------------------------------------------
# Temp plugin writer used by evals/edit_bench.py
# ---------------------------------------------------------------------------


def write_eval_arm_plugin(root: Path, arm: EvalPluginArm) -> tuple[str, Path]:
    """Write a minimal temp plugin package delegating to this module's eval-only factory."""
    plugin_id = f"eval_{arm}"
    factory_name = f"create_{arm}_plugin"
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    source_path = json.dumps(str(Path(__file__).resolve()))
    (pkg / "__init__.py").write_text(
        f"""\
import importlib.util
import sys
from pathlib import Path

from voidcode.sdk import Plugin

_MODULE_NAME = "evals._edit_arms"
_MODULE_PATH = Path({source_path})


def _load_module():
    mod = sys.modules.get(_MODULE_NAME)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load eval arm module from {{_MODULE_PATH}}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def create_plugin(config=None) -> Plugin:
    return _load_module().{factory_name}(config)
""",
        encoding="utf-8",
    )
    return plugin_id, pkg


__all__ = [
    "ApplyPatchTool",
    "EvalPluginArm",
    "TagEditTool",
    "TaggedReadTool",
    "create_apply_patch_plugin",
    "create_snapshot_tag_plugin",
    "write_eval_arm_plugin",
]
