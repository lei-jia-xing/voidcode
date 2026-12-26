"""Unit tests for the shared plugin state store."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pytest
from pydantic import BaseModel, ConfigDict, Field, model_validator

from tests.fixtures.fake_services import FakeServices
from voidcode.sdk import JsonState, ModelState, Plugin, PluginStateStore, StateScope
from voidcode.sdk.services import StateConflict
from voidcode.sdk.state import require_keys


@dataclass(frozen=True, slots=True)
class _Note:
    text: str = ""
    revision: int = 0

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> _Note:
        require_keys(
            raw,
            frozenset({"text", "revision"}),
            unknown=lambda extra: f"note state field '{extra[0]}' is not supported",
            missing=lambda absent: "note state is missing field(s): " + ", ".join(absent),
        )
        text = raw["text"]
        revision = raw["revision"]
        assert isinstance(text, str) and isinstance(revision, int)
        return cls(text=text, revision=revision)

    def serialize(self) -> dict[str, object]:
        return {"text": self.text, "revision": self.revision}


def _store(services: FakeServices, scope: StateScope = "session") -> PluginStateStore[_Note]:
    return PluginStateStore(services, parse=_Note.parse, serialize=_Note.serialize, empty=_Note, scope=scope)


def test_require_keys_accepts_exact_shape() -> None:
    require_keys(
        {"text": "a", "revision": 1},
        frozenset({"text", "revision"}),
        unknown=lambda extra: f"note state field '{extra[0]}' is not supported",
        missing=lambda absent: "note state is missing field(s): " + ", ".join(absent),
    )


def test_require_keys_rejects_first_sorted_unknown() -> None:
    with pytest.raises(ValueError, match="^note state field 'b' is not supported$"):
        require_keys(
            {"text": "a", "revision": 1, "z": 0, "b": 0},
            frozenset({"text", "revision"}),
            unknown=lambda extra: f"note state field '{extra[0]}' is not supported",
        )


def test_require_keys_rejects_missing_as_joined_list() -> None:
    with pytest.raises(ValueError, match="missing field"):
        require_keys(
            {},
            frozenset({"text", "revision"}),
            unknown=lambda extra: f"note state field '{extra[0]}' is not supported",
            missing=lambda absent: "note state is missing field(s): " + ", ".join(absent),
        )


def test_require_keys_skips_missing_check_when_unasked() -> None:
    require_keys(
        {},
        frozenset({"text", "revision"}),
        unknown=lambda extra: f"note state field '{extra[0]}' is not supported",
    )


def test_load_returns_empty_state_for_absent_payload() -> None:
    assert _store(FakeServices()).load() == (_Note(), 0)


def test_load_surfaces_plugin_messages_verbatim() -> None:
    services = FakeServices()
    services.seed_state({"text": "a", "revision": 1, "b": 0})
    with pytest.raises(ValueError, match="^note state field 'b' is not supported$"):
        _store(services).load()
    services.seed_state({"text": "a"})
    with pytest.raises(ValueError, match="missing field"):
        _store(services).load()


def test_save_serializes_under_read_version_and_rejects_stale_version() -> None:
    services = FakeServices()
    services.seed_state({"text": "hi", "revision": 3}, version=7)
    store = _store(services)
    state, version = store.load()
    assert (state, version) == (_Note(text="hi", revision=3), 7)
    assert store.save(_Note(text="yo", revision=state.revision + 1), version) == 8
    with pytest.raises(StateConflict):
        store.save(_Note(), version)
    assert services.get_state() == ({"text": "yo", "revision": 4}, 8)


@pytest.mark.parametrize("scope", ["session", "workspace"])
def test_conflict_reloads_only_the_selected_scope_and_discards_the_failed_result(scope: StateScope) -> None:
    services = FakeServices()
    store = _store(services, scope)
    seen = []

    def edit(note: _Note) -> tuple[_Note, str]:
        seen.append(note.text)
        if len(seen) == 1:
            services.replace_state({"text": "another writer", "revision": 2}, expected_version=0, scope=scope)
        return _Note(note.text + " + edit", note.revision + 1), note.text

    assert store.update(edit) == "another writer"
    assert seen == ["", "another writer"]
    assert store.load() == (_Note("another writer + edit", 3), 2)
    assert services.get_state("session" if scope == "workspace" else "workspace") == (None, 0)
    assert store.update(lambda state: (state, state.revision)) == 3
    assert store.load()[1] == 2


class _Nested(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    enabled: bool = False


class _ModelNote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    count: int = Field(ge=0)
    nested: _Nested


def _initial_note() -> _ModelNote:
    return _ModelNote(count=0, nested=_Nested())


def test_model_state_reuses_bound_store_and_explicit_scope() -> None:
    initial_calls = []

    def empty() -> _ModelNote:
        initial_calls.append(1)
        return _initial_note()

    state = ModelState(version=2, model=_ModelNote, empty=empty)
    assert Plugin(state=state).state is state
    services = FakeServices()
    store = state.bind(services, scope="workspace")
    assert isinstance(store, PluginStateStore)
    assert not initial_calls
    record, version = store.load()
    assert (record, version) == (_initial_note(), 0)
    assert initial_calls == [1]
    assert services.get_state("workspace") == (None, 0)
    assert store.save(_ModelNote(count=3, nested=_Nested(enabled=True)), expected_version=version) == 1
    assert store.load() == (_ModelNote(count=3, nested=_Nested(enabled=True)), 1)
    assert services.get_state("session") == (None, 0)
    assert initial_calls == [1]
    with pytest.raises(StateConflict):
        store.save(_initial_note(), expected_version=0)
    assert store.load()[0].count == 3


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"count": 1, "nested": {}},
        {"count": 3.0, "nested": {"enabled": False}},
        {"count": 3, "nested": {"enabled": "false"}},
        {"count": 3, "nested": {"enabled": False}, "extra": 1},
    ],
)
def test_model_contract_and_store_share_strict_complete_decode(payload: Mapping[str, object], monkeypatch: pytest.MonkeyPatch) -> None:
    state = ModelState(model=_ModelNote, empty=_initial_note)
    services = FakeServices()
    # FakeServices intentionally normalizes an empty dict to absence. The
    # real storage API distinguishes an existing empty object from None.
    monkeypatch.setattr(services, "get_state", lambda scope: (payload, 1))
    with pytest.raises(ValueError):
        state.validate(payload)
    with pytest.raises(ValueError):
        state.bind(services, scope="session").load()


def test_typed_model_state_revalidates_model_copy_before_write() -> None:
    state = ModelState(model=_ModelNote, empty=_initial_note)
    services = FakeServices()
    store = state.bind(services, scope="session")
    invalid = _initial_note().model_copy(update={"count": -1})
    with pytest.raises(ValueError):
        store.save(invalid, expected_version=0)
    assert services.get_state() == (None, 0)


def test_model_state_encodes_owned_json_and_rejects_nonfinite_values() -> None:
    class Note(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
        values: list[float]

    state = ModelState(model=Note, empty=lambda: Note(values=[]))
    mutable = Note(values=[1.25])
    encoded = state.encode(mutable)
    mutable.values.append(2.5)
    assert encoded == {"values": [1.25]}
    with pytest.raises(ValueError):
        state.encode(Note(values=[float("nan")]))
    with pytest.raises(ValueError):
        state.decode({"values": [float("inf")]})


def test_raw_json_state_keeps_explicit_schema_and_version() -> None:
    schema = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
    state = JsonState(version=7, schema=schema)
    schema["required"].append("extra")
    state.validate({"count": 5})
    assert state.version == 7 and Plugin(state=state).state is state
    with pytest.raises(ValueError, match="state copy failed"):
        state.validate({})


class _DerivedNote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    count: int = Field(alias="count-on-wire")
    label: str = "unset"

    @model_validator(mode="after")
    def fill_label(self) -> _DerivedNote:
        if self.label == "unset":
            self.label = str(self.count)
        return self


class _DerivedBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    entries: tuple[_DerivedNote, ...]


def test_model_validator_cannot_fill_missing_persisted_alias_or_nested_fields() -> None:
    contract = ModelState(model=_DerivedBatch, empty=lambda: _DerivedBatch(entries=()))
    incomplete = {"entries": [{"count-on-wire": 3}]}
    # A Pydantic after-validator marks the missing label as set, so merely
    # comparing exclude_unset/full dumps would accept the incomplete row.
    with pytest.raises(ValueError, match=r"different persisted fields at \$\.entries\[0\].*label"):
        contract.decode(incomplete)
    complete = {"entries": [{"count-on-wire": 3, "label": "three"}]}
    decoded = contract.decode(complete)
    assert decoded.entries[0].label == "three"
    assert contract.encode(decoded) == complete
    # A complete scalar field may be normalized intentionally by the model.
    normalized = contract.decode({"entries": [{"count-on-wire": 3, "label": "unset"}]})
    assert normalized.entries[0].label == "3"
