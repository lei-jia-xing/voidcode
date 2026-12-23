from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from voidcode.plugins.eval import create_plugin
from voidcode.sdk.foreground import CompositionDraft, CompositionReceipt
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolCall, ToolEffect, ToolFailure, ToolSuccess


class _Services:
    def __init__(self) -> None:
        self.draft: CompositionDraft | None = None
        self.idempotency_key: str | None = None

    def suspend_foreground_composition(
        self,
        draft: CompositionDraft,
        *,
        idempotency_key: str | None = None,
    ) -> CompositionReceipt:
        self.draft = draft
        self.idempotency_key = idempotency_key
        return CompositionReceipt("composition-1", "eval", 0)


def _context() -> ToolContext:
    return ToolContext(
        workspace=Path("/workspace"),
        session_id="session-1",
        run_id="run-1",
        invocation_id="invocation-1",
        revision_id="revision-1",
        actor="model",
    )


def _eval_tool():
    plugin = create_plugin()
    assert plugin.foreground_composition is not None
    assert len(plugin.tools) == 1
    return plugin, plugin.tools[0]


def test_eval_plugin_ignores_injected_providers_and_rejects_other_config() -> None:
    plugin = create_plugin({"providers": {"endpoint": {"api_key": "injected"}}})
    assert len(plugin.tools) == 1
    with pytest.raises(ValueError, match="plugin eval config has unsupported keys"):
        create_plugin({"providers": {}, "unexpected": True})


def test_eval_tool_parks_a_first_class_composition() -> None:
    plugin, tool = _eval_tool()
    services = _Services()
    result = tool.invoke(
        ToolCall(
            "eval",
            {"cell_source": "raise RuntimeError('sandbox only')", "namespace_key": "default", "tool_allowlist": []},
            "call-1",
        ),
        context=_context(),
        services=cast(PluginServices, services),
    )
    assert isinstance(result, ToolSuccess)
    assert tool.definition.effects == frozenset({ToolEffect.EXECUTE})
    assert tool.definition.effective_replay_policy == "never"
    assert tool.definition.deferred is True
    assert services.draft == CompositionDraft(
        action="run", payload={"cell_source": "raise RuntimeError('sandbox only')", "namespace_key": "default"}, tool_allowlist=()
    )
    assert services.idempotency_key == "invocation-1"
    assert plugin.state.schema is not None


def test_eval_tool_rejects_oversized_utf8_source_before_parking() -> None:
    _plugin, tool = _eval_tool()
    services = _Services()
    result = tool.invoke(
        ToolCall("eval", {"cell_source": "界" * 11_000}, "call-1"),
        context=_context(),
        services=cast(PluginServices, services),
    )
    assert isinstance(result, ToolFailure)
    assert "UTF-8 bytes" in result.error
    assert services.draft is None
