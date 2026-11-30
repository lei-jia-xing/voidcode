"""Passive session-scoped tool sources and exact runtime bindings."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING
from uuid import uuid4

import jsonschema

from voidcode.sdk.codec import encode_tool_definition
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.tools import PydanticTool, Tool, ToolContribution, ToolDefinition

from ..services import ToolSourceServicesView
from ._base import RESERVED_TOOL_NAMES
from ._contracts import EffectiveTool

if TYPE_CHECKING:
    from . import PluginRuntime

_PORTABLE_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def tool_binding_digest(owner: str, target_id: str, definition: ToolDefinition) -> str:
    payload = {
        "owner": owner,
        "target_id": target_id,
        "definition": encode_tool_definition(definition),
    }
    encoded = json.dumps(json_wire_object(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class PluginDynamic:
    """Generation-static registration with passive session/turn-scoped contributions."""

    def contribute_tools(self: PluginRuntime, context: ToolContext) -> tuple[EffectiveTool, ...]:
        contributed: list[EffectiveTool] = []
        seen: set[str] = set()
        for owner, source in self._tool_sources.items():
            lease = self._open_lease(
                owner=owner,
                session_id=context.session_id,
                run_id=context.run_id,
                invocation_id=uuid4().hex,
                readonly=True,
                actor="plugin",
                internal_work=False,
                invocation_depth=context.invocation_depth,
                origin_visible_tools=context.origin_visible_tools,
                origin_readonly=context.origin_readonly,
                abort_signal=context.abort_signal,
            )
            source_context = ToolContext(
                workspace=self.workspace,
                session_id=context.session_id,
                run_id=context.run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=self.revision_id,
                actor="plugin",
                logical_turn=context.logical_turn,
                invocation_depth=context.invocation_depth,
                abort_signal=context.abort_signal,
                origin_visible_tools=context.origin_visible_tools,
                origin_readonly=context.origin_readonly,
            )
            try:
                values = source(source_context, ToolSourceServicesView(self, lease))
            except Exception as exc:
                raise RuntimeError(f"Tool source {owner} failed: {type(exc).__name__}: {exc}") from exc
            finally:
                self._revoke_lease(lease)
            if not isinstance(values, tuple):
                raise ValueError(f"Tool source {owner} must return a tuple of ToolContribution values")
            for value in values:
                if not isinstance(value, ToolContribution) or not isinstance(value.tool, Tool):
                    raise ValueError(f"Tool source {owner} returned an invalid tool contribution")
                definition = value.tool.definition
                if not isinstance(definition, ToolDefinition):
                    raise ValueError(f"Tool source {owner} returned a tool without a ToolDefinition")
                name = definition.name
                if _PORTABLE_TOOL_NAME.fullmatch(name) is None:
                    raise ValueError(f"Dynamic tool {name!r} must use 1-64 portable letters, digits, underscores, or hyphens")
                if name in RESERVED_TOOL_NAMES:
                    raise ValueError(f"Dynamic tool {name!r} is a reserved tool name")
                if name in seen:
                    raise ValueError(f"Dynamic tool sources returned duplicate tool name: {name}")
                seen.add(name)
                if definition.input_schema:
                    schema_json = json_wire_object(definition.input_schema)
                    try:
                        jsonschema.Draft202012Validator.check_schema(schema_json)
                    except jsonschema.exceptions.SchemaError as exc:
                        raise ValueError(f"Dynamic tool {name!r} has an invalid input schema: {exc.message}") from exc
                if isinstance(value.tool, PydanticTool):
                    declared = json_wire_object(definition.input_schema)
                    generated = json_wire_object(value.tool.argument_schema())
                    if declared != generated:
                        raise ValueError(f"Dynamic tool {name!r} argument schema must match its Pydantic declaration")
                contributed.append(
                    EffectiveTool(
                        definition=definition,
                        tool=value.tool,
                        owner=owner,
                        target_id=value.target_id,
                        digest=tool_binding_digest(owner, value.target_id, definition),
                    )
                )
        return tuple(contributed)

    def resolve_tool(self: PluginRuntime, name: str, context: ToolContext) -> EffectiveTool | None:
        entry = self._tools.get(name)
        if entry is not None:
            tool, owner = entry
            definition = self._tool_map[name]
            return EffectiveTool(
                definition=definition,
                tool=tool,
                owner=owner,
                target_id=name,
                digest=tool_binding_digest(owner, name, definition),
            )
        return next((tool for tool in self.contribute_tools(context) if tool.definition.name == name), None)
