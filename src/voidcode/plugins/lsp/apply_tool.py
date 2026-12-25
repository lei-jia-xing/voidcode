"""LSP WorkspaceEdit application tool (``lsp_apply``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field

from voidcode.capabilities.files.paths import to_display_path
from voidcode.capabilities.workspace_queries import PositionEncoding
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    OpaqueToolBody,
    TextOutput,
    Tool,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    tool,
)

from .diagnostics_ledger import DiagnosticsLedger
from .documents import format_diagnostics
from .edits import apply_workspace_edit, missing_occurrences_note, resolve_workspace_file_uri
from .lsp_manager import LspManager
from .lsp_types import DiagnosticsBySource, LspDocumentState


class _LspApplyArgs(Arguments):
    workspace_edit: dict[str, object] = Field(
        description="Structured LSP WorkspaceEdit payload returned by lsp(operation='rename'|'willRenameFiles'|'codeAction')."
    )
    expected_hashes: dict[str, str] = Field(
        default_factory=dict,
        description="Optional workspace-relative path -> SHA-256 hex digest map from lsp file_states for optimistic concurrency.",
    )
    renamed_from: str | None = Field(
        default=None,
        min_length=1,
        description="Optional original identifier name to run a non-blocking lexical completeness check after applying edits.",
    )
    position_encoding: Literal["utf-8", "utf-16", "utf-32"] | None = Field(
        default=None,
        description="Optional coordinate encoding override; defaults to each opened file's negotiated LSP encoding or utf-16.",
    )


class _LspApplyHandler:
    """Apply one machine-executable LSP WorkspaceEdit with rollback, sync, and diagnostics."""

    def __init__(self, manager: LspManager, ledger: DiagnosticsLedger | None = None) -> None:
        self._manager = manager
        self._ledger = ledger or DiagnosticsLedger()

    def invoke_args(self, args: _LspApplyArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace_root = context.require_workspace().resolve()
        session_id = context.require_session_id()
        encoding_by_path: dict[str, PositionEncoding] = {}
        doc_lookup = getattr(self._manager, "document_state", None)
        changes_map = args.workspace_edit.get("changes")
        doc_changes = args.workspace_edit.get("documentChanges")
        candidate_uris: list[str] = []
        if isinstance(changes_map, dict):
            candidate_uris.extend(str(u) for u in changes_map)
        if isinstance(doc_changes, list):
            for entry in doc_changes:
                if isinstance(entry, dict) and isinstance(entry.get("textDocument"), dict):
                    uri = entry["textDocument"].get("uri")
                    if isinstance(uri, str):
                        candidate_uris.append(uri)
        for uri in candidate_uris:
            try:
                resolved, rel = resolve_workspace_file_uri(uri, workspace_root)
            except ValueError:
                continue
            if args.position_encoding is not None:
                encoding_by_path[rel] = args.position_encoding
            elif callable(doc_lookup) and resolved.is_file():
                doc_state = doc_lookup(session_id=session_id, file_path=resolved, workspace=workspace_root)
                if isinstance(doc_state, LspDocumentState):
                    encoding_by_path[rel] = doc_state.position_encoding

        try:
            application = apply_workspace_edit(
                args.workspace_edit,
                workspace_root=workspace_root,
                expected_hashes=args.expected_hashes or None,
                encoding_by_path=encoding_by_path,
            )
        except ValueError as exc:
            detail = str(exc)
            kind: Literal["stale_edit", "tool_input_mismatch"] = "stale_edit" if detail.startswith("stale_edit:") else "tool_input_mismatch"
            reason = "stale_edit" if kind == "stale_edit" else "invalid_arguments"
            return ToolFailure(
                tool_name="lsp_apply",
                error=detail,
                diagnostics=ToolDiagnostics(kind=kind, summary=detail, details={"reason": reason}),
            )

        reconcile = getattr(self._manager, "reconcile_changes", None)
        diagnostics_by_path: dict[Path, DiagnosticsBySource] = {}
        if callable(reconcile):
            diagnostics_by_path = reconcile(
                session_id=session_id,
                workspace=workspace_root,
                paths=application.touched_paths,
                deleted_paths=application.deleted_paths,
                services=services,
                abort_signal=context.abort_signal,
            )
        for del_path in application.deleted_paths:
            self._ledger.clear(session_id, del_path)

        diag_notes: list[str] = []
        for path, by_source in diagnostics_by_path.items():
            rel = to_display_path(path, workspace_root)
            formatted = {source: format_diagnostics(items, rel_path=rel) for source, items in by_source.items()}
            fresh = self._ledger.reduce(session_id, path, formatted)
            diag_notes.extend(fresh)

        summary_lines = list(application.applied) or ["WorkspaceEdit contained no operations."]
        if args.renamed_from:
            completeness = missing_occurrences_note(
                args.renamed_from,
                workspace_root=workspace_root,
                changed_paths=application.touched_paths,
                edited_lines_by_path=application.edited_lines_by_path,
            )
            if completeness:
                summary_lines.append("")
                summary_lines.append(completeness)
        if diag_notes:
            summary_lines.append("")
            summary_lines.append("[Post-edit LSP diagnostics — edit succeeded; non-fatal]")
            summary_lines.extend(f"  {note}" for note in diag_notes)

        body_payload: dict[str, object] = {
            "applied": list(application.applied),
            "changed_paths": [c.path for c in application.changes],
            "diagnostics": diag_notes,
        }
        if application.files:
            body_payload["files"] = [item.as_payload() for item in application.files]
        return ToolSuccess(
            tool_name="lsp_apply",
            output=TextOutput("\n".join(summary_lines)),
            body=OpaqueToolBody(body_payload),
            changes=application.changes,
        )

    def __repr__(self) -> str:
        return "<_LspApplyHandler plugin-owned>"


def create_lsp_apply_tool(manager: LspManager, ledger: DiagnosticsLedger | None = None) -> Tool:
    return tool(
        args=_LspApplyArgs,
        name="lsp_apply",
        icon=Icon(glyph="λ"),
        description="Atomically apply an LSP WorkspaceEdit with optional SHA-256 verification, LSP sync, and fresh diagnostics.",
        effects=frozenset({ToolEffect.WRITE}),
        deferred=True,
    )(_LspApplyHandler(manager, ledger).invoke_args)
