"""LSP response formatting, workspace-edit preview/path extraction, and file-state snapshots."""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from .lsp_manager import LspManager
from .lsp_types import LspDocumentState, LspResponse


@enum.unique
class LspOperation(enum.Enum):
    DIAGNOSTICS = "textDocument/diagnostic"
    GO_TO_DEFINITION = "textDocument/definition"
    FIND_REFERENCES = "textDocument/references"
    RENAME = "textDocument/rename"
    CODE_ACTION = "textDocument/codeAction"
    WILL_RENAME_FILES = "workspace/willRenameFiles"
    HOVER = "textDocument/hover"
    DOCUMENT_SYMBOL = "textDocument/documentSymbol"
    WORKSPACE_SYMBOL = "workspace/symbol"
    GO_TO_IMPLEMENTATION = "textDocument/implementation"
    TYPE_DEFINITION = "textDocument/typeDefinition"
    DECLARATION = "textDocument/declaration"
    PREPARE_CALL_HIERARCHY = "textDocument/prepareCallHierarchy"
    INCOMING_CALLS = "callHierarchy/incomingCalls"
    OUTGOING_CALLS = "callHierarchy/outgoingCalls"


type LspToolOperation = Literal[
    "codeAction",
    "declaration",
    "diagnostics",
    "documentSymbol",
    "findReferences",
    "goToDefinition",
    "goToImplementation",
    "hover",
    "incomingCalls",
    "outgoingCalls",
    "rename",
    "typeDefinition",
    "willRenameFiles",
    "workspaceSymbol",
]
type WorkspaceEditKind = Literal["edit", "rename", "create", "delete"]

#: The one source for the accepted tool-operation names: schema enum and lookup both read it.
_LSP_OPERATIONS: dict[LspToolOperation, LspOperation] = {
    "codeAction": LspOperation.CODE_ACTION,
    "declaration": LspOperation.DECLARATION,
    "diagnostics": LspOperation.DIAGNOSTICS,
    "documentSymbol": LspOperation.DOCUMENT_SYMBOL,
    "findReferences": LspOperation.FIND_REFERENCES,
    "goToDefinition": LspOperation.GO_TO_DEFINITION,
    "goToImplementation": LspOperation.GO_TO_IMPLEMENTATION,
    "hover": LspOperation.HOVER,
    "incomingCalls": LspOperation.INCOMING_CALLS,
    "outgoingCalls": LspOperation.OUTGOING_CALLS,
    "rename": LspOperation.RENAME,
    "typeDefinition": LspOperation.TYPE_DEFINITION,
    "willRenameFiles": LspOperation.WILL_RENAME_FILES,
    "workspaceSymbol": LspOperation.WORKSPACE_SYMBOL,
}


def _document_state_result(
    response: LspResponse,
    *,
    document_state: LspDocumentState | None = None,
) -> tuple[dict[str, object] | None, str]:
    state = document_state or response.document_state
    if state is None:
        return None, f"Server position encoding: {response.position_encoding}; document synchronization unavailable."
    return (
        {
            "version": state.version,
            "content_hash": state.content_hash,
            "position_encoding": state.position_encoding,
        },
        f"Opened document version {state.version} (position encoding {state.position_encoding}; SHA-256 {state.content_hash}).",
    )


def _uri_to_rel_path(uri: str, workspace_root: Path) -> str:
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        try:
            file_path = Path(url2pathname(unquote(parsed.path)))
            return file_path.relative_to(workspace_root).as_posix()
        except ValueError, OSError:
            return unquote(parsed.path)
    return uri


@dataclass(frozen=True, slots=True)
class _WorkspaceEditItem:
    kind: WorkspaceEditKind
    path: str
    version_label: str | None = None
    edit: dict[str, object] | None = None
    target_path: str | None = None


def _workspace_edit_items(payload: dict[str, object], workspace_root: Path) -> tuple[_WorkspaceEditItem, ...]:
    """Flatten text edits and file-operation edits into one ordered preview list."""
    items: list[_WorkspaceEditItem] = []
    changes = payload.get("changes")
    if isinstance(changes, dict) and changes:
        for uri, edits in changes.items():
            if not isinstance(uri, str) or not isinstance(edits, list):
                continue
            relative_path = _uri_to_rel_path(uri, workspace_root)
            items.extend(_WorkspaceEditItem("edit", relative_path, None, edit) for edit in edits if isinstance(edit, dict))
        return tuple(items)

    document_changes = payload.get("documentChanges")
    if not isinstance(document_changes, list):
        return ()
    for document in document_changes:
        if not isinstance(document, dict):
            continue
        kind = document.get("kind")
        if kind == "rename":
            old_uri = document.get("oldUri")
            new_uri = document.get("newUri")
            if isinstance(old_uri, str) and isinstance(new_uri, str):
                items.append(
                    _WorkspaceEditItem(
                        "rename",
                        _uri_to_rel_path(old_uri, workspace_root),
                        target_path=_uri_to_rel_path(new_uri, workspace_root),
                    )
                )
            continue
        if kind == "create" or kind == "delete":
            uri = document.get("uri")
            if isinstance(uri, str):
                items.append(_WorkspaceEditItem("create" if kind == "create" else "delete", _uri_to_rel_path(uri, workspace_root)))
            continue
        text_document = document.get("textDocument", {})
        if not isinstance(text_document, dict):
            continue
        uri = text_document.get("uri")
        if not isinstance(uri, str):
            continue
        version = text_document.get("version")
        version_label = f" (document version {version})" if isinstance(version, int) and not isinstance(version, bool) else None
        edits = document.get("edits", [])
        if not isinstance(edits, list):
            continue
        relative_path = _uri_to_rel_path(uri, workspace_root)
        items.extend(_WorkspaceEditItem("edit", relative_path, version_label, edit) for edit in edits if isinstance(edit, dict))
    return tuple(items)


def _workspace_edit_paths(payload: dict[str, object], workspace_root: Path) -> tuple[str, ...]:
    """Every path a workspace edit names, including resource-operation targets."""
    paths: list[str] = []
    for item in _workspace_edit_items(payload, workspace_root):
        paths.append(item.path)
        if item.target_path is not None:
            paths.append(item.target_path)
    return tuple(dict.fromkeys(paths))


@cache
def _symbol_kind_names() -> dict[int, str]:
    from lsprotocol.types import SymbolKind

    return {kind.value: kind.name for kind in SymbolKind}


_SEVERITY_NAMES: dict[int, str] = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}


def _render_lsp_output(
    operation: LspOperation,
    payload: object,
    *,
    file_path: str,
    workspace_root: Path,
    line: int | None = None,
    character: int | None = None,
    new_name: str | None = None,
    query: str | None = None,
    offset: int = 1,
    limit: int = 50,
) -> tuple[str, int | None, bool]:
    """Render one bounded LSP result page and return its total item count."""
    start = offset - 1

    if operation == LspOperation.DIAGNOSTICS:
        if isinstance(payload, dict):
            if payload.get("kind") == "unchanged":
                return f"Diagnostics unchanged for {file_path}; the full item list was not included.", None, False
            raw_items = payload.get("items")
            items = raw_items if isinstance(raw_items, list) else []
        else:
            items = payload if isinstance(payload, list) else []
        count = len(items)
        if not count:
            return f"No diagnostics reported for {file_path}.", 0, False
        page = items[start : start + limit]
        if not page:
            return f"No diagnostics at offset {offset}; {count} total.", count, False
        lines = [f"Diagnostics for {file_path} ({count} issue{'s' if count != 1 else ''}):"]
        for diag in page:
            if not isinstance(diag, dict):
                continue
            rng = diag.get("range", {})
            point = rng.get("start", {}) if isinstance(rng, dict) else {}
            s_line = point.get("line", 0) + 1
            s_char = point.get("character", 0) + 1
            severity = _SEVERITY_NAMES.get(diag.get("severity", 1), "error")
            source = diag.get("source")
            code = diag.get("code")
            extra = f" ({source} {code})" if source or code else ""
            lines.append(f"  [{severity.upper()}] {s_line}:{s_char} - {diag.get('message', '')}{extra}")
        return "\n".join(lines), count, start + len(page) < count

    if operation in (
        LspOperation.GO_TO_DEFINITION,
        LspOperation.GO_TO_IMPLEMENTATION,
        LspOperation.TYPE_DEFINITION,
        LspOperation.DECLARATION,
        LspOperation.FIND_REFERENCES,
    ):
        label = {
            LspOperation.GO_TO_DEFINITION: "definition",
            LspOperation.GO_TO_IMPLEMENTATION: "implementation",
            LspOperation.TYPE_DEFINITION: "type definition",
            LspOperation.DECLARATION: "declaration",
            LspOperation.FIND_REFERENCES: "reference",
        }[operation]
        locations = payload if isinstance(payload, list) else ([payload] if payload else [])
        count = len(locations)
        if not count:
            return f"No {label} found for {file_path} at {line}:{character}.", 0, False
        page = locations[start : start + limit]
        if not page:
            return f"No {label} locations at offset {offset}; {count} total.", count, False
        lines = [f"{label.capitalize()} location(s) for {file_path}:{line}:{character}:"]
        for location in page:
            if not isinstance(location, dict):
                continue
            uri = location.get("uri") or location.get("targetUri", "")
            relative_path = _uri_to_rel_path(uri, workspace_root)
            rng = location.get("range") or location.get("targetSelectionRange") or location.get("targetRange", {})
            start_point = rng.get("start", {}) if isinstance(rng, dict) else {}
            end_point = rng.get("end", {}) if isinstance(rng, dict) else {}
            s_line = start_point.get("line", 0) + 1
            s_character = start_point.get("character", 0) + 1
            e_line = end_point.get("line", 0) + 1
            e_character = end_point.get("character", 0) + 1
            lines.append(f"  {relative_path}:{s_line}:{s_character}-{e_line}:{e_character}")
        return "\n".join(lines), count, start + len(page) < count

    if operation == LspOperation.HOVER:
        if not isinstance(payload, dict):
            return f"No hover information available for {file_path} at {line}:{character}.", 0, False
        contents = payload.get("contents")
        if not contents:
            return f"No hover information available for {file_path} at {line}:{character}.", 0, False
        if isinstance(contents, dict):
            text = str(contents.get("value", ""))
        elif isinstance(contents, list):
            text = "\n".join(str(item.get("value", item) if isinstance(item, dict) else item) for item in contents)
        else:
            text = str(contents)
        text = text.strip()
        if not text:
            return f"No hover information available for {file_path} at {line}:{character}.", 0, False
        return f"Hover information for {file_path}:{line}:{character}:\n{text}", 1, False

    if operation == LspOperation.DOCUMENT_SYMBOL:
        symbols = payload if isinstance(payload, list) else []
        count = len(symbols)
        if not count:
            return f"No document symbols found in {file_path}.", 0, False
        page = symbols[start : start + limit]
        if not page:
            return f"No document symbols at offset {offset}; {count} total.", count, False
        lines = [f"Document symbols in {file_path}:"]
        kind_names = _symbol_kind_names()

        def format_symbol(symbol: dict[str, object], depth: int) -> None:
            name = symbol.get("name", "<unnamed>")
            kind = kind_names.get(symbol.get("kind", 0), "Symbol")
            range_value = symbol.get("range")
            if not isinstance(range_value, dict):
                location = symbol.get("location")
                range_value = location.get("range", {}) if isinstance(location, dict) else {}
            rng = range_value
            start_point = rng.get("start", {}) if isinstance(rng, dict) else {}
            end_point = rng.get("end", {}) if isinstance(rng, dict) else {}
            s_line = start_point.get("line", 0) + 1
            e_line = end_point.get("line", 0) + 1
            lines.append(f"{'  ' * depth}- {name} ({kind}) [lines {s_line}-{e_line}]")
            children = symbol.get("children", [])
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        format_symbol(child, depth + 1)

        for symbol in page:
            if isinstance(symbol, dict):
                format_symbol(symbol, 1)
        return "\n".join(lines), count, start + len(page) < count

    if operation == LspOperation.WORKSPACE_SYMBOL:
        symbols = payload if isinstance(payload, list) else []
        query_label = f" matching '{query}'" if query else ""
        count = len(symbols)
        if not count:
            return f"No workspace symbols found{query_label}.", 0, False
        page = symbols[start : start + limit]
        if not page:
            return f"No workspace symbols at offset {offset}; {count} total.", count, False
        lines = [f"Workspace symbols{query_label} ({count} found):"]
        kind_names = _symbol_kind_names()
        for symbol in page:
            if not isinstance(symbol, dict):
                continue
            name = symbol.get("name", "<unnamed>")
            kind = kind_names.get(symbol.get("kind", 0), "Symbol")
            location = symbol.get("location", {})
            uri = location.get("uri", "") if isinstance(location, dict) else ""
            relative_path = _uri_to_rel_path(uri, workspace_root)
            point = location.get("range", {}).get("start", {}) if isinstance(location, dict) else {}
            lines.append(f"  - {name} ({kind}) in {relative_path}:{point.get('line', 0) + 1}")
        return "\n".join(lines), count, start + len(page) < count

    if operation in (LspOperation.RENAME, LspOperation.WILL_RENAME_FILES):
        if not isinstance(payload, dict):
            message = (
                f"Rename to '{new_name}' produced no changes." if operation == LspOperation.RENAME else "No workspace edits needed for file rename."
            )
            return message, 0, False
        raw_edits = _workspace_edit_items(payload, workspace_root)
        count = len(raw_edits)
        if not count:
            message = (
                f"Rename to '{new_name}' produced no changes." if operation == LspOperation.RENAME else "No workspace edits needed for file rename."
            )
            return message, 0, False
        page = raw_edits[start : start + limit]
        if not page:
            return f"No workspace edits at offset {offset}; {count} total.", count, False
        title = (
            f"Rename preview for '{new_name}' (PREVIEW ONLY — no files modified):"
            if operation == LspOperation.RENAME
            else "willRenameFiles workspace edit preview:"
        )
        lines = [title]
        current_document: str | None = None
        for item in page:
            if item.kind != "edit":
                current_document = None
                if item.kind == "rename":
                    lines.append(f"  RENAME {item.path} -> {item.target_path or '<unchanged>'}")
                else:
                    lines.append(f"  {item.kind.upper()} {item.path}")
                continue
            edit = item.edit
            if edit is None:
                continue
            document_label = f"{item.path}{item.version_label or ''}"
            if document_label != current_document:
                lines.append(f"  {document_label}:")
                current_document = document_label
            rng = edit.get("range", {})
            start_point = rng.get("start", {}) if isinstance(rng, dict) else {}
            end_point = rng.get("end", {}) if isinstance(rng, dict) else {}
            s_line = start_point.get("line", 0) + 1
            s_character = start_point.get("character", 0) + 1
            e_line = end_point.get("line", 0) + 1
            e_character = end_point.get("character", 0) + 1
            lines.append(f"    line {s_line}:{s_character}-{e_line}:{e_character} -> {edit.get('newText', '')}")
        if operation == LspOperation.RENAME:
            lines.append("\nNote: Preview only. Apply cleanly with lsp_apply or an available workspace-edit tool.")
        return "\n".join(lines), count, start + len(page) < count

    if operation == LspOperation.CODE_ACTION:
        actions = payload if isinstance(payload, list) else []
        count = len(actions)
        if not count:
            return f"No code actions available at {file_path}:{line}:{character}.", 0, False
        page = actions[start : start + limit]
        if not page:
            return f"No code actions at offset {offset}; {count} total.", count, False
        lines = [f"Available code actions at {file_path}:{line}:{character} (PREVIEW ONLY):"]
        for index, action in enumerate(page, start=offset):
            if not isinstance(action, dict):
                continue
            title = action.get("title", f"Action {index}")
            kind = action.get("kind", "refactor")
            lines.append(f"  {index}. [{kind}] {title}")
            edit = action.get("edit")
            if isinstance(edit, dict):
                paths = _workspace_edit_paths(edit, workspace_root)
                if paths:
                    lines.append(f"     affects: {', '.join(paths)}")
        lines.append("\nNote: Preview only. Apply cleanly with lsp_apply or an available workspace-edit tool.")
        return "\n".join(lines), count, start + len(page) < count

    if operation in (LspOperation.INCOMING_CALLS, LspOperation.OUTGOING_CALLS):
        calls = payload if isinstance(payload, list) else []
        count = len(calls)
        if not count:
            return f"No call hierarchy results for {file_path}:{line}:{character}.", 0, False
        page = calls[start : start + limit]
        if not page:
            return f"No call hierarchy results at offset {offset}; {count} total.", count, False
        direction = "Incoming" if operation == LspOperation.INCOMING_CALLS else "Outgoing"
        lines = [f"{direction} calls for {file_path}:{line}:{character}:"]
        for call in page:
            if not isinstance(call, dict):
                continue
            item = call.get("from" if operation == LspOperation.INCOMING_CALLS else "to", {})
            name = item.get("name", "<unnamed>") if isinstance(item, dict) else ""
            uri = item.get("uri", "") if isinstance(item, dict) else ""
            lines.append(f"  - {name} in {_uri_to_rel_path(uri, workspace_root)}")
        return "\n".join(lines), count, start + len(page) < count

    return f"LSP {operation.value} response received.", 1, False


def _file_state_snapshot(
    rel_paths: tuple[str, ...],
    *,
    workspace_root: Path,
    manager: LspManager,
    session_id: str,
) -> dict[str, dict[str, object]]:
    states: dict[str, dict[str, object]] = {}
    doc_lookup = getattr(manager, "document_state", None)
    for rel_path in rel_paths:
        target = (workspace_root / rel_path).resolve()
        if not target.is_relative_to(workspace_root):
            continue
        if target.is_file():
            expected_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            doc_state = doc_lookup(session_id=session_id, file_path=target, workspace=workspace_root) if callable(doc_lookup) and session_id else None
            doc_payload = (
                {
                    "version": doc_state.version,
                    "content_hash": doc_state.content_hash,
                    "position_encoding": doc_state.position_encoding,
                }
                if isinstance(doc_state, LspDocumentState)
                else None
            )
            states[rel_path] = {"exists": True, "expectedHash": expected_hash, "document_state": doc_payload}
        else:
            states[rel_path] = {"exists": False, "expectedHash": None, "document_state": None}
    return states


def _structured_edit_metadata(
    operation: LspOperation,
    payload: object,
    *,
    workspace_root: Path,
    manager: LspManager,
    session_id: str,
) -> dict[str, object]:
    if operation in (LspOperation.RENAME, LspOperation.WILL_RENAME_FILES) and isinstance(payload, dict):
        paths = _workspace_edit_paths(payload, workspace_root)
        return {
            "workspace_edit": payload,
            "file_states": _file_state_snapshot(paths, workspace_root=workspace_root, manager=manager, session_id=session_id),
        }
    if operation == LspOperation.CODE_ACTION and isinstance(payload, list):
        all_paths: list[str] = []
        for action in payload:
            if isinstance(action, dict) and isinstance(action.get("edit"), dict):
                all_paths.extend(_workspace_edit_paths(action["edit"], workspace_root))
        unique_paths = tuple(dict.fromkeys(all_paths))
        return {
            "code_actions": payload,
            "file_states": _file_state_snapshot(unique_paths, workspace_root=workspace_root, manager=manager, session_id=session_id),
        }
    return {}
