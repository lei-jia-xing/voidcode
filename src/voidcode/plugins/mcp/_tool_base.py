"""Shared invocation, failure, and artifact projection for MCP product tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import canonical_json
from voidcode.sdk.services import ArtifactReference, PluginServices
from voidcode.sdk.tools import (
    CompositeOutput,
    ConfirmedStop,
    ContentPart,
    OpaqueToolBody,
    OutputBounds,
    PydanticTool,
    TextOutput,
    TextPart,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    UnconfirmedStop,
)

from .types import McpCallError, McpManager

# Discovery/resource tools never mutate workspace files (no WRITE), but stdio
# servers run as child processes and therefore require EXECUTE.
MCP_READ_EFFECTS = frozenset({ToolEffect.READ, ToolEffect.NETWORK, ToolEffect.EXECUTE})
MCP_EFFECTS = frozenset({ToolEffect.WRITE, ToolEffect.NETWORK})


class McpProductTool[Args: Arguments](PydanticTool[Args]):
    """One explicitly named MCP operation with shared governance/reporting."""

    manager: McpManager
    definition: ClassVar[ToolDefinition]

    def __init__(self, *, manager: McpManager) -> None:
        self.manager = manager

    def invoke_args(self, args: Args, *, context: ToolContext, services: PluginServices) -> ToolResult:
        try:
            return self.execute_args(args, context=context, services=services)
        except McpCallError as exc:
            return self._manager_failure(exc, args.model_dump(by_alias=True))

    def execute_args(self, args: Args, *, context: ToolContext, services: PluginServices) -> ToolResult:
        raise NotImplementedError

    def _manager_failure(self, exc: McpCallError, arguments: Mapping[str, object]) -> ToolFailure:
        payload: dict[str, object] = {
            "server": arguments.get("server"),
            "boundary": exc.boundary,
            "request_may_have_started": exc.request_may_have_started,
            "cancelled": exc.cancelled,
            "timed_out": exc.timed_out,
        }
        for key in ("tool", "prompt", "uri"):
            if key in arguments:
                payload[key] = arguments[key]
        execution = (
            UnconfirmedStop(cancellation_signalled=exc.cancelled)
            if exc.request_may_have_started
            else ConfirmedStop(cancellation_signalled=exc.cancelled)
        )
        return ToolFailure(
            tool_name=self.definition.name,
            error=str(exc),
            output=TextOutput(text=str(exc)),
            execution=execution,
            body=OpaqueToolBody(payload),
        )

    def _projection_failure(self, message: str, *, server_name: str, source: str, arguments: Mapping[str, object]) -> ToolFailure:
        payload: dict[str, object] = {"server": server_name, "projection_error": message}
        for key in ("tool", "prompt", "uri"):
            if key in arguments:
                payload[key] = arguments[key]
        return ToolFailure(
            tool_name=self.definition.name,
            error=message,
            output=CompositeOutput(parts=(TextPart(message),), bounds=OutputBounds(partial=True, source=source)),
            execution=UnconfirmedStop(cancellation_signalled=False),
            body=OpaqueToolBody(payload),
        )

    @staticmethod
    def _json_artifact(services: PluginServices, payload: Mapping[str, object]) -> ArtifactReference:
        result_json = canonical_json(payload)
        return services.spill_artifact(result_json, media_type="application/json")

    def _finish_result(
        self,
        parts: list[ContentPart],
        *,
        payload: dict[str, object],
        result_artifact: ArtifactReference,
        source: str,
        is_error: bool = False,
        truncated: bool = False,
        projection_error: str | None = None,
        error_message: str = "",
    ) -> ToolResult:
        if projection_error is not None:
            payload["projection_error"] = projection_error
        if truncated:
            payload["truncated"] = True
        output = CompositeOutput(
            parts=tuple(parts),
            bounds=OutputBounds(truncated=truncated, partial=is_error, reference=result_artifact, source=source),
        )
        if is_error:
            return ToolFailure(
                tool_name=self.definition.name,
                error=error_message,
                output=output,
                execution=UnconfirmedStop(cancellation_signalled=False),
                body=OpaqueToolBody(payload),
            )
        return ToolSuccess(tool_name=self.definition.name, output=output, body=OpaqueToolBody(payload))
