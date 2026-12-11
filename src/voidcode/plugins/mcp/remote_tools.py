"""Direct projection of discovered MCP server tools into native agent tools."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import ClassVar

from voidcode.sdk.arguments import NoArguments
from voidcode.sdk.foreground import CompositionDraft
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object, own_json_object
from voidcode.sdk.services import ArtifactReadLimitExceeded, ArtifactReference, PluginServices, ToolSourceServices, read_artifact_bytes
from voidcode.sdk.tools import (
    CompositeOutput,
    ContentPart,
    JsonPart,
    OpaqueToolBody,
    OutputBounds,
    TextOutput,
    TextPart,
    ToolCall,
    ToolContribution,
    ToolDefinition,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    UnconfirmedStop,
)
from voidcode.sdk.views import MAX_VIEW_DATA_BYTES

from ._content import _project_content_items
from ._elicitation import MCP_ELICITATION_ACTION, ElicitationBridge, ElicitationMcpManager, mcp_call_failure
from ._tool_base import MCP_EFFECTS, McpProductTool
from .types import (
    McpCachedServerSurface,
    McpCachedSurface,
    McpCallError,
    McpManager,
    McpPromptArgumentDescriptor,
    McpPromptDescriptor,
    McpToolCallResult,
    McpToolDescriptor,
    McpToolSafety,
)

_PORTABLE_PART = re.compile(r"[^a-z0-9_]+")
_MAX_SURFACE_BYTES = 16 * 1024 * 1024
_SURFACE_STATE_VERSION = 1
#: Beyond this many discovered remote tools, definitions are advertised deferred:
#: only an index stub reaches the provider until the model reads ``tool://<name>``
#: documentation through the standard read tool.
_DEFERRED_TOOL_THRESHOLD = 16


def _part(value: str, fallback: str) -> str:
    cleaned = _PORTABLE_PART.sub("_", value.lower()).strip("_")
    return cleaned or fallback


def _capped_name(value: str) -> str:
    if len(value) <= 64:
        return value
    suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return f"{value[:55]}_{suffix}"


def _base_tool_name(server_name: str, tool_name: str) -> str:
    return _capped_name(f"mcp__{_part(server_name, 'server')}__{_part(tool_name, 'tool')}")


def _target_id(server_name: str, tool_name: str) -> str:
    payload = json.dumps([server_name, tool_name], ensure_ascii=False, separators=(",", ":"))
    return f"mcp:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _tool_name(server_name: str, tool_name: str, *, collision: bool) -> str:
    base = _base_tool_name(server_name, tool_name)
    if not collision:
        return base
    return _capped_name(f"{base}_{_target_id(server_name, tool_name)[-8:]}")


def _safety_payload(safety: McpToolSafety) -> dict[str, object]:
    return {
        "read_only": safety.read_only,
        "destructive": safety.destructive,
        "idempotent": safety.idempotent,
        "open_world": safety.open_world,
        "source": safety.source,
    }


def _safety_from_payload(raw: object) -> McpToolSafety:
    """Decode stored advisory metadata without changing its tolerant field rules."""
    if not isinstance(raw, Mapping):
        raise ValueError("stored MCP tool descriptor has no safety metadata")
    source = raw.get("source")
    if source not in {"default-deny", "server-annotations"}:
        raise ValueError("stored MCP tool descriptor has an invalid safety source")
    destructive = raw.get("destructive")
    idempotent = raw.get("idempotent")
    open_world = raw.get("open_world")
    return McpToolSafety(
        read_only=raw.get("read_only") is True,
        destructive=destructive if type(destructive) is bool else None,
        idempotent=idempotent if type(idempotent) is bool else None,
        open_world=open_world if type(open_world) is bool else None,
        source=source,
    )


def _descriptor_from_payload(raw: object) -> McpToolDescriptor:
    if not isinstance(raw, Mapping):
        raise ValueError("stored MCP tool descriptor must be an object")
    server_name = raw.get("server")
    tool_name = raw.get("name")
    description = raw.get("description")
    input_schema = raw.get("input_schema")
    enabled = raw.get("enabled")
    if not isinstance(server_name, str) or not server_name or not isinstance(tool_name, str) or not tool_name:
        raise ValueError("stored MCP tool descriptor has an invalid identity")
    if not isinstance(description, str) or not isinstance(input_schema, Mapping) or type(enabled) is not bool:
        raise ValueError("stored MCP tool descriptor has invalid metadata")
    safety = _safety_from_payload(raw.get("safety"))
    disabled_reason = raw.get("disabled_reason")
    if disabled_reason is not None and not isinstance(disabled_reason, str):
        raise ValueError("stored MCP tool descriptor has an invalid disabled reason")
    return McpToolDescriptor(
        server_name=server_name,
        tool_name=tool_name,
        description=description,
        input_schema=dict(own_json_object(input_schema)),
        safety=safety,
        enabled=enabled,
        disabled_reason=disabled_reason,
    )


def _prompt_descriptor_from_payload(raw: object) -> McpPromptDescriptor:
    if not isinstance(raw, Mapping):
        raise ValueError("stored MCP prompt descriptor must be an object")
    server_name = raw.get("server")
    name = raw.get("name")
    title = raw.get("title")
    description = raw.get("description")
    if not isinstance(server_name, str) or not server_name or not isinstance(name, str) or not name:
        raise ValueError("stored MCP prompt descriptor has an invalid identity")
    if title is not None and not isinstance(title, str) or description is not None and not isinstance(description, str):
        raise ValueError("stored MCP prompt descriptor has invalid text metadata")
    raw_arguments = raw.get("arguments")
    arguments: tuple[McpPromptArgumentDescriptor, ...] | None
    if raw_arguments is None:
        arguments = None
    else:
        if not isinstance(raw_arguments, list):
            raise ValueError("stored MCP prompt arguments must be an array or None")
        converted: list[McpPromptArgumentDescriptor] = []
        for item in raw_arguments:
            if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
                raise ValueError("stored MCP prompt argument is malformed")
            required = item.get("required")
            if required is not None and type(required) is not bool:
                raise ValueError("stored MCP prompt argument required must be a boolean or None")
            converted.append(
                McpPromptArgumentDescriptor(
                    name=item["name"],
                    title=item.get("title") if isinstance(item.get("title"), str) else None,
                    description=item.get("description") if isinstance(item.get("description"), str) else None,
                    required=required,
                )
            )
        arguments = tuple(converted)
    icons = raw.get("icons", [])
    meta = raw.get("_meta", {})
    if not isinstance(icons, list) or any(not isinstance(icon, Mapping) for icon in icons) or not isinstance(meta, Mapping):
        raise ValueError("stored MCP prompt descriptor has invalid icons or _meta")
    return McpPromptDescriptor(
        server_name=server_name,
        name=name,
        title=title,
        description=description,
        arguments=arguments,
        icons=tuple(own_json_object(icon) for icon in icons),
        meta=own_json_object(meta),
    )


def _read_surface_state(services: ToolSourceServices, configuration_digest: str) -> McpCachedSurface:
    state, _version = services.get_state()
    if not isinstance(state, Mapping) or state.get("schema_version") != _SURFACE_STATE_VERSION:
        return McpCachedSurface()
    if state.get("configuration_digest") != configuration_digest:
        return McpCachedSurface()
    raw_reference = state.get("surface_artifact")
    if not isinstance(raw_reference, Mapping):
        return McpCachedSurface()
    digest = raw_reference.get("sha256")
    if not isinstance(digest, str):
        return McpCachedSurface()
    try:
        data = read_artifact_bytes(services, digest, max_bytes=_MAX_SURFACE_BYTES)
    except ArtifactReadLimitExceeded as exc:
        raise ValueError("stored MCP tool surface exceeds the passive catalog bound") from exc
    document = json.loads(data.decode("utf-8"))
    if not isinstance(document, Mapping) or not isinstance(document.get("servers"), Mapping):
        raise ValueError("stored MCP tool surface is malformed")
    servers: dict[str, McpCachedServerSurface] = {}
    for server_name, raw_server in document["servers"].items():
        if not isinstance(server_name, str) or not isinstance(raw_server, Mapping):
            raise ValueError("stored MCP tool surface has an invalid server entry")
        raw_tools = raw_server.get("tools")
        raw_prompts = raw_server.get("prompts")
        if not isinstance(raw_tools, list) or not isinstance(raw_prompts, list):
            raise ValueError("stored MCP tool surface has invalid tools or prompts")
        servers[server_name] = McpCachedServerSurface(
            tools=tuple(_descriptor_from_payload(item) for item in raw_tools),
            prompts=tuple(_prompt_descriptor_from_payload(item) for item in raw_prompts),
        )
    return McpCachedSurface(servers=servers)


class McpRemoteTool:
    """One exact remote tool binding projected with its discovered input schema."""

    def __init__(self, *, manager: McpManager, descriptor: McpToolDescriptor, name: str, deferred: bool = False) -> None:
        self._manager = manager
        self._descriptor = descriptor
        self._name = name
        self._deferred = deferred

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self._name,
            icon=Icon(glyph="⎔"),
            description=(
                f"MCP tool {self._descriptor.server_name}/{self._descriptor.tool_name}. "
                f"{self._descriptor.description}\n"
                "Remote operations may mutate state or execute server code; results are never replayed."
            ),
            input_schema=self._descriptor.input_schema,
            effects=MCP_EFFECTS,
            replay_policy="never",
            deferred=self._deferred,
        )

    def invoke(self, call: ToolCall, *, context: ToolContext, services: PluginServices) -> ToolResult:
        allow_ask = (
            context.interactive
            and context.foreground_composition_id is None
            and context.background_action_id is None
            and context.origin_visible_tools is not None
            and "ask" in context.origin_visible_tools
        )
        try:
            if allow_ask and isinstance(self._manager, ElicitationMcpManager):
                outcome = self._manager.call_tool_or_suspend(
                    server_name=self._descriptor.server_name,
                    tool_name=self._descriptor.tool_name,
                    public_tool_name=self._name,
                    arguments=json_wire_object(call.arguments),
                    workspace=context.require_workspace(),
                    session_id=context.require_session_id(),
                    process_services=services,
                    abort_signal=context.abort_signal,
                )
                if isinstance(outcome, ElicitationBridge):
                    draft = CompositionDraft(
                        action=MCP_ELICITATION_ACTION,
                        payload={
                            "call_id": outcome.call_id,
                            "server": self._descriptor.server_name,
                            "tool": self._descriptor.tool_name,
                            "public_tool": self._name,
                        },
                        tool_allowlist=("ask",),
                    )
                    services.suspend_foreground_composition(draft, idempotency_key=outcome.call_id)
                    raise AssertionError("suspend_foreground_composition must unwind")
                result = outcome
            else:
                result = self._manager.call_tool(
                    server_name=self._descriptor.server_name,
                    tool_name=self._descriptor.tool_name,
                    arguments=json_wire_object(call.arguments),
                    workspace=context.require_workspace(),
                    session_id=context.require_session_id(),
                    process_services=services,
                    abort_signal=context.abort_signal,
                )
        except McpCallError as exc:
            return mcp_call_failure(
                exc,
                public_tool_name=self._name,
                server_name=self._descriptor.server_name,
                remote_name=self._descriptor.tool_name,
            )
        return _project_tool_result(
            result,
            tool_name=self._name,
            server_name=self._descriptor.server_name,
            remote_name=self._descriptor.tool_name,
            services=services,
        )


def _project_tool_result(
    result: McpToolCallResult,
    *,
    tool_name: str,
    server_name: str,
    remote_name: str,
    services: PluginServices,
) -> ToolResult:
    try:
        if type(result.is_error) is not bool:
            raise ValueError("MCP result is_error must be a boolean")
        if not isinstance(result.content, list):
            raise ValueError("MCP result content must be an array")
        if result.structured_content is not None and not isinstance(result.structured_content, Mapping):
            raise ValueError("MCP structured content must be an object")
        original = own_json_object({"content": result.content, "structured_content": result.structured_content, "is_error": result.is_error})
        result_json = json.dumps(json_wire_object(original), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        artifact = services.spill_artifact(result_json, media_type="application/json")
    except (TypeError, ValueError) as exc:
        message = f"MCP result is not valid JSON: {exc}"
        return ToolFailure(
            tool_name=tool_name,
            error=message,
            output=CompositeOutput(parts=(TextPart(message),), bounds=OutputBounds(partial=True, source=f"mcp:{server_name}/{remote_name}")),
            execution=UnconfirmedStop(cancellation_signalled=False),
            body=OpaqueToolBody({"server": server_name, "tool": remote_name, "projection_error": message}),
        )

    parts: list[ContentPart] = [TextPart(f"Full MCP result JSON: {artifact.uri}")]
    artifacts: list[ArtifactReference] = []
    projection_error: str | None = None
    try:
        projected, artifacts = _project_content_items(result.content, services=services)
        parts.extend(projected)
        if result.structured_content is not None:
            full_structured = json.dumps(json_wire_object(result.structured_content), ensure_ascii=False, sort_keys=True)
            size = len(full_structured.encode("utf-8"))
            if size > MAX_VIEW_DATA_BYTES:
                raise ValueError(f"MCP structured content preview exceeds {MAX_VIEW_DATA_BYTES} bytes (actual size {size} bytes)")
            structured_artifact = services.spill_artifact(full_structured, media_type="application/json")
            parts.append(JsonPart(reference=structured_artifact, preview=full_structured))
    except (TypeError, ValueError) as exc:
        projection_error = str(exc)
        parts.append(TextPart(f"MCP content projection failed: {projection_error}"))

    payload: dict[str, object] = {
        "server": server_name,
        "tool": remote_name,
        "is_error": result.is_error,
        "result_artifact": artifact.as_payload(),
        "safety": _safety_payload(result.safety),
    }
    if artifacts:
        payload["artifacts"] = [reference.as_payload() for reference in artifacts]
    if projection_error is not None:
        payload["projection_error"] = projection_error
    output = CompositeOutput(
        parts=tuple(parts),
        bounds=OutputBounds(
            truncated=False,
            partial=result.is_error or projection_error is not None,
            reference=artifact,
            source=f"mcp:{server_name}/{remote_name}",
        ),
    )
    if result.is_error or projection_error is not None:
        return ToolFailure(
            tool_name=tool_name,
            error=(
                f"MCP content projection failed: {projection_error}"
                if projection_error is not None
                else f"MCP tool {server_name}/{remote_name} reported an error"
            ),
            output=output,
            execution=UnconfirmedStop(cancellation_signalled=False),
            body=OpaqueToolBody(payload),
        )
    return ToolSuccess(tool_name=tool_name, output=output, body=OpaqueToolBody(payload))


def mcp_tool_source(manager: McpManager):
    """Build the passive source callback closed over one plugin manager."""

    def contribute(context: ToolContext, services: ToolSourceServices) -> tuple[ToolContribution, ...]:
        surface = manager.cached_surface(workspace=context.require_workspace(), session_id=context.require_session_id())
        if not surface.servers:
            surface = _read_surface_state(services, manager.configuration_digest)
        descriptors = [descriptor for server in surface.servers.values() for descriptor in server.tools or () if descriptor.enabled]
        counts: dict[str, int] = {}
        for descriptor in descriptors:
            base = _base_tool_name(descriptor.server_name, descriptor.tool_name)
            counts[base] = counts.get(base, 0) + 1
        deferred = len(descriptors) > _DEFERRED_TOOL_THRESHOLD
        contributions: list[ToolContribution] = []
        for descriptor in descriptors:
            base = _base_tool_name(descriptor.server_name, descriptor.tool_name)
            name = _tool_name(descriptor.server_name, descriptor.tool_name, collision=counts[base] > 1)
            contributions.append(
                ToolContribution(
                    McpRemoteTool(manager=manager, descriptor=descriptor, name=name, deferred=deferred),
                    _target_id(descriptor.server_name, descriptor.tool_name),
                )
            )
        return tuple(contributions)

    return contribute


class McpDiscoverTool(McpProductTool[NoArguments]):
    args_model = NoArguments
    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="mcp_discover",
        icon=Icon(glyph="⎔"),
        description=(
            "Discover tools from every configured MCP server. This may start stdio processes or contact remote servers and execute server code. "
            "Discovered tools are projected natively on the next model turn."
        ),
        input_schema=NoArguments.model_json_schema(),
        effects=MCP_EFFECTS,
        replay_policy="never",
    )

    def execute_args(self, args: NoArguments, *, context: ToolContext, services: PluginServices) -> ToolResult:
        _ = args
        if not self.manager.configuration.servers:
            raise McpCallError("no MCP servers are configured", boundary="pre_send", request_may_have_started=False)
        errors: dict[str, str] = {}
        for server_name in sorted(self.manager.configuration.servers):
            try:
                self.manager.list_tools(
                    server_name=server_name,
                    workspace=context.require_workspace(),
                    session_id=context.require_session_id(),
                    process_services=services,
                    abort_signal=context.abort_signal,
                )
            except McpCallError as exc:
                errors[server_name] = str(exc)
            try:
                self.manager.list_prompts(
                    server_name=server_name,
                    workspace=context.require_workspace(),
                    session_id=context.require_session_id(),
                    process_services=services,
                    abort_signal=context.abort_signal,
                )
            except McpCallError as exc:
                errors[f"{server_name} prompts"] = str(exc)
        surface = self.manager.cached_surface(workspace=context.require_workspace(), session_id=context.require_session_id())
        if not surface.servers and errors:
            first = next(iter(errors.values()))
            raise McpCallError(first, boundary="pre_send", request_may_have_started=False)
        document = {
            "schema_version": _SURFACE_STATE_VERSION,
            "configuration_digest": self.manager.configuration_digest,
            "servers": {
                name: {
                    "tools": [descriptor.as_payload() for descriptor in server.tools or ()],
                    "prompts": [prompt.as_payload() for prompt in server.prompts or ()],
                }
                for name, server in sorted(surface.servers.items())
            },
        }
        try:
            artifact = self._json_artifact(services, document)
            if artifact.bytes > _MAX_SURFACE_BYTES:
                raise ValueError(f"MCP tool surface exceeds {_MAX_SURFACE_BYTES} bytes")
            state, version = services.get_state()
            _ = state
            services.replace_state(
                {
                    "schema_version": _SURFACE_STATE_VERSION,
                    "configuration_digest": self.manager.configuration_digest,
                    "surface_artifact": artifact.as_payload(),
                },
                version,
            )
        except (TypeError, ValueError) as exc:
            return self._projection_failure(
                f"MCP tool surface could not be persisted: {exc}",
                server_name="*",
                source="mcp:discover",
                arguments={},
            )
        count = sum(len(server.tools or ()) for server in surface.servers.values())
        text = f"Discovered {count} MCP tool(s) from {len(surface.servers)} server(s). Full surface: {artifact.uri}"
        if errors:
            text += "\nErrors:\n" + "\n".join(f"- {name}: {message}" for name, message in sorted(errors.items()))
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(text),
            body=OpaqueToolBody(
                {
                    "tool_count": count,
                    "server_count": len(surface.servers),
                    "surface_artifact": artifact.as_payload(),
                    "errors": errors,
                }
            ),
        )
