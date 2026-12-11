"""Deferred tool advertisement: index stubs until tool:// documentation is read."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from jsonschema.protocols import Validator

from voidcode.core.engine.governance import GovernanceSnapshot, ToolGovernance, _deferred_stub
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import EventDraft, SessionRecord, SessionStatus, SqliteStore
from voidcode.sdk.codec import decode_tool_definition, encode_tool_definition
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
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


def _completed_event(*, status: str, body: object) -> SimpleNamespace:
    return SimpleNamespace(
        event_type="core.tool_completed",
        payload={"result": {"status": status, "tool_name": "read", "output": {}, "body": body}},
    )


def test_documented_tools_derived_from_documentation_bodies(tmp_path: Path) -> None:
    execution = _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        _Cursor(),
        [
            _completed_event(status="ok", body={"type": "tool_documentation", "tool_name": "probe_tool"}),
            _completed_event(status="error", body={"type": "tool_documentation", "tool_name": "other_tool"}),
            _completed_event(status="ok", body={"type": "transcript", "tool_name": "third_tool"}),
            SimpleNamespace(event_type="core.model_turn", payload={}),
        ],  # ty: ignore[invalid-argument-type]
        "run",
    )
    assert ToolGovernance._documented_tools(execution) == frozenset({"probe_tool"})


class _Runtime(PluginRuntime):
    """Catalog fake: one deferred static tool bound to a dummy invocation."""

    def __init__(self) -> None:
        self._dummy = SimpleNamespace(definition=_DEFERRED)
        self._resource_readers = {"tool": SimpleNamespace()}

    def tool_instance(self, name: str) -> object:
        _ = name
        return self._dummy

    def owner(self, name: str) -> str:
        _ = name
        return "fixture"

    def contribute_tools(self, context: ToolContext) -> tuple[EffectiveTool, ...]:
        _ = context
        return ()


class _Snapshot:
    def __init__(self) -> None:
        self.plugin_runtime = _Runtime()

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        return (_DEFERRED,)

    @property
    def native_tools(self) -> dict[str, ToolDefinition]:
        return {}

    @property
    def revision_id(self) -> str:
        return "rev"

    def definition_of(self, name: str) -> ToolDefinition | None:
        return _DEFERRED if name == _DEFERRED.name else None

    def validator_of(self, name: str) -> Validator | None:
        _ = name
        return None


class _Store(SqliteStore):
    def __init__(self) -> None:
        pass

    def session_overlays(self, session_id: str) -> tuple[str, ...]:
        _ = session_id
        return ()


class _Host:
    policy_read_only = False
    approval_mode = "yolo"
    default_abort: ProviderAbortSignal | None = None
    snapshot: GovernanceSnapshot | None = None

    @property
    def store(self) -> SqliteStore:
        return _Store()

    def active_abort(self, session_id: str) -> ProviderAbortSignal | None:
        _ = session_id
        return None

    def commit_hook_events(self, execution: _Execution, events: tuple[EventDraft, ...]) -> None:
        _ = execution, events


def _execution(tmp_path: Path, events: list) -> _Execution:
    return _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        _Cursor(),
        events,
        "run",
    )


def test_visible_tools_stubs_deferred_until_documented(tmp_path: Path) -> None:
    governance = ToolGovernance(_Host())
    snapshot = _Snapshot()

    before = governance.visible_tools(_execution(tmp_path, []), snapshot)  # ty: ignore[invalid-argument-type]
    assert len(before) == 1
    assert before[0].input_schema == {"type": "object"}
    assert "tool://probe_tool" in before[0].description

    documented_events = [_completed_event(status="ok", body={"type": "tool_documentation", "tool_name": "probe_tool"})]
    after = governance.visible_tools(_execution(tmp_path, documented_events), snapshot)  # ty: ignore[invalid-argument-type]
    assert after[0].input_schema == _DEFERRED.input_schema
    assert after[0].description == _DEFERRED.description
