"""Passive session-scoped tool sources and exact runtime bindings."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from uuid import uuid4

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import Tool, ToolContribution, ToolDefinition

from ..services import ToolSourceServicesView
from ._base import RESERVED_TOOL_NAMES
from ._contracts import EffectiveTool

if TYPE_CHECKING:
    from . import PluginRuntime

_PORTABLE_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class PluginDynamic:
    """Generation-static registration with passive session/turn-scoped contributions."""

    def contribute_tools(self: PluginRuntime, context: ToolContext) -> dict[str, EffectiveTool]:
        contributed: dict[str, EffectiveTool] = {}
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
                if name in contributed:
                    raise ValueError(f"Dynamic tool sources returned duplicate tool name: {name}")
                if name in self._tools:
                    raise ValueError(f"dynamic tool {name!r} collides with an admitted tool")
                contributed[name] = EffectiveTool(definition, value.tool, owner, value.target_id)
        return dict(sorted(contributed.items()))
