"""Draft/receipt validation, context shape, and suspend intent for compositions."""

from __future__ import annotations

import pytest

from tests.fixtures.fake_services import FakeServices
from tests.fixtures.narrowing import as_mapping
from voidcode.sdk.foreground import (
    CompositionDraft,
    CompositionNestedRefused,
    CompositionReceipt,
    SuspendComposition,
)
from voidcode.sdk.suspend import ParkError


def test_composition_draft_round_trip() -> None:
    draft = CompositionDraft(cell_source="print(1)", namespace_key="ns-1", tool_allowlist=("read", "glob"))
    assert CompositionDraft.from_payload(draft.as_payload()) == draft
    bare = CompositionDraft(cell_source="x = 1", namespace_key="ns-2")
    assert bare.tool_allowlist is None
    assert CompositionDraft.from_payload(bare.as_payload()) == bare


@pytest.mark.parametrize(
    ("cell_source", "namespace_key", "tool_allowlist"),
    [
        ("", "ns", None),
        ("x", "", None),
        ("x", "ns", ("read", "")),
        ("x", "ns", ("read", "read")),
        (None, "ns", None),
    ],
)
def test_composition_draft_rejects_bad_shape(cell_source: str | None, namespace_key: str | None, tool_allowlist: tuple[str, ...] | None) -> None:
    with pytest.raises(ValueError):
        CompositionDraft(cell_source=cell_source, namespace_key=namespace_key, tool_allowlist=tool_allowlist)


def test_composition_draft_rejects_bad_tool_allowlist_type() -> None:
    with pytest.raises(ValueError):
        CompositionDraft(cell_source="x", namespace_key="ns", tool_allowlist=("read", 3))  # ty: ignore[invalid-argument-type]


def test_composition_draft_from_payload_is_strict() -> None:
    good = {"cell_source": "x", "namespace_key": "ns", "tool_allowlist": ["read"]}
    assert CompositionDraft.from_payload(good).tool_allowlist == ("read",)
    assert CompositionDraft.from_payload({"cell_source": "x", "namespace_key": "ns"}).tool_allowlist is None
    with pytest.raises(ValueError, match="Unexpected keyword argument"):
        CompositionDraft.from_payload({**good, "extra": 1})
    with pytest.raises(ValueError, match="namespace_key"):
        CompositionDraft.from_payload({"cell_source": "x"})
    with pytest.raises(ValueError):
        CompositionDraft.from_payload({**good, "tool_allowlist": "read"})
    with pytest.raises(ValueError, match="object"):
        CompositionDraft.from_payload([])  # ty: ignore[invalid-argument-type]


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
    draft = CompositionDraft(cell_source="x", namespace_key="ns")
    raised = SuspendComposition(draft, idempotency_key="idem-1")
    assert raised.park_kind == "composition"
    assert raised.draft == draft
    assert raised.idempotency_key == "idem-1"
    assert CompositionDraft.from_payload(as_mapping(raised.intent["draft"], what="draft")) == draft
    assert raised.intent["idempotency_key"] == "idem-1"
    bare = SuspendComposition(draft)
    assert bare.idempotency_key is None
    assert "idempotency_key" not in bare.intent
    with pytest.raises(ValueError):
        SuspendComposition("nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError):
        SuspendComposition(draft, idempotency_key="")


def test_composition_nested_refused_is_park_error() -> None:
    assert issubclass(CompositionNestedRefused, ParkError)


def test_fake_services_suspend_stub_raises() -> None:
    fake = FakeServices()
    with pytest.raises(NotImplementedError):
        fake.suspend_foreground_composition(CompositionDraft(cell_source="x", namespace_key="ns"))


def test_action_composition_draft_round_trip_and_mutual_exclusion() -> None:
    draft = CompositionDraft(
        action="mcp_elicitation",
        payload={"call_id": "c1", "server": "demo", "nested": {"ok": True}},
        tool_allowlist=("ask",),
    )
    assert draft.cell_source is None
    assert draft.namespace_key is None
    assert CompositionDraft.from_payload(draft.as_payload()) == draft

    bare = CompositionDraft(action="custom")
    assert CompositionDraft.from_payload(bare.as_payload()) == bare

    with pytest.raises(ValueError, match="cannot combine action"):
        CompositionDraft(cell_source="x", namespace_key="ns", action="custom")
    with pytest.raises(ValueError, match="requires an action"):
        CompositionDraft(cell_source="x", namespace_key="ns", payload={"k": "v"})
    with pytest.raises(ValueError, match="cannot combine action"):
        CompositionDraft.from_payload({"action": "custom", "cell_source": "x"})
    with pytest.raises(ValueError, match="requires an action"):
        CompositionDraft.from_payload({"cell_source": "x", "namespace_key": "ns", "payload": {"k": 1}})
