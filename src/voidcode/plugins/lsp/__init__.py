"""LSP plugin: language-server tool and document state query."""

from collections.abc import Callable, Mapping
from pathlib import Path

from voidcode.capabilities.files.paths import to_display_path
from voidcode.capabilities.workspace_queries import DOCUMENT_STATES, DocumentState, DocumentStateRequest
from voidcode.sdk.hooks import ContextContribution, PostToolHook, ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin, PluginQuery, PluginQueryCaller
from voidcode.sdk.services import PluginServices

from .apply_tool import create_lsp_apply_tool
from .diagnostics_ledger import DiagnosticsLedger
from .documents import format_diagnostics
from .inventory import create_lsp_inventory_command
from .lsp_manager import DisabledLspManager, LspManager, build_lsp_manager
from .lsp_tool import create_lsp_tool
from .lsp_types import lsp_config_from_mapping


def _document_version_query(manager: LspManager) -> PluginQuery:
    def handler(request: DocumentStateRequest, caller: PluginQueryCaller) -> DocumentState | None:
        requested = Path(request.path)
        candidate = (requested if requested.is_absolute() else caller.workspace / requested).resolve()
        state = manager.document_state(session_id=caller.session_id, file_path=candidate, workspace=caller.workspace)
        if state is None:
            return None
        return DocumentState(
            path=candidate.as_posix(), version=state.version, content_hash=state.content_hash, position_encoding=state.position_encoding
        )

    return DOCUMENT_STATES.bind(handler)


def _lsp_post_tool_hook(manager: LspManager, ledger: DiagnosticsLedger):
    def post_tool(outcome: ToolOutcome, context: ToolContext, services: PluginServices) -> str | None:
        if outcome.status != "ok" or not outcome.changes:
            return None
        workspace = context.require_workspace().resolve()
        session_id = context.require_session_id()
        modified_paths: list[Path] = []
        for change in outcome.changes:
            if change.scratch:
                continue
            target = (workspace / change.path).resolve()
            if not target.is_relative_to(workspace):
                continue
            if change.operation == "delete":
                ledger.clear(session_id, target)
                continue
            if change.operation == "move" and change.old_path is not None:
                old_target = (workspace / change.old_path).resolve()
                if old_target.is_relative_to(workspace):
                    ledger.clear(session_id, old_target)
            if target.is_file():
                modified_paths.append(target)
        if not modified_paths:
            return None
        diagnostics_by_path = manager.collect_pushed_diagnostics(
            session_id=session_id,
            workspace=workspace,
            file_paths=modified_paths,
            services=services,
        )
        fresh_notes: list[str] = []
        for path, by_source in diagnostics_by_path.items():
            rel = to_display_path(path, workspace)
            formatted = {source: format_diagnostics(items, rel_path=rel) for source, items in by_source.items()}
            fresh = ledger.reduce(session_id, path, formatted)
            fresh_notes.extend(fresh)
        if not fresh_notes:
            return None
        return "[Post-edit LSP diagnostics — edit succeeded; non-fatal]\n" + "\n".join(f"  {note}" for note in fresh_notes)

    return post_tool


def _lsp_context(
    manager: LspManager,
) -> Callable[[ToolContext, PluginServices], ContextContribution | None]:
    def _contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = services
        if context.workspace is None or manager.current_state().mode == "disabled":
            return None
        configuration = manager.configuration_for(context.workspace)
        if not configuration.servers:
            return None
        entries: list[str] = []
        for name, server in sorted(configuration.servers.items()):
            exts = ", ".join(server.extensions[:8])
            if len(server.extensions) > 8:
                exts += ", ..."
            entries.append(f"{name} ({exts})" if exts else name)
        return ContextContribution(
            content=f"Configured LSP servers for workspace: {'; '.join(entries)}. Use the lsp tool to query symbols and diagnostics.",
            role="system",
            cache_scope="static",
        )

    return _contribute


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    manager = build_lsp_manager(lsp_config_from_mapping(config))
    enabled = not isinstance(manager, DisabledLspManager)
    ledger = DiagnosticsLedger()

    return Plugin(
        tools=(create_lsp_tool(manager), create_lsp_apply_tool(manager, ledger)) if enabled else (),
        commands=(create_lsp_inventory_command(manager),),
        queries=(_document_version_query(manager),),
        context=_lsp_context(manager),
        post_tool=PostToolHook(
            _lsp_post_tool_hook(manager, ledger),
            match=("edit", "range_edit", "write", "ast_grep_replace", "lsp_apply"),
            mutating=False,
        )
        if enabled
        else None,
        close=manager.shutdown,
    )
