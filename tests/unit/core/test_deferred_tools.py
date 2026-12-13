"""Deferred tool advertisement: index stubs until tool:// documentation is read."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tests.fixtures.core_factory import governance_host, tool_snapshot
from voidcode.core.engine.governance import ToolGovernance, _deferred_stub
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import SessionRecord, SessionStatus
from voidcode.sdk.codec import decode_tool_definition, encode_tool_definition
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ToolDefinition, ToolEffect

_DEFERRED = ToolDefinition(
    name="probe_tool",
    description="Probe with a word.",
    input_schema={
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
        "additionalProperties": False,
    },
    effects=frozenset({ToolEffect.READ}),
    deferred=True,
)


def test_deferred_codec_round_trip_and_default_absent() -> None:
    plain = ToolDefinition(name="plain", description="Plain.")
    assert "deferred" not in encode_tool_definition(plain)
    assert decode_tool_definition(encode_tool_definition(plain)).deferred is False

    encoded = encode_tool_definition(_DEFERRED)
    assert encoded["deferred"] is True
    decoded = decode_tool_definition(encoded)
    assert decoded.deferred is True
    assert decoded.input_schema == _DEFERRED.input_schema


def test_deferred_stub_preserves_governance_facts() -> None:
    stub = _deferred_stub(_DEFERRED)
    assert stub.name == _DEFERRED.name
    assert stub.effects == _DEFERRED.effects
    assert stub.deferred is True
    assert stub.input_schema == {"type": "object"}
    assert "tool://probe_tool" in stub.description
    assert stub.description.startswith(_DEFERRED.description)


class _Runtime(PluginRuntime):
    """Catalog fake: one deferred static tool bound to a dummy invocation."""

    def __init__(self) -> None:
        self._resource_readers = {"tool": SimpleNamespace()}

    def contribute_tools(self, context: ToolContext) -> dict[str, EffectiveTool]:
        _ = context
        return {}


def _execution(tmp_path: Path, events: list) -> _Execution:
    return _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        _Cursor(),
        events,
        "run",
    )


def test_visible_tools_stubs_deferred_until_documented(tmp_path: Path) -> None:
    governance = ToolGovernance(governance_host())
    snapshot = tool_snapshot(_Runtime(), EffectiveTool(_DEFERRED, None, "fixture", "probe_tool"))

    before = governance.model_tools(_execution(tmp_path, []), snapshot, snapshot.catalog)
    assert len(before) == 1
    assert before[0].input_schema == {"type": "object"}
    assert "tool://probe_tool" in before[0].description

    digest = snapshot.catalog.bindings[_DEFERRED.name].digest
    stale = SimpleNamespace(event_type="core.tool_completed", payload={"documented_tool_digest": "old-binding"})
    unrelated = SimpleNamespace(event_type="core.model_turn", payload={"documented_tool_digest": digest})
    assert governance.model_tools(_execution(tmp_path, [stale, unrelated]), snapshot, snapshot.catalog) == before

    loaded = SimpleNamespace(event_type="core.tool_completed", payload={"documented_tool_digest": digest})
    after = governance.model_tools(_execution(tmp_path, [loaded]), snapshot, snapshot.catalog)
    assert after[0].input_schema == _DEFERRED.input_schema
    assert after[0].description == _DEFERRED.description
