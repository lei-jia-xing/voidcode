"""Draft/receipt validation, context shape, and suspend intent for compositions."""

from __future__ import annotations

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.sdk.foreground import (
    CompositionDraft,
    CompositionNestedRefused,
    CompositionReceipt,
    SuspendComposition,
)
from voidcode.sdk.suspend import ParkError


def test_composition_draft_owns_a_single_json_shape() -> None:
    nested = ["item"]
    draft = CompositionDraft("collect", {"items": nested}, ("read", "glob"))
    nested.clear()
    assert draft.as_payload() == {"action": "collect", "payload": {"items": ["item"]}, "tool_allowlist": ["read", "glob"]}
    assert CompositionDraft.from_payload(draft.as_payload()) == draft
    bare = CompositionDraft.from_payload({"action": "collect"})
    assert bare.as_payload() == {"action": "collect", "payload": {}, "tool_allowlist": None}
    assert CompositionDraft.from_payload({"action": "collect", "tool_allowlist": []}).tool_allowlist == ()


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"action": ""},
        {"action": None},
        {"action": "collect", "payload": None},
        {"action": "collect", "payload": []},
        {"action": "collect", "tool_allowlist": ["read", ""]},
        {"action": "collect", "tool_allowlist": ["read", "read"]},
        {"action": "collect", "tool_allowlist": ["read", 3]},
        {"action": "collect", "tool_allowlist": "read"},
        {"action": "collect", "extra": 1},
        {"cell_source": "x", "namespace_key": "ns"},
    ],
)
def test_composition_draft_rejects_bad_shape(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        CompositionDraft.from_payload(fields)


def test_composition_draft_rejects_non_json_values_before_staging() -> None:
    with pytest.raises(ValueError, match="non-JSON"):
        CompositionDraft("collect", {"bad": object()})
    with pytest.raises(ValueError, match="tool_allowlist"):
        CompositionDraft("collect", tool_allowlist=("read", "read"))


def test_composition_receipt_payload_and_validation() -> None:
    receipt = CompositionReceipt(composition_id="comp-1", tool_name="eval_exec", depth=2)
    assert receipt.as_payload() == {"composition_id": "comp-1", "tool_name": "eval_exec", "depth": 2}
    with pytest.raises(ValueError):
        CompositionReceipt(composition_id="", tool_name="eval_exec", depth=0)
    with pytest.raises(ValueError):
        CompositionReceipt(composition_id="c", tool_name="", depth=0)
    with pytest.raises(ValueError):
        CompositionReceipt(composition_id="c", tool_name="t", depth=-1)
    with pytest.raises(ValueError):
        CompositionReceipt(composition_id="c", tool_name="t", depth=True)


def test_suspend_composition_carries_draft_intent() -> None:
    draft = CompositionDraft("collect")
    raised = SuspendComposition(draft, idempotency_key="idem-1")
    assert raised.draft == draft
    assert raised.idempotency_key == "idem-1"
    bare = SuspendComposition(draft)
    assert bare.idempotency_key is None
    with pytest.raises(ValueError):
        SuspendComposition("nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError):
        SuspendComposition(draft, idempotency_key="")


def test_composition_nested_refused_is_park_error() -> None:
    assert issubclass(CompositionNestedRefused, ParkError)


def test_fake_services_suspend_stub_raises() -> None:
    fake = FakeServices()
    with pytest.raises(NotImplementedError):
        fake.suspend_foreground_composition(CompositionDraft("collect"))
