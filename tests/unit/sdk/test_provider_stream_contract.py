"""Public SDK: immutable provider event values and one reusable stream collector."""

from __future__ import annotations

import pytest

from voidcode.sdk import (
    ProviderDelta,
    ProviderDone,
    ProviderExecutionError,
    ProviderToolCallCompleted,
    ProviderToolCallDelta,
    ProviderToolCallStarted,
    ProviderTurnResult,
    ToolCall,
    collect_provider_stream,
    decode_provider_result,
    encode_provider_result,
    provider_event_has_output,
    provider_result_issue,
)


def test_public_provider_collector_retains_order_and_immutable_metadata() -> None:
    vendor = {"nested": [{"cost": 1.25}]}
    terminal = ProviderDone("tool_calls", finish_reason_reported=True, metadata=vendor)
    vendor["nested"][0]["cost"] = 99
    first = ToolCall("first", {"path": "a"}, "call-a")
    second = ToolCall("second", {"path": "b"}, "call-b")
    events = (
        ProviderToolCallStarted(4, tool_name="second"),
        ProviderDelta("reason", "reasoning"),
        ProviderToolCallDelta(4, '{"path":'),
        ProviderToolCallStarted(1),
        ProviderToolCallCompleted(4, second),
        ProviderDelta("answer"),
        ProviderToolCallCompleted(1, first),
        terminal,
    )
    observed = []
    result = collect_provider_stream(events, provider_name="demo", model_name="echo", on_output=observed.append)
    assert result.tool_calls == (first, second)
    assert (result.output, result.reasoning, result.done_reason) == ("answer", "reason", "tool_calls")
    assert observed == [event for event in events if provider_event_has_output(event)]
    assert provider_result_issue(result) is None
    payload = encode_provider_result(result)
    assert payload["metadata"] == {"nested": [{"cost": 1.25}]}
    assert payload["finish_reason_reported"] is True
    assert decode_provider_result(payload) == result


@pytest.mark.parametrize("metadata", [{"bad": object()}, {"nested": [float("nan")]}])
def test_provider_metadata_is_validated_before_a_result_can_escape(metadata) -> None:
    with pytest.raises(ValueError):
        ProviderTurnResult(output="reply", metadata=metadata)
    with pytest.raises(ValueError):
        ProviderDone("stop", metadata=metadata)


def test_public_collector_requires_one_terminal_event_and_no_incomplete_calls() -> None:
    for events, message in (
        ((ProviderDelta("partial"),), "without a terminal"),
        ((ProviderDone("stop"), ProviderDelta("late")), "continued after"),
        ((ProviderToolCallStarted(0), ProviderDone("stop")), "incomplete tool call"),
    ):
        with pytest.raises(ProviderExecutionError, match=message) as raised:
            collect_provider_stream(events, provider_name="demo", model_name="echo")
        assert (raised.value.provider_name, raised.value.model_name, raised.value.retryable) == ("demo", "echo", False)


def test_result_semantics_are_checked_without_breaking_historical_decoding() -> None:
    historical = ProviderTurnResult(done_reason="tool_calls")
    assert decode_provider_result(encode_provider_result(historical)) == historical
    assert provider_result_issue(historical) == "provider indicated tool calls but returned none"
    assert provider_result_issue(ProviderTurnResult(done_reason="stop")) is None
    assert provider_result_issue(ProviderTurnResult()) is None
    assert provider_result_issue(ProviderTurnResult(tool_calls=(ToolCall("read", {}, "call"),))) is None
