"""Explicit governed tools for MCP resource and resource-template operations."""

from __future__ import annotations

from pydantic import Field

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import own_json_object
from voidcode.sdk.services import ArtifactReference, PluginServices
from voidcode.sdk.tools import ContentPart, MediaPart, TextPart, Tool, ToolResult, tool

from ._content import (
    _resource_list_preview,
    _resource_template_list_preview,
    _spill_media_bytes,
    _text_resource_part,
)
from ._tool_base import MCP_READ_EFFECTS, McpProductOperation
from ._validation import MAX_RESOURCE_URI_CHARS
from .types import McpBlobResourceContents, McpManager, McpResourceReadResult, McpTextResourceContents

_MAX_RESOURCE_CONTENT_PREVIEWS = 64
_RESOURCE_READ_PREVIEW_BYTES = 256 * 1024


class _ServerArgs(Arguments):
    server: str = Field(min_length=1)


class _ListResourcesOperation(McpProductOperation[_ServerArgs]):
    tool_name = "mcp_list_resources"

    def execute_args(self, args: _ServerArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        resources = self.manager.list_resources(
            server_name=args.server,
            workspace=context.require_workspace(),
            session_id=context.require_session_id(),
            process_services=services,
            abort_signal=context.abort_signal,
        )
        try:
            original = own_json_object({"server": args.server, "resources": [resource.as_payload() for resource in resources]})
            artifact = self._json_artifact(services, original)
        except (TypeError, ValueError) as exc:
            return self._projection_failure(
                f"MCP resources/list result is not valid JSON: {exc}",
                server_name=args.server,
                source=f"mcp:{args.server}/resources/list",
                arguments=args.model_dump(by_alias=True),
            )
        preview, truncated = _resource_list_preview(resources)
        return self._finish_result(
            [TextPart(f"Full MCP resources/list result JSON: {artifact.uri}"), TextPart(preview)],
            payload={
                "server": args.server,
                "resource_count": len(resources),
                "result_artifact": artifact.as_payload(),
                "truncated": truncated,
            },
            result_artifact=artifact,
            source=f"mcp:{args.server}/resources/list",
            truncated=truncated,
        )


def mcp_list_resources_tool(*, manager: McpManager) -> Tool:
    operation = _ListResourcesOperation(manager=manager)
    return tool(
        name=operation.tool_name,
        icon=Icon(glyph="⎔"),
        description="List the complete paginated concrete resource surface exposed by one configured MCP server.",
        effects=MCP_READ_EFFECTS,
        replay_policy="never",
        deferred=True,
        args=_ServerArgs,
    )(operation.invoke_args)


class _ReadResourceArgs(Arguments):
    server: str = Field(min_length=1)
    uri: str = Field(min_length=1, max_length=MAX_RESOURCE_URI_CHARS)


class _ReadResourceOperation(McpProductOperation[_ReadResourceArgs]):
    tool_name = "mcp_read_resource"

    def execute_args(self, args: _ReadResourceArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        result = self.manager.read_resource(
            server_name=args.server,
            uri=args.uri,
            workspace=context.require_workspace(),
            session_id=context.require_session_id(),
            process_services=services,
            abort_signal=context.abort_signal,
        )
        if not isinstance(result, McpResourceReadResult):
            return self._projection_failure(
                "MCP resources/read result must be a typed resource result",
                server_name=args.server,
                source=f"mcp:{args.server}/resources/read",
                arguments=args.model_dump(by_alias=True),
            )
        try:
            original = own_json_object({"server": args.server, "uri": args.uri, **result.as_payload()})
            artifact = self._json_artifact(services, original)
        except (TypeError, ValueError) as exc:
            return self._projection_failure(
                f"MCP resources/read result is not valid JSON: {exc}",
                server_name=args.server,
                source=f"mcp:{args.server}/resources/read",
                arguments=args.model_dump(by_alias=True),
            )

        parts: list[ContentPart] = [TextPart(f"Full MCP resources/read result JSON: {artifact.uri}")]
        artifacts: list[ArtifactReference] = []
        projection_error: str | None = None
        previewed = 0
        preview_bytes = 0
        inline_truncated = False
        try:
            for index, item in enumerate(result.contents):
                estimated = len(item.uri.encode("utf-8")) + len((item.mime_type or "").encode("utf-8")) + 1024
                if previewed and (previewed >= _MAX_RESOURCE_CONTENT_PREVIEWS or preview_bytes + estimated > _RESOURCE_READ_PREVIEW_BYTES):
                    parts.append(
                        TextPart(
                            f"[showing {previewed}/{len(result.contents)} resource content items inline; "
                            "read the full result artifact for the complete ordered contents]"
                        )
                    )
                    inline_truncated = True
                    break
                if isinstance(item, McpTextResourceContents):
                    part, reference = _text_resource_part(item, index=index, services=services)
                    parts.append(part)
                    if reference is not None:
                        artifacts.append(reference)
                        inline_truncated = True
                    inline_bytes = len(part.text.encode("utf-8"))
                    if part.reference is not None:
                        inline_bytes += len(part.reference.uri.encode("utf-8"))
                    preview_bytes += inline_bytes
                elif isinstance(item, McpBlobResourceContents):
                    reference, description = _spill_media_bytes(
                        item.blob,
                        mime_type=item.mime_type or "application/octet-stream",
                        kind="resource",
                        index=index,
                        uri=item.uri,
                        services=services,
                    )
                    media = MediaPart(reference=reference, mime=reference.media_type, presentation=description)
                    parts.append(media)
                    artifacts.append(reference)
                    preview_bytes += len(media.presentation.encode("utf-8")) + len(media.reference.uri.encode("utf-8"))
                else:
                    raise ValueError(f"MCP resource content {index} has an unsupported type")
                previewed += 1
        except (TypeError, ValueError) as exc:
            projection_error = str(exc)
            parts.append(TextPart(f"MCP resource content projection failed: {projection_error}"))

        truncated = inline_truncated or previewed < len(result.contents)
        payload: dict[str, object] = {
            "server": args.server,
            "uri": args.uri,
            "content_count": len(result.contents),
            "result_artifact": artifact.as_payload(),
            "truncated": truncated,
        }
        if artifacts:
            payload["artifacts"] = [reference.as_payload() for reference in artifacts]
        return self._finish_result(
            parts,
            payload=payload,
            result_artifact=artifact,
            source=f"mcp:{args.server}/resources/read",
            is_error=projection_error is not None,
            truncated=truncated,
            projection_error=projection_error,
            error_message=f"MCP resource content projection failed: {projection_error}" if projection_error else "",
        )


def mcp_read_resource_tool(*, manager: McpManager) -> Tool:
    operation = _ReadResourceOperation(manager=manager)
    return tool(
        name=operation.tool_name,
        icon=Icon(glyph="⎔"),
        description="Read one exact opaque URI from a configured MCP server. The URI is sent only to that server and is never opened locally. "
        "Resource reads may execute server code, so approval may be required and uncertain outcomes are never replayed.",
        effects=MCP_READ_EFFECTS,
        replay_policy="never",
        deferred=True,
        args=_ReadResourceArgs,
    )(operation.invoke_args)


class _ListResourceTemplatesOperation(McpProductOperation[_ServerArgs]):
    tool_name = "mcp_list_resource_templates"

    def execute_args(self, args: _ServerArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        templates = self.manager.list_resource_templates(
            server_name=args.server,
            workspace=context.require_workspace(),
            session_id=context.require_session_id(),
            process_services=services,
            abort_signal=context.abort_signal,
        )
        try:
            original = own_json_object({"server": args.server, "resource_templates": [template.as_payload() for template in templates]})
            artifact = self._json_artifact(services, original)
        except (TypeError, ValueError) as exc:
            return self._projection_failure(
                f"MCP resources/templates/list result is not valid JSON: {exc}",
                server_name=args.server,
                source=f"mcp:{args.server}/resources/templates/list",
                arguments=args.model_dump(by_alias=True),
            )
        preview, truncated = _resource_template_list_preview(templates)
        return self._finish_result(
            [TextPart(f"Full MCP resources/templates/list result JSON: {artifact.uri}"), TextPart(preview)],
            payload={
                "server": args.server,
                "resource_template_count": len(templates),
                "result_artifact": artifact.as_payload(),
                "truncated": truncated,
            },
            result_artifact=artifact,
            source=f"mcp:{args.server}/resources/templates/list",
            truncated=truncated,
        )


def mcp_list_resource_templates_tool(*, manager: McpManager) -> Tool:
    operation = _ListResourceTemplatesOperation(manager=manager)
    return tool(
        name=operation.tool_name,
        icon=Icon(glyph="⎔"),
        description=(
            "List the complete paginated URI-template surface exposed by one configured MCP server. Templates are descriptors, not readable URIs."
        ),
        effects=MCP_READ_EFFECTS,
        replay_policy="never",
        deferred=True,
        args=_ServerArgs,
    )(operation.invoke_args)
