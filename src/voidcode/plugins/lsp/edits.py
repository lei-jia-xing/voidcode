"""Atomic LSP WorkspaceEdit planning, rollback-safe execution, and completeness checks."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voidcode.capabilities.atomic_file import replace_file
from voidcode.capabilities.files.paths import (
    MAX_MUTATION_CONTENT_BYTES,
    is_default_ignored,
    line_ending_kinds,
    normalize_line_endings,
    summarize_diff,
    to_display_path,
)
from voidcode.capabilities.files.range_edit import position_to_offset
from voidcode.capabilities.workspace_queries import PositionEncoding
from voidcode.sdk.tools import Change

from .protocol import path_from_file_uri

_MAX_LEXICAL_SCAN_FILES = 500
_MAX_LEXICAL_FILE_BYTES = 512 * 1024
_EXAMPLE_LIMIT = 5


@dataclass(frozen=True, slots=True)
class WorkspaceTextOp:
    kind: Literal["text"]
    uri: str
    edits: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class WorkspaceFileOp:
    kind: Literal["create", "delete"]
    uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False
    recursive: bool = False
    ignore_if_not_exists: bool = False


@dataclass(frozen=True, slots=True)
class WorkspaceRenameOp:
    kind: Literal["rename"]
    old_uri: str
    new_uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False


type WorkspaceEditOp = WorkspaceTextOp | WorkspaceFileOp | WorkspaceRenameOp


@dataclass(frozen=True, slots=True)
class LspEditFileDiff:
    """Unified diff summary for one LSP text edit within the mutation byte budget."""

    path: str
    additions: int
    deletions: int
    diff: str

    def as_payload(self) -> dict[str, object]:
        return {
            "path": self.path,
            "additions": self.additions,
            "deletions": self.deletions,
            "diff": self.diff,
        }


@dataclass(frozen=True, slots=True)
class WorkspaceEditApplication:
    """Committed summary, typed Change observations, and touched file sets."""

    applied: tuple[str, ...]
    changes: tuple[Change, ...]
    touched_paths: tuple[Path, ...]
    deleted_paths: tuple[Path, ...]
    edited_lines_by_path: dict[Path, set[int]]
    files: tuple[LspEditFileDiff, ...] = ()


def resolve_workspace_file_uri(uri: str, workspace_root: Path) -> tuple[Path, str]:
    """Resolve one LSP ``file://`` URI strictly inside ``workspace_root`` without following symlink leaves."""
    raw = path_from_file_uri(uri)
    if raw is None:
        raise ValueError(f"LSP workspace edit requires a file:// URI, got {uri!r}")
    root = workspace_root.resolve()
    raw_abs = raw if raw.is_absolute() else (root / raw)
    # Check symlink components inside workspace before final resolve where leaf exists.
    if raw_abs.is_symlink():
        raise ValueError(f"LSP edit refuses symlink target: {uri}")
    resolved = raw_abs.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"LSP edit path escapes workspace: {uri}")
    display = to_display_path(resolved, root)
    return resolved, display


def _extract_range(edit: Mapping[str, object], *, file_path: str) -> tuple[int, int, int, int, str]:
    if edit.get("insertTextFormat") == 2:
        raise ValueError("snippet-formatted LSP text edits (insertTextFormat=2) are unsupported")
    rng = edit.get("range")
    new_text = edit.get("newText")
    if not isinstance(rng, Mapping) or not isinstance(new_text, str):
        raise ValueError(f"malformed LSP TextEdit for {file_path}")
    start = rng.get("start")
    end = rng.get("end")
    if not isinstance(start, Mapping) or not isinstance(end, Mapping):
        raise ValueError(f"malformed LSP TextEdit range for {file_path}")
    s_line = start.get("line")
    s_char = start.get("character")
    e_line = end.get("line")
    e_char = end.get("character")
    for name, val in (("start.line", s_line), ("start.character", s_char), ("end.line", e_line), ("end.character", e_char)):
        if type(val) is not int or val < 0:
            raise ValueError(f"LSP TextEdit {name} must be a non-negative integer for {file_path}")
    assert isinstance(s_line, int) and isinstance(s_char, int) and isinstance(e_line, int) and isinstance(e_char, int)
    if (e_line, e_char) < (s_line, s_char):
        raise ValueError(f"LSP TextEdit end precedes start in {file_path}: {s_line + 1}:{s_char + 1}-{e_line + 1}:{e_char + 1}")
    return s_line, s_char, e_line, e_char, new_text


def sort_and_validate_text_edits(
    edits: Sequence[Mapping[str, object]],
    *,
    content: str,
    file_path: str,
    encoding: PositionEncoding = "utf-16",
) -> tuple[list[tuple[int, int, str]], set[int]]:
    """Validate and resolve 0-based LSP TextEdits against ``content`` into sorted non-overlapping string spans."""
    lf = normalize_line_endings(content)
    lines = lf.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)

    resolved: list[tuple[int, int, str, int, int, int]] = []
    touched_lines: set[int] = set()
    for index, edit in enumerate(edits):
        s_line, s_char, e_line, e_char, new_text = _extract_range(edit, file_path=file_path)
        if s_line >= len(lines):
            raise ValueError(f"LSP TextEdit start line {s_line + 1} is out of bounds for {file_path} ({len(lines)} lines)")
        if e_line >= len(lines):
            # Allow sentinel end line pointing right after trailing newline when char==0 and e_line==len(lines).
            if e_line == len(lines) and e_char == 0:
                end_offset = len(lf)
            else:
                raise ValueError(f"LSP TextEdit end line {e_line + 1} is out of bounds for {file_path} ({len(lines)} lines)")
        else:
            end_offset = starts[e_line] + position_to_offset(
                lines[e_line],
                e_char + 1,
                encoding=encoding,
                file_path=file_path,
                line_number=e_line + 1,
                clamp_end=True,
            )
        start_offset = starts[s_line] + position_to_offset(
            lines[s_line],
            s_char + 1,
            encoding=encoding,
            file_path=file_path,
            line_number=s_line + 1,
            clamp_end=True,
        )
        if end_offset < start_offset:
            raise ValueError(f"LSP TextEdit range resolved backwards in {file_path}")
        resolved.append((start_offset, end_offset, normalize_line_endings(new_text), index, s_line + 1, e_line + 1))

    # Reverse-sort for bottom-to-top application; identical start/end collapse idempotently if identical new_text.
    descending = sorted(resolved, key=lambda item: (-item[0], -item[1], -item[3]))
    unique: list[tuple[int, int, str, int, int]] = []
    for start_off, end_off, new_text, _idx, s_line_1, e_line_1 in descending:
        if unique:
            prev_s, prev_e, prev_txt, _, _ = unique[-1]
            if start_off != end_off and prev_s == start_off and prev_e == end_off and prev_txt == new_text:
                continue
        unique.append((start_off, end_off, new_text, s_line_1, e_line_1))

    for idx in range(len(unique) - 1):
        later_s = unique[idx][0]
        ls1 = unique[idx][3]
        earlier_e = unique[idx + 1][1]
        ee1 = unique[idx + 1][4]
        if earlier_e > later_s:
            raise ValueError(f"overlapping LSP edits around lines {ee1} and {ls1} in {file_path}")

    for _s, _e, new_text, s_line_1, e_line_1 in unique:
        end_span = max(e_line_1, s_line_1 + new_text.count("\n"))
        for line_no in range(s_line_1, end_span + 1):
            touched_lines.add(line_no)

    return [(s, e, txt) for s, e, txt, _s1, _e1 in unique], touched_lines


def apply_text_edits_to_string(
    content: str,
    edits: Sequence[Mapping[str, object]],
    *,
    file_path: str,
    encoding: PositionEncoding = "utf-16",
) -> tuple[str, set[int]]:
    """Apply validated bottom-to-top LSP text edits to ``content``, preserving line endings."""
    spans, touched_lines = sort_and_validate_text_edits(edits, content=content, file_path=file_path, encoding=encoding)
    endings = line_ending_kinds(content)
    preferred_ending = next(iter(endings)) if len(endings) == 1 else "\n"
    lf = normalize_line_endings(content)
    for start_off, end_off, new_text in spans:
        lf = lf[:start_off] + new_text + lf[end_off:]
    rendered = lf.replace("\n", preferred_ending) if preferred_ending != "\n" else lf
    return rendered, touched_lines


def plan_document_changes(workspace_edit: Mapping[str, object]) -> tuple[WorkspaceEditOp, ...]:
    """Plan ordered workspace edit operations, flushing text edits before resource ops."""
    document_changes = workspace_edit.get("documentChanges")
    if isinstance(document_changes, list):
        ops: list[WorkspaceEditOp] = []
        pending: dict[str, list[dict[str, object]]] = {}

        def _flush_uri(uri: str) -> None:
            queued = pending.pop(uri, None)
            if queued:
                ops.append(WorkspaceTextOp("text", uri, tuple(queued)))

        def _flush_subtree(uri: str) -> None:
            prefix = uri if uri.endswith("/") else f"{uri}/"
            matching = [candidate for candidate in list(pending) if candidate == uri or candidate.startswith(prefix)]
            for candidate in matching:
                _flush_uri(candidate)

        for entry in document_changes:
            if not isinstance(entry, Mapping):
                raise ValueError("documentChanges entries must be objects")
            kind = entry.get("kind")
            if kind in {"create", "rename", "delete"}:
                options = entry.get("options")
                opts = options if isinstance(options, Mapping) else {}
                if kind == "create":
                    uri = entry.get("uri")
                    if not isinstance(uri, str) or not uri:
                        raise ValueError("create documentChange requires uri")
                    _flush_uri(uri)
                    ops.append(
                        WorkspaceFileOp(
                            "create",
                            uri,
                            overwrite=bool(opts.get("overwrite", False)),
                            ignore_if_exists=bool(opts.get("ignoreIfExists", False)),
                        )
                    )
                elif kind == "rename":
                    old_uri = entry.get("oldUri")
                    new_uri = entry.get("newUri")
                    if not isinstance(old_uri, str) or not old_uri or not isinstance(new_uri, str) or not new_uri:
                        raise ValueError("rename documentChange requires oldUri and newUri")
                    _flush_subtree(old_uri)
                    _flush_subtree(new_uri)
                    ops.append(
                        WorkspaceRenameOp(
                            "rename",
                            old_uri,
                            new_uri,
                            overwrite=bool(opts.get("overwrite", False)),
                            ignore_if_exists=bool(opts.get("ignoreIfExists", False)),
                        )
                    )
                else:
                    uri = entry.get("uri")
                    if not isinstance(uri, str) or not uri:
                        raise ValueError("delete documentChange requires uri")
                    _flush_subtree(uri)
                    ops.append(
                        WorkspaceFileOp(
                            "delete",
                            uri,
                            recursive=bool(opts.get("recursive", False)),
                            ignore_if_not_exists=bool(opts.get("ignoreIfNotExists", False)),
                        )
                    )
                continue
            text_doc = entry.get("textDocument")
            edits = entry.get("edits")
            if not isinstance(text_doc, Mapping) or not isinstance(text_doc.get("uri"), str) or not isinstance(edits, list):
                raise ValueError("TextDocumentEdit requires textDocument.uri and edits list")
            uri_str = text_doc["uri"]
            clean_edits = [dict(item) for item in edits if isinstance(item, Mapping)]
            if clean_edits:
                pending.setdefault(uri_str, []).extend(clean_edits)

        for uri_str in list(pending):
            _flush_uri(uri_str)
        return tuple(ops)

    changes_map = workspace_edit.get("changes")
    if isinstance(changes_map, Mapping):
        ops = []
        for raw_uri, raw_edits in changes_map.items():
            if not isinstance(raw_uri, str) or not isinstance(raw_edits, list):
                raise ValueError("WorkspaceEdit.changes must map URI strings to edit lists")
            clean_edits = [dict(item) for item in raw_edits if isinstance(item, Mapping)]
            if clean_edits:
                ops.append(WorkspaceTextOp("text", raw_uri, tuple(clean_edits)))
        return tuple(ops)

    raise ValueError("WorkspaceEdit must provide 'changes' or 'documentChanges'")


def _snapshot_path(snapshots: dict[Path, tuple[bool, bytes | None]], path: Path) -> None:
    if path in snapshots:
        return
    if path.exists():
        if path.is_file():
            snapshots[path] = (True, path.read_bytes())
        else:
            snapshots[path] = (True, None)
    else:
        snapshots[path] = (False, None)


def _rollback_snapshots(snapshots: Mapping[Path, tuple[bool, bytes | None]]) -> None:
    for target, (existed, original_bytes) in reversed(list(snapshots.items())):
        try:
            if not existed:
                if target.is_file() or target.is_symlink():
                    target.unlink(missing_ok=True)
                elif target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
            elif original_bytes is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                current = target.read_bytes() if target.is_file() and not target.is_symlink() else None
                replace_file(target, original_bytes, expected_content=current)
        except OSError:
            pass


def _validate_expected_hashes(workspace_root: Path, expected_hashes: Mapping[str, str] | None) -> None:
    if not expected_hashes:
        return
    root = workspace_root.resolve()
    for rel_path, expected_hash in expected_hashes.items():
        resolved = (root / rel_path).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"expected_hashes path escapes workspace: {rel_path}")
        if not resolved.is_file():
            raise ValueError(f"stale_edit: expected existing file {rel_path} (hash {expected_hash}) no longer exists")
        actual_hash = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise ValueError(f"stale_edit: {rel_path} changed since LSP edit was planned (expected {expected_hash}, got {actual_hash})")


def apply_workspace_edit(
    workspace_edit: Mapping[str, object],
    *,
    workspace_root: Path,
    expected_hashes: Mapping[str, str] | None = None,
    encoding_by_path: Mapping[str, PositionEncoding] | None = None,
) -> WorkspaceEditApplication:
    """Validate hashes & workspace containment, apply edits with atomic rollback on failure."""
    _validate_expected_hashes(workspace_root, expected_hashes)
    ops = plan_document_changes(workspace_edit)
    if not ops:
        return WorkspaceEditApplication(applied=(), changes=(), touched_paths=(), deleted_paths=(), edited_lines_by_path={})

    # Pre-flight resolve every referenced path cleanly before mutating any file.
    referenced_paths: dict[Path, str] = {}
    for op in ops:
        if isinstance(op, WorkspaceRenameOp):
            old_path, old_rel = resolve_workspace_file_uri(op.old_uri, workspace_root)
            new_path, new_rel = resolve_workspace_file_uri(op.new_uri, workspace_root)
            referenced_paths[old_path] = old_rel
            referenced_paths[new_path] = new_rel
        else:
            target_path, rel = resolve_workspace_file_uri(op.uri, workspace_root)
            referenced_paths[target_path] = rel

    # For pure legacy changes-map edits, validate all text edits before writing any byte.
    if not isinstance(workspace_edit.get("documentChanges"), list):
        for op in ops:
            if isinstance(op, WorkspaceTextOp):
                path, rel = resolve_workspace_file_uri(op.uri, workspace_root)
                if not path.is_file():
                    raise ValueError(f"LSP edit target does not exist: {rel}")
                content = path.read_bytes().decode("utf-8")
                enc = (encoding_by_path or {}).get(rel, "utf-16")
                sort_and_validate_text_edits(op.edits, content=content, file_path=rel, encoding=enc)

    snapshots: dict[Path, tuple[bool, bytes | None]] = {}
    applied: list[str] = []
    changes: list[Change] = []
    file_diffs: list[LspEditFileDiff] = []
    touched: list[Path] = []
    deleted: list[Path] = []
    edited_lines: dict[Path, set[int]] = {}

    try:
        for op in ops:
            if isinstance(op, WorkspaceTextOp):
                path, rel = resolve_workspace_file_uri(op.uri, workspace_root)
                if not path.is_file():
                    raise ValueError(f"LSP edit target does not exist: {rel}")
                _snapshot_path(snapshots, path)
                raw_before = path.read_bytes()
                original = raw_before.decode("utf-8")
                enc = (encoding_by_path or {}).get(rel, "utf-16")
                updated, lines_touched = apply_text_edits_to_string(original, op.edits, file_path=rel, encoding=enc)
                new_bytes = updated.encode("utf-8")
                replace_file(path, new_bytes, expected_content=raw_before)
                new_hash = hashlib.sha256(new_bytes).hexdigest()
                applied.append(f"Applied {len(op.edits)} edit(s) to {rel}")
                changes.append(Change(path=rel, operation="update", content_hash=new_hash))
                if updated != original and len(raw_before) <= MAX_MUTATION_CONTENT_BYTES and len(new_bytes) <= MAX_MUTATION_CONTENT_BYTES:
                    diff_text, additions, deletions = summarize_diff(path=rel, before=original, after=updated)
                    if diff_text:
                        file_diffs.append(LspEditFileDiff(path=rel, additions=additions, deletions=deletions, diff=diff_text))
                touched.append(path)
                edited_lines.setdefault(path, set()).update(lines_touched)

            elif isinstance(op, WorkspaceFileOp) and op.kind == "create":
                path, rel = resolve_workspace_file_uri(op.uri, workspace_root)
                _snapshot_path(snapshots, path)
                existed = path.exists()
                if existed:
                    if op.overwrite:
                        replace_file(path, b"", expected_content=snapshots[path][1])
                    elif op.ignore_if_exists:
                        continue
                    else:
                        raise ValueError(f"create target already exists: {rel}")
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with open(path, "xb"):
                        pass
                new_hash = hashlib.sha256(b"").hexdigest()
                applied.append(f"Created {rel}")
                changes.append(Change(path=rel, operation="update" if existed else "create", content_hash=new_hash))
                touched.append(path)

            elif isinstance(op, WorkspaceRenameOp):
                old_path, old_rel = resolve_workspace_file_uri(op.old_uri, workspace_root)
                new_path, new_rel = resolve_workspace_file_uri(op.new_uri, workspace_root)
                if not old_path.exists():
                    raise ValueError(f"rename source does not exist: {old_rel}")
                _snapshot_path(snapshots, old_path)
                _snapshot_path(snapshots, new_path)
                if old_path != new_path:
                    if new_path.exists():
                        if not op.overwrite:
                            if op.ignore_if_exists:
                                continue
                            raise ValueError(f"rename target already exists: {new_rel}")
                    new_path.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(old_path, new_path)
                new_hash = hashlib.sha256(new_path.read_bytes()).hexdigest() if new_path.is_file() else None
                applied.append(f"Renamed {old_rel} -> {new_rel}")
                changes.append(Change(path=new_rel, operation="move", old_path=old_rel, content_hash=new_hash))
                deleted.append(old_path)
                touched.append(new_path)

            elif isinstance(op, WorkspaceFileOp) and op.kind == "delete":
                path, rel = resolve_workspace_file_uri(op.uri, workspace_root)
                if not path.exists():
                    if op.ignore_if_not_exists:
                        continue
                    raise ValueError(f"delete target does not exist: {rel}")
                _snapshot_path(snapshots, path)
                if path.is_dir() and not path.is_symlink():
                    if op.recursive:
                        shutil.rmtree(path)
                    else:
                        path.rmdir()
                else:
                    path.unlink()
                applied.append(f"Deleted {rel}")
                changes.append(Change(path=rel, operation="delete"))
                deleted.append(path)
    except Exception:
        _rollback_snapshots(snapshots)
        raise

    return WorkspaceEditApplication(
        applied=tuple(applied),
        changes=tuple(changes),
        touched_paths=tuple(dict.fromkeys(touched)),
        deleted_paths=tuple(dict.fromkeys(deleted)),
        edited_lines_by_path=edited_lines,
        files=tuple(file_diffs),
    )


def missing_occurrences_note(
    symbol_name: str,
    *,
    workspace_root: Path,
    changed_paths: Sequence[Path],
    edited_lines_by_path: Mapping[Path, set[int]],
) -> str | None:
    """Warn if whole-word lexical occurrences of ``symbol_name`` remain unedited in matching files."""
    if not symbol_name or not re.fullmatch(r"[\w$]+", symbol_name):
        return None
    extensions = {p.suffix.lower() for p in changed_paths if p.suffix}
    if not extensions:
        return None
    pattern = re.compile(rf"(?<![\w$]){re.escape(symbol_name)}(?![\w$])")
    root = workspace_root.resolve()
    hits: list[tuple[str, int]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        dirnames[:] = sorted(d for d in dirnames if not is_default_ignored(rel_dir / d, is_directory=True))
        for filename in sorted(filenames):
            scanned += 1
            if scanned > _MAX_LEXICAL_SCAN_FILES:
                break
            candidate = Path(dirpath) / filename
            if candidate.suffix.lower() not in extensions:
                continue
            try:
                if candidate.stat().st_size > _MAX_LEXICAL_FILE_BYTES:
                    continue
                text = candidate.read_bytes().decode("utf-8")
            except OSError, UnicodeDecodeError:
                continue
            covered_lines = edited_lines_by_path.get(candidate.resolve(), set())
            rel = to_display_path(candidate, root)
            for line_no, line in enumerate(text.splitlines(), start=1):
                if line_no in covered_lines:
                    continue
                if pattern.search(line):
                    hits.append((rel, line_no))
        if scanned > _MAX_LEXICAL_SCAN_FILES:
            break
    if not hits:
        return None
    file_count = len({rel for rel, _ in hits})
    examples = ", ".join(f"{rel}:{line_no}" for rel, line_no in hits[:_EXAMPLE_LIMIT])
    return (
        f"Warning: {len(hits)} textual occurrence(s) of {symbol_name} in {file_count} file(s) "
        f"were not modified (comments/strings or unindexed files): {examples}"
    )
