from __future__ import annotations

from collections import UserDict

import pytest

from voidcode.sdk.json_values import canonical_json, canonical_json_size, iter_canonical_json, json_wire_object, own_json_object
from voidcode.sdk.provider import ProviderMessage
from voidcode.sdk.services import BudgetExhaustion, ChildSendReceipt, TerminalRunCapture
from voidcode.sdk.tools import (
    ToolCall,
    ToolDefinition,
    ToolEffect,
    classify_external_tool_effects,
    is_read_only_network_query,
)


def test_call_and_reasoning_snapshots_do_not_change_with_their_inputs() -> None:
    arguments = {"path": "file", "options": {"ranges": [1, 2]}}
    metadata = {"reasoning": {"signature": ["authentic"]}}
    call = ToolCall("read", arguments, "call-1")
    message = ProviderMessage("assistant", None, tool_calls=(call,), metadata=metadata)
    arguments["options"]["ranges"].append(3)
    metadata["reasoning"]["signature"].clear()
    assert json_wire_object(call.arguments) == {"path": "file", "options": {"ranges": [1, 2]}}
    assert json_wire_object(message.metadata) == {"reasoning": {"signature": ["authentic"]}}


def test_json_snapshot_preserves_scalars_and_freezes_nested_mappings() -> None:
    fields: UserDict[str, object] = UserDict({"s": "test", "n": 9, "flag": True, "f": 0.25, "nil": None})
    expected = dict(fields)
    snapshot = own_json_object({"fields": fields, "rows": [fields]})
    fields.clear()
    assert json_wire_object(snapshot) == {"fields": expected, "rows": [expected]}
    for invalid in (float("nan"), float("inf"), object(), {"nested": [float("-inf")]}):
        with pytest.raises(ValueError):
            own_json_object({"value": invalid})


def test_canonical_json_preserves_wire_bytes_for_nested_snapshots() -> None:
    frozen = own_json_object({"z": [{"图": True}], "a": [None, 1.25]})
    expected = '{"a":[null,1.25],"z":[{"图":true}]}'
    assert canonical_json(frozen) == canonical_json(UserDict(frozen)) == expected
    assert "".join(iter_canonical_json(frozen)) == expected
    assert canonical_json_size(frozen) == len(expected.encode("utf-8"))
    assert canonical_json([frozen]) == f"[{expected}]"
    with pytest.raises(ValueError):
        canonical_json({"bad": float("nan")})
    with pytest.raises(TypeError):
        canonical_json(object())


@pytest.mark.parametrize(
    ("effects", "replay"),
    [
        (frozenset({ToolEffect.READ}), "safe"),
        (frozenset(), "never"),
        (frozenset({ToolEffect.READ, ToolEffect.WRITE}), "never"),
        (frozenset({ToolEffect.READ, ToolEffect.NETWORK}), "never"),
        (frozenset({ToolEffect.EXECUTE}), "never"),
    ],
)
def test_implicit_replay_requires_unambiguously_read_only_effects(effects: frozenset[ToolEffect], replay: str) -> None:
    # The name and arguments cannot turn an executable tool into a safe read.
    definition = ToolDefinition("ast_grep", "search", effects=effects)
    assert definition.effective_replay_policy == replay


def test_external_effect_classification_distinguishes_read_only_network_queries() -> None:
    from voidcode.sdk._client_rewind_models import (
        IrreversibleEffectSummary,
        RewindEffectSummary,
    )

    assert is_read_only_network_query({ToolEffect.READ, ToolEffect.NETWORK}) is True
    assert is_read_only_network_query({ToolEffect.NETWORK}) is False
    assert is_read_only_network_query({ToolEffect.READ, ToolEffect.WRITE, ToolEffect.NETWORK}) is False
    assert is_read_only_network_query({ToolEffect.READ}) is False

    assert classify_external_tool_effects({"read", "network"}) == ((), ("network_read",))
    assert classify_external_tool_effects({"network"}) == (("network",), ())
    assert classify_external_tool_effects({"write", "network"}) == (("network",), ())
    assert classify_external_tool_effects({"execute"}) == (("execute",), ())
    assert classify_external_tool_effects({"spawn"}, has_non_write_changes=True) == (("workspace_merge",), ())
    assert classify_external_tool_effects({"write"}, has_non_write_changes=True) == ((), ())

    read_only_summary = RewindEffectSummary(
        external_reads=(IrreversibleEffectSummary(session_id="s1", tool_name="web_search", effects=("network_read",), count=2),)
    )
    assert read_only_summary.has_side_effects() is False
    decoded = RewindEffectSummary.from_payload(read_only_summary.as_payload())
    assert decoded == read_only_summary


def _budget_payload() -> dict[str, object]:
    return {
        "dimension": "provider_turns",
        "source": "max_steps",
        "limit": 10,
        "consumed": 10,
        "remaining": 0,
        "continue_with": "resume_with_max_steps",
    }


def test_child_send_receipt_preserves_parked_delivery_in_its_payload() -> None:
    receipt = ChildSendReceipt(
        child_session_id="child-1",
        delivery="parked",
        child_status="interrupted",
        message_id="message-1",
    )
    assert receipt.as_payload() == {
        "child_session_id": "child-1",
        "delivery": "parked",
        "child_status": "interrupted",
        "message_id": "message-1",
    }


def test_terminal_run_capture_payload_carries_exact_identity_and_diagnosis() -> None:
    run = TerminalRunCapture(
        run_id="run-2",
        terminal_sequence=9,
        status="completed",
        capture="preview_only",
        stop_cause="completed",
        output_preview="partial output",
        output_bytes=90_000,
        output_error="ArtifactStoreError: quota exceeded",
        history_error="HistoryStoreError: boom",
    )

    assert run.eligible is False
    assert run.as_payload() == {
        "run_id": "run-2",
        "terminal_sequence": 9,
        "status": "completed",
        "capture": "preview_only",
        "eligible": False,
        "stop_cause": "completed",
        "output_preview": "partial output",
        "output_bytes": 90_000,
        "output_error": "ArtifactStoreError: quota exceeded",
        "history_error": "HistoryStoreError: boom",
    }

    artifact = TerminalRunCapture(
        run_id="run-3",
        terminal_sequence=10,
        status="completed",
        capture="artifact",
        output_sha256="a" * 64,
        output_bytes=120,
    )
    assert artifact.eligible is True
    assert artifact.as_payload()["output_sha256"] == "a" * 64


def test_terminal_run_capture_rejects_contradictory_identity_or_capture() -> None:
    with pytest.raises(ValueError, match="run_id"):
        TerminalRunCapture(run_id="", terminal_sequence=1, status="completed", capture="empty")
    with pytest.raises(ValueError, match="terminal_sequence"):
        TerminalRunCapture(run_id="run-1", terminal_sequence=0, status="completed", capture="empty")
    with pytest.raises(ValueError, match="capture kind"):
        TerminalRunCapture(run_id="run-1", terminal_sequence=1, status="completed", capture="mystery")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="completed terminal status"):
        TerminalRunCapture(run_id="run-1", terminal_sequence=1, status="failed", capture="inline")
    with pytest.raises(ValueError, match="output_sha256"):
        TerminalRunCapture(run_id="run-1", terminal_sequence=1, status="completed", capture="artifact")


def test_budget_exhaustion_round_trips_and_absent_stays_absent() -> None:
    assert BudgetExhaustion.from_payload(None) is None
    parsed = BudgetExhaustion.from_payload(_budget_payload())
    assert parsed is not None
    assert parsed.as_payload() == _budget_payload()


@pytest.mark.parametrize(
    "payload",
    [
        {
            "dimension": "owner_tokens",
            "source": "max_input_tokens",
            "limit": 120,
            "consumed": 130,
            "remaining": 0,
            "continue_with": "raise_owner_budget",
        },
        {
            "dimension": "owner_cost_usd",
            "source": "max_cost_usd",
            "limit": 1.25,
            "consumed": 2.5,
            "remaining": 0.0,
            "continue_with": "raise_owner_budget",
        },
        {
            "dimension": "owner_elapsed_seconds",
            "source": "max_elapsed_seconds",
            "limit": 60.0,
            "consumed": 61.5,
            "remaining": 0.0,
            "continue_with": "raise_owner_budget",
        },
    ],
)
def test_budget_exhaustion_owner_forms_round_trip(payload: dict[str, object]) -> None:
    parsed = BudgetExhaustion.from_payload(payload)
    assert parsed is not None
    assert parsed.as_payload() == payload


def test_budget_exhaustion_keeps_token_counters_integral() -> None:
    with pytest.raises(ValueError, match="integers for token and turn caps"):
        BudgetExhaustion.from_payload(
            {
                "dimension": "owner_tokens",
                "source": "max_total_tokens",
                "limit": 10.0,
                "consumed": 10.0,
                "remaining": 0.0,
                "continue_with": "raise_owner_budget",
            }
        )


def test_budget_exhaustion_rejects_anything_but_the_six_typed_fields() -> None:
    base = _budget_payload()
    bad: list[object] = ["nope", 42, []]
    missing = dict(base)
    del missing["remaining"]
    bad.append(missing)
    bad.append({**base, "extra": 1})
    bad.append({**base, "consumed": True})
    bad.append({**base, "limit": "10"})
    bad.append({**base, "remaining": 1.0})
    bad.append({**base, "consumed": -1})
    bad.append({**base, "source": "root_action_budget"})
    bad.append({**base, "dimension": "turns"})
    for value in bad:
        with pytest.raises(ValueError):
            BudgetExhaustion.from_payload(value)
