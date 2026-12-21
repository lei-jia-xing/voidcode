"""Unit tests for the shared plugin state store."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.plugin_state import PluginStateStore, require_keys
from voidcode.sdk.plugin import StateScope
from voidcode.sdk.services import StateConflict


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
