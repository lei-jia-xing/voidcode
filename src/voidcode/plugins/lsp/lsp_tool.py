"""LSP Tool: filesystem-nonmutating adapter over the plugin-owned LSP manager."""

from __future__ import annotations

import json
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pydantic import Field

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactServices, PluginServices
from voidcode.sdk.tools import (
    OpaqueToolBody,
    OutputBounds,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from .apply_tool import LspApplyTool
from .lsp_manager import LspManager, LspRequest
from .lsp_types import LspDocumentState, LspRequester, LspRequestError, LspResponse
from .rendering import (
    _LSP_OPERATIONS,
    LspOperation,
    LspToolOperation,
    _document_state_result,
    _render_lsp_output,
    _structured_edit_metadata,
)

if TYPE_CHECKING:
    from cattrs import Converter

__all__ = [
    "LspApplyTool",
    "LspOperation",
    "LspTool",
    "LspToolOperation",
]


def _bound_requester(manager: LspManager) -> LspRequester:
    """The tool's only view of the plugin-owned manager."""

    def request(
        *,
        server_name: str | None,
        method: str,
        params: dict[str, object],
        workspace: Path,
        services: PluginServices,
        session_id: str,
        abort_signal: ProviderAbortSignal | None,
    ) -> LspResponse:
        return manager.request(
            LspRequest(
                server_name=server_name,
                method=method,
                params=params,
                workspace=workspace,
                session_id=session_id,
                services=services,
                abort_signal=abort_signal,
            )
        )

    return request


class _LspArgs(Arguments):
    operation: LspToolOperation = Field(
        description=(
            "LSP operation. Preferred names include diagnostics, goToDefinition, findReferences, hover, documentSymbol, "
            "workspaceSymbol, goToImplementation, typeDefinition, declaration, incomingCalls, and outgoingCalls."
        )
    )
    path: str = Field(description="Workspace-relative file path used for target selection and server resolution.")
    line: int | None = Field(default=None, ge=1, description="1-based line number as shown in editors. Required for position-based operations.")
    character: int | None = Field(
        default=None, ge=1, description="1-based character number as shown in editors. Required for position-based operations."
    )
    query: str | None = Field(default=None, description="Optional workspaceSymbol search query. Empty string requests all symbols.")
    server: str | None = Field(default=None, description="Optional configured LSP server name.")
    newName: str | None = Field(default=None, min_length=1, description="Replacement symbol name for rename.")
    newPath: str | None = Field(default=None, min_length=1, description="Destination workspace-relative path for willRenameFiles.")
    endLine: int | None = Field(default=None, ge=1, description="Optional 1-based end line for codeAction; defaults to line.")
    endCharacter: int | None = Field(default=None, ge=1, description="Optional 1-based end character for codeAction; defaults to character.")
    diagnostics: list[dict[str, object]] = Field(default_factory=list, description="Optional LSP diagnostics used as codeAction context.")
    offset: int = Field(default=1, ge=1, description="1-based result page offset.")
    limit: int = Field(default=50, ge=1, le=50, description="Maximum results to render per page.")


class LspTool(PydanticTool[_LspArgs]):
    """Filesystem-nonmutating adapter over the plugin-owned LSP manager; this class also owns the invocation schema/effects."""

    args_model = _LspArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="lsp",
        icon=Icon(glyph="λ"),
        description="LSP client for basic code intelligence lookups.",
        input_schema=_LspArgs.model_json_schema(),
        effects=frozenset({ToolEffect.READ}),
        path_argument_keys=("path",),
    )

    def __init__(self, manager: LspManager) -> None:
        self._manager = manager
        self._requester: LspRequester = _bound_requester(manager)

    @cached_property
    def _converter(self) -> Converter:
        from lsprotocol import converters

        return converters.get_converter()

    @staticmethod
    def _invoke_requester(
        requester: LspRequester,
        *,
        server_name: str | None,
        method: str,
        params: dict[str, object],
        workspace: Path,
        services: PluginServices,
        session_id: str,
        abort_signal: ProviderAbortSignal | None,
    ) -> LspResponse:
        try:
            return requester(
                server_name=server_name,
                method=method,
                params=params,
                workspace=workspace,
                services=services,
                session_id=session_id,
                abort_signal=abort_signal,
            )
        except LspRequestError as exc:
            raise ValueError(f"LSP protocol error: {exc}") from exc

    def _request_failure(self, exc: ValueError) -> ToolFailure:
        return ToolFailure(tool_name=self.definition.name, error=str(exc))

    def invoke_args(self, args: _LspArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace = context.require_workspace()
        requester = self._requester
        file_path = args.path
        line_value, character_value = args.line, args.character
        query, server, new_name, new_path = args.query, args.server, args.newName, args.newPath
        offset_value, limit_value = args.offset, args.limit
        operation = _LSP_OPERATIONS[args.operation]
        position_required = operation not in (
            LspOperation.DIAGNOSTICS,
            LspOperation.DOCUMENT_SYMBOL,
            LspOperation.WORKSPACE_SYMBOL,
            LspOperation.WILL_RENAME_FILES,
        )
        if operation == LspOperation.RENAME and not isinstance(new_name, str):
            raise ValueError("lsp rename requires a string 'newName' argument")
        if operation == LspOperation.WILL_RENAME_FILES and not isinstance(new_path, str):
            raise ValueError("lsp willRenameFiles requires a string 'newPath' argument")
        if position_required and (line_value is None or character_value is None):
            raise ValueError("lsp requires numeric 'line' and 'character' arguments (1-based)")
        relative_path = Path(file_path)
        workspace_root = workspace.resolve()
        candidate = (workspace_root / relative_path).resolve()
        if not candidate.is_relative_to(workspace_root):
            raise ValueError("lsp target must be inside the current workspace")
        if not candidate.is_file():
            raise ValueError(f"lsp target does not exist: {file_path}")

        from lsprotocol import types as lsp_types

        position = (
            lsp_types.Position(line=line_value - 1, character=character_value - 1) if line_value is not None and character_value is not None else None
        )
        text_document = lsp_types.TextDocumentIdentifier(uri=candidate.as_uri())
        params: dict[str, object]
        if operation == LspOperation.WILL_RENAME_FILES:
            assert isinstance(new_path, str)
            destination = (workspace_root / new_path).resolve()
            if not destination.is_relative_to(workspace_root):
                raise ValueError("lsp newPath must be inside the current workspace")
            params = {"files": [{"oldUri": candidate.as_uri(), "newUri": destination.as_uri()}]}
        elif operation == LspOperation.DIAGNOSTICS:
            params = self._converter.unstructure(
                lsp_types.DocumentDiagnosticParams(text_document=text_document),
                unstructure_as=lsp_types.DocumentDiagnosticParams,
            )
        elif operation == LspOperation.DOCUMENT_SYMBOL:
            params = self._converter.unstructure(
                lsp_types.DocumentSymbolParams(text_document=text_document),
                unstructure_as=lsp_types.DocumentSymbolParams,
            )
        elif operation == LspOperation.RENAME and position is not None:
            assert isinstance(new_name, str)
            params = self._converter.unstructure(
                lsp_types.RenameParams(text_document=text_document, position=position, new_name=new_name),
                unstructure_as=lsp_types.RenameParams,
            )
        elif operation == LspOperation.CODE_ACTION and position is not None:
            end_line_value = args.endLine if args.endLine is not None else line_value
            end_character_value = args.endCharacter if args.endCharacter is not None else character_value
            if end_line_value is None or end_character_value is None or end_line_value < 1 or end_character_value < 1:
                raise ValueError("lsp codeAction endLine and endCharacter must be >= 1")
            params = self._converter.unstructure(
                lsp_types.CodeActionParams(
                    text_document=text_document,
                    range=lsp_types.Range(
                        start=position,
                        end=lsp_types.Position(line=end_line_value - 1, character=end_character_value - 1),
                    ),
                    context=lsp_types.CodeActionContext(
                        diagnostics=[self._converter.structure(item, lsp_types.Diagnostic) for item in args.diagnostics],
                    ),
                ),
                unstructure_as=lsp_types.CodeActionParams,
            )
        elif position is not None:
            params = self._converter.unstructure(
                lsp_types.TextDocumentPositionParams(text_document=text_document, position=position),
                unstructure_as=lsp_types.TextDocumentPositionParams,
            )
        else:
            params = {"textDocument": {"uri": candidate.as_uri()}}
        if operation == LspOperation.WORKSPACE_SYMBOL:
            params = self._converter.unstructure(
                lsp_types.WorkspaceSymbolParams(query=query or ""),
                unstructure_as=lsp_types.WorkspaceSymbolParams,
            )

        document_state = None
        response = None
        response_operation = operation
        if operation in (LspOperation.INCOMING_CALLS, LspOperation.OUTGOING_CALLS):
            assert position is not None
            try:
                prepare_result = self._invoke_requester(
                    requester,
                    server_name=server,
                    method=LspOperation.PREPARE_CALL_HIERARCHY.value,
                    params=self._converter.unstructure(
                        lsp_types.TextDocumentPositionParams(
                            text_document=text_document,
                            position=position,
                        ),
                        unstructure_as=lsp_types.TextDocumentPositionParams,
                    ),
                    workspace=workspace_root,
                    services=services,
                    session_id=context.require_session_id(),
                    abort_signal=context.abort_signal,
                )
            except ValueError as exc:
                return self._request_failure(exc)
            prepare_response = prepare_result.response
            prepare_error = prepare_response.get("error")
            if prepare_error is not None:
                raise ValueError(f"LSP prepareCallHierarchy error: {prepare_error}")

            prepare_payload = self._validated_result(prepare_result, LspOperation.PREPARE_CALL_HIERARCHY)
            if not prepare_payload:
                response = prepare_result
                response_operation = LspOperation.PREPARE_CALL_HIERARCHY
            else:
                assert isinstance(prepare_payload, list)
                params = {"item": prepare_payload[0]}
            document_state = prepare_result.document_state

        if response is None:
            try:
                response = self._invoke_requester(
                    requester,
                    server_name=server,
                    method=operation.value,
                    params=params,
                    workspace=workspace_root,
                    services=services,
                    session_id=context.require_session_id(),
                    abort_signal=context.abort_signal,
                )
            except ValueError as exc:
                return self._request_failure(exc)
        error_value = response.response.get("error")
        if error_value is not None:
            raise ValueError(f"LSP error: {error_value}")
        return self._success_result(
            response,
            services=services,
            operation=operation,
            file_path=file_path,
            workspace_root=workspace_root,
            session_id=context.require_session_id(),
            line=line_value,
            character=character_value,
            new_name=new_name if isinstance(new_name, str) else None,
            query=query,
            offset=offset_value,
            limit=limit_value,
            document_state=document_state,
            response_operation=response_operation,
        )

    def _validated_result(self, response: LspResponse, operation: LspOperation) -> object:
        from lsprotocol import types as lsp_types

        try:
            response_type = lsp_types.METHOD_TO_TYPES[operation.value][1]
            assert response_type is not None
            if (
                operation
                in (
                    LspOperation.DOCUMENT_SYMBOL,
                    LspOperation.WORKSPACE_SYMBOL,
                    LspOperation.FIND_REFERENCES,
                    LspOperation.CODE_ACTION,
                    LspOperation.PREPARE_CALL_HIERARCHY,
                    LspOperation.INCOMING_CALLS,
                    LspOperation.OUTGOING_CALLS,
                )
                and response.response.get("result") is not None
                and not isinstance(response.response["result"], list)
            ):
                raise ValueError("expected an array result")
            validated = self._converter.structure(response.response, response_type)
        except (ExceptionGroup, TypeError, ValueError) as exc:
            raise ValueError(f"LSP {operation.value} returned an invalid result") from exc
        return self._converter.unstructure(validated.result)

    def _success_result(
        self,
        response: LspResponse,
        *,
        services: ArtifactServices,
        operation: LspOperation,
        file_path: str,
        workspace_root: Path,
        session_id: str,
        line: int | None,
        character: int | None,
        new_name: str | None,
        query: str | None,
        offset: int,
        limit: int,
        document_state: LspDocumentState | None = None,
        response_operation: LspOperation | None = None,
    ) -> ToolSuccess:
        source_operation = response_operation or operation
        payload = self._validated_result(response, source_operation)
        rendered_text, item_count, is_truncated = _render_lsp_output(
            operation,
            payload,
            file_path=file_path,
            workspace_root=workspace_root,
            line=line,
            character=character,
            new_name=new_name,
            query=query,
            offset=offset,
            limit=limit,
        )
        document_state_payload, document_summary = _document_state_result(
            response,
            document_state=document_state,
        )
        response_artifact = services.spill_artifact(json.dumps(response.response, ensure_ascii=False, indent=2), media_type="application/json")
        artifact_uri = response_artifact.uri
        next_offset = offset + limit if is_truncated else None
        if item_count and offset <= item_count:
            page_summary = f"Items {offset}-{min(offset + limit - 1, item_count)} of {item_count}."
        elif item_count is None:
            page_summary = "The server did not include an item list in this response."
        else:
            page_summary = f"No items on page offset {offset}; total item count {item_count}."
        output_text = f"Full LSP JSON response artifact: {artifact_uri}.\n{page_summary}"
        if next_offset is not None:
            output_text += f" More results available; next_offset={next_offset}."
        output_text += f"\n{document_summary}\n\n{rendered_text}"
        body_payload: dict[str, object] = {
            "operation": operation.value,
            "path": file_path,
            "position_encoding": response.position_encoding,
            "document_state": document_state_payload,
            "item_count": item_count,
            "offset": offset,
            "limit": limit,
            "next_offset": next_offset,
            "truncated": is_truncated,
        }
        edit_metadata = _structured_edit_metadata(
            operation,
            payload,
            workspace_root=workspace_root,
            manager=self._manager,
            session_id=session_id,
        )
        body_payload.update(edit_metadata)
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(
                output_text,
                bounds=OutputBounds(
                    truncated=is_truncated,
                    partial=is_truncated,
                    reference=response_artifact,
                    source=f"lsp:{source_operation.value}",
                ),
            ),
            body=OpaqueToolBody(body_payload),
        )

    def __repr__(self) -> str:
        return "<LspTool plugin-owned>"
