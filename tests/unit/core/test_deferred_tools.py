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
from voidcode.sdk.json_values import canonical_json
from voidcode.sdk.tools import ToolDefinition, ToolEffect

_DEFERRED = ToolDefinition(
    name="probe_tool",
    description="Probe with a word. 查询",
    input_schema={
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
        "additionalProperties": False,
    },
    effects=frozenset({ToolEffect.READ}),
    deferred=True,
)
_RESOURCE_READER = ToolDefinition(
    name="inspect_resource",
    description="Read any admitted resource URI.",
    input_schema={"type": "object", "properties": {"uri": {"type": "string"}}, "required": ["uri"]},
    effects=frozenset({ToolEffect.READ}),
    reads_resources=True,
)


def test_deferred_codec_round_trip_and_default_absent() -> None:
    plain = ToolDefinition(name="plain", description="Plain.")
    assert "deferred" not in encode_tool_definition(plain)
    assert "reads_resources" not in encode_tool_definition(plain)
    assert "manual" not in encode_tool_definition(plain)
    decoded_plain = decode_tool_definition(encode_tool_definition(plain))
    assert decoded_plain.deferred is False
    assert decoded_plain.reads_resources is False
    assert decoded_plain.manual is None

    with_manual = ToolDefinition(name="manual_tool", description="Short.", manual="Line 1\nLine 2")
    encoded_manual = encode_tool_definition(with_manual)
    assert encoded_manual["manual"] == "Line 1\nLine 2"
    assert decode_tool_definition(encoded_manual).manual == "Line 1\nLine 2"

    encoded = encode_tool_definition(_DEFERRED)
    assert encoded["deferred"] is True
    assert "reads_resources" not in encoded
    decoded = decode_tool_definition(encoded)
    assert decoded.deferred is True
    assert decoded.reads_resources is False
    assert decoded.input_schema == _DEFERRED.input_schema

    encoded_reader = encode_tool_definition(_RESOURCE_READER)
    assert encoded_reader["reads_resources"] is True
    assert "deferred" not in encoded_reader
    decoded_reader = decode_tool_definition(encoded_reader)
    assert decoded_reader.reads_resources is True
    assert decoded_reader.deferred is False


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
    snapshot = tool_snapshot(
        _Runtime(),
        EffectiveTool(_DEFERRED, None, "fixture", "probe_tool"),
        EffectiveTool(_RESOURCE_READER, None, "fixture", "inspect_resource"),
    )

    before = governance.model_tools(_execution(tmp_path, []), snapshot, snapshot.catalog)
    before_by_name = {tool.name: tool for tool in before}
    assert set(before_by_name) == {"probe_tool", "inspect_resource"}
    assert before_by_name["probe_tool"].input_schema == {"type": "object"}
    assert "tool://probe_tool" in before_by_name["probe_tool"].description
    assert before_by_name["inspect_resource"] == _RESOURCE_READER

    def wire_chars(tools: tuple[ToolDefinition, ...]) -> int:
        return sum(
            len(canonical_json({"name": tool.name, "description": tool.description, "input_schema": dict(tool.input_schema)})) for tool in tools
        )

    assert snapshot.catalog.tool_schema_characters(before) == wire_chars(before)

    digest = snapshot.catalog.bindings[_DEFERRED.name].digest
    stale = SimpleNamespace(event_type="core.tool_completed", payload={"documented_tool_digest": "old-binding"})
    unrelated = SimpleNamespace(event_type="core.model_turn", payload={"documented_tool_digest": digest})
    assert governance.model_tools(_execution(tmp_path, [stale, unrelated]), snapshot, snapshot.catalog) == before

    loaded = SimpleNamespace(event_type="core.tool_completed", payload={"documented_tool_digest": digest})
    after = governance.model_tools(_execution(tmp_path, [loaded]), snapshot, snapshot.catalog)
    assert after == (_DEFERRED, _RESOURCE_READER)
    assert snapshot.catalog.tool_schema_characters(after) == wire_chars(after)


def test_deferred_tools_advertise_full_contract_without_visible_resource_reader(tmp_path: Path) -> None:
    governance = ToolGovernance(governance_host())
    # tool:// reader is admitted in the runtime, but no visible tool declares reads_resources=True.
    snapshot = tool_snapshot(_Runtime(), EffectiveTool(_DEFERRED, None, "fixture", "probe_tool"))
    advertised = governance.model_tools(_execution(tmp_path, []), snapshot, snapshot.catalog)
    assert advertised == (_DEFERRED,)

    # A resource reader that is itself deferred and undocumented cannot bootstrap tool:// loading either.
    deferred_reader = ToolDefinition(
        name="deferred_reader",
        description="Deferred resource reader.",
        input_schema={"type": "object", "properties": {"uri": {"type": "string"}}},
        effects=frozenset({ToolEffect.READ}),
        deferred=True,
        reads_resources=True,
    )
    deadlock_snapshot = tool_snapshot(
        _Runtime(),
        EffectiveTool(_DEFERRED, None, "fixture", "probe_tool"),
        EffectiveTool(deferred_reader, None, "fixture", "deferred_reader"),
    )
    assert governance.model_tools(_execution(tmp_path, []), deadlock_snapshot, deadlock_snapshot.catalog) == (
        _DEFERRED,
        deferred_reader,
    )


def test_batch_documented_tool_digests_unlock_all_deferred_tools(tmp_path: Path) -> None:
    second = ToolDefinition(
        name="second_deferred",
        description="Second deferred tool.",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        effects=frozenset({ToolEffect.READ}),
        deferred=True,
    )
    b1 = EffectiveTool(_DEFERRED, None, "fixture", "probe_tool")
    b2 = EffectiveTool(second, None, "fixture", "second_deferred")
    reader = EffectiveTool(_RESOURCE_READER, None, "fixture", "read")
    snap = tool_snapshot(_Runtime(), b1, b2, reader)
    governance = ToolGovernance(governance_host())
    ev = SimpleNamespace(
        event_type="core.tool_completed",
        payload={"documented_tool_digests": [b1.digest, b2.digest]},
    )
    shown = governance.model_tools(_execution(tmp_path, [ev]), snap, snap.catalog)
    assert shown == (_DEFERRED, second, _RESOURCE_READER)
