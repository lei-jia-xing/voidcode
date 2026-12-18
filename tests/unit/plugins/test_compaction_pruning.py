"""Tests for compaction zero-LLM pre-pruning, mechanical shake, artifact protection, and stored-estimate triggering."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.core.coverage import ModelContextLimits, allocate_tool_text_budget
from voidcode.core.events import EventType
from voidcode.core.facts import fact_for_event
from voidcode.core.storage.store import StoredEvent
from voidcode.core.transcript import context_records
from voidcode.plugins.compaction.compaction_plugin import CompactionConfig, CompactionState, apply_projection, compaction_observer
from voidcode.plugins.compaction.projection import (
    effective_trigger_input_tokens,
    estimate_stored_context_tokens,
    plan_projection,
    summary_prompt,
)
from voidcode.plugins.compaction.pruning import (
    SUPERSEDED_READ_NOTICE,
    is_artifact_recovery_read,
    prune_superseded_reads,
    shake_records,
    shake_text_blocks,
)
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.hooks import UsageFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult
from voidcode.sdk.services import EventView
from voidcode.sdk.tools import OutputBounds, TextOutput, ToolCall, ToolFailure, ToolSuccess

SESSION_ID = "sess-prune"
RUN_ID = "run-1"
REVISION_ID = "rev-1"


def _event(sequence: int, event_type: str, payload: dict[str, object]) -> EventView:
    return EventView(
        sequence=sequence,
        event_type=event_type,
        run_id=RUN_ID,
        revision_id=REVISION_ID,
        source="core",
        actor="core",
        payload=payload,
    )


def _turn(sequence: int, *, calls: tuple[ToolCall, ...] = (), output: str | None = None, input_tokens: int | None = 500) -> EventView:
    return _event(
        sequence,
        "core.model_turn",
        {
            "dispatch_sequence": sequence - 1 if sequence > 1 else 1,
            "result": encode_provider_result(
                ProviderTurnResult(
                    output=output,
                    tool_calls=calls,
                    usage=None if input_tokens is None else ProviderTokenUsage(input_tokens=input_tokens),
                )
            ),
        },
    )


def _tool(
    sequence: int,
    *,
    batch_sequence: int,
    call: ToolCall,
    text: str,
    truncated: bool = False,
    error: str | None = None,
) -> EventView:
    out = TextOutput(text, bounds=OutputBounds(truncated=truncated))
    res = ToolSuccess(call.tool_name, out) if error is None else ToolFailure(call.tool_name, error, out)
    return _event(
        sequence,
        "core.tool_completed",
        {"batch_sequence": batch_sequence, "call": encode_tool_call(call), "result": encode_tool_result(res)},
    )


def _records(events: tuple[EventView, ...]):
    return context_records(
        tuple(StoredEvent(SESSION_ID, e.sequence, e.run_id, e.event_type, e.source, e.actor, e.revision_id, e.payload or {}) for e in events)
    )


def _ctx() -> ToolContext:
    return ToolContext(
        workspace=Path("/tmp/ws"),
        session_id=SESSION_ID,
        run_id=RUN_ID,
        invocation_id="inv-1",
        revision_id=REVISION_ID,
        actor="plugin",
    )


def test_prune_superseded_reads_respects_cache_suffix_completeness_and_artifact_protection() -> None:
    read_full_1 = ToolCall("read", {"path": "./src/app.py"}, "r1")
    read_range_2 = ToolCall("read", {"path": "src/app.py", "offset": 10, "limit": 20}, "r2")
    read_trunc_3 = ToolCall("read", {"path": "src/app.py"}, "r3")
    read_art_4 = ToolCall("read", {"path": "artifact://abc123"}, "r4")
    read_art_5 = ToolCall("read", {"path": "artifact://abc123"}, "r5")
    read_skill_6 = ToolCall("read", {"path": "skill://guide/SKILL.md"}, "r6")
    read_skill_7 = ToolCall("read", {"path": "skill://guide/SKILL.md"}, "r7")
    read_full_8 = ToolCall("read", {"path": "src/app.py"}, "r8")
    heavy_msg = _event(18, "core.user_message", {"content": "M" * 6_000})  # ~1500 tokens suffix

    events = (
        _event(1, "core.user_message", {"content": "fix app"}),
        _event(
            2,
            "core.provider_intent",
            {
                "provider": "p",
                "model": "m",
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 1, "segments": []},
            },
        ),
        _turn(3, calls=(read_full_1, read_range_2, read_trunc_3, read_art_4, read_art_5, read_skill_6, read_skill_7)),
        _tool(4, batch_sequence=3, call=read_full_1, text="OLD_FULL " + ("A" * 2_000)),
        _tool(5, batch_sequence=3, call=read_range_2, text="RANGE_OLD " + ("B" * 2_000)),
        _tool(6, batch_sequence=3, call=read_trunc_3, text="TRUNC_FULL " + ("C" * 2_000), truncated=True),
        _tool(7, batch_sequence=3, call=read_art_4, text="ARTIFACT_RECOVERY_DATA"),
        _tool(8, batch_sequence=3, call=read_art_5, text="ARTIFACT_RECOVERY_NEWER"),
        _tool(9, batch_sequence=3, call=read_skill_6, text="SKILL_BODY_1"),
        _tool(10, batch_sequence=3, call=read_skill_7, text="SKILL_BODY_2"),
        heavy_msg,
        _event(
            19,
            "core.provider_intent",
            {
                "provider": "p",
                "model": "m",
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 1, "segments": []},
            },
        ),
        _turn(20, calls=(read_full_8,)),
        _tool(21, batch_sequence=20, call=read_full_8, text="NEW_COMPLETE_FULL_FILE"),
    )
    recs = _records(events)

    assert is_artifact_recovery_read(recs[6]) is True
    assert is_artifact_recovery_read(recs[3]) is False

    # Warm-cache suffix limit = 1200 tokens keeps deeper records (suffix > 1200) untouched,
    # while cache_warm_suffix_tokens=None prunes all superseded non-protected reads.
    tight_cache = prune_superseded_reads(recs, cache_warm_suffix_tokens=1_200)
    assert tight_cache.superseded_count == 0
    assert tight_cache.cache_protected_count == 3  # r1, r2, r3 all sit deeper than 1200 tokens

    unbounded = prune_superseded_reads(recs, cache_warm_suffix_tokens=None)
    assert set(unbounded.replacements) == {4, 5, 6}
    assert all(text == SUPERSEDED_READ_NOTICE for text in unbounded.replacements.values())
    assert 7 not in unbounded.replacements and 8 not in unbounded.replacements  # artifact:// protected
    assert 9 not in unbounded.replacements and 10 not in unbounded.replacements  # skill:// protected


def test_shake_records_collapses_large_fences_and_tool_outputs_but_keeps_artifacts() -> None:
    xml_blob = "<build_log>\n" + ("line output\n" * 100) + "</build_log>"
    fenced = "keep header\n```python\n" + ("x = 1\n" * 600) + "```\n" + xml_blob + "\nkeep footer"
    rewritten, block_count, saved = shake_text_blocks(fenced, min_block_tokens=200)
    assert block_count == 2
    assert saved > 200
    assert "keep header" in rewritten and "keep footer" in rewritten
    assert "[Shaken block (" in rewritten
    assert "<build_log>" not in rewritten

    grep_call = ToolCall("grep", {"pattern": "foo"}, "g1")
    art_call = ToolCall("read", {"path": "artifact://huge-spill"}, "a1")
    events = (
        _event(1, "core.user_message", {"content": fenced}),
        _event(
            2,
            "core.provider_intent",
            {
                "provider": "p",
                "model": "m",
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 2, "segments": []},
            },
        ),
        _turn(3, calls=(grep_call, art_call)),
        _tool(4, batch_sequence=3, call=grep_call, text="GREP_NOISE\n" * 400),
        _tool(5, batch_sequence=3, call=art_call, text="CRITICAL_SPILL_CONTENT\n" * 400),
    )
    recs = _records(events)
    shaken = shake_records(recs, min_result_tokens=200, fence_min_tokens=200, min_savings=200, protect_tokens=0)
    assert 1 in shaken.replacements
    assert 4 in shaken.replacements and "[Shaken grep output (" in shaken.replacements[4]
    assert 5 not in shaken.replacements  # artifact recovery read MUST survive


def test_plan_projection_applies_pre_prune_and_shake_before_model_query() -> None:
    read_1 = ToolCall("read", {"path": "src/main.py"}, "c1")
    read_2 = ToolCall("read", {"path": "src/main.py"}, "c2")
    big_bash = ToolCall("shell_exec", {"command": "pytest"}, "c3")
    art_read = ToolCall("read", {"path": "artifact://recovered"}, "c4")
    captured_prompts: list[str] = []

    class _CapturingServices(FakeServices):
        def model_query(self, prompt: str, **kwargs):
            captured_prompts.append(prompt)
            return super().model_query(prompt, **kwargs)

    events = (
        _event(1, "core.user_message", {"content": "investigate failure"}),
        _event(
            2,
            "core.provider_intent",
            {
                "provider": "p",
                "model": "m",
                "request_window": {"message_characters": 100, "tool_schema_characters": 0, "tool_count": 4, "segments": []},
            },
        ),
        _turn(3, calls=(read_1, big_bash, art_read, read_2), input_tokens=9_000),
        _tool(4, batch_sequence=3, call=read_1, text="STALE_FILE_BODY_" + ("Z" * 2_500)),
        _tool(5, batch_sequence=3, call=big_bash, text="NOISY_BASH_LOG\n" * 400),
        _tool(6, batch_sequence=3, call=art_read, text="ARTIFACT_KEEP_ME"),
        _tool(7, batch_sequence=3, call=read_2, text="FRESH_FILE_BODY"),
        _turn(8, output="fixed", input_tokens=9_000),
    )
    recs = _records(events)
    plan = plan_projection(recs, previous_covered_to_sequence=None, keep_recent_tokens=0, reached_end=True)
    assert plan is not None
    assert plan.pre_prune.superseded_reads_pruned == 1
    assert plan.pre_prune.shaken_results == 1
    prompt_before = summary_prompt(plan)
    assert SUPERSEDED_READ_NOTICE in prompt_before
    assert "STALE_FILE_BODY_" not in prompt_before
    assert "[Shaken shell_exec output (" in prompt_before
    assert "ARTIFACT_KEEP_ME" in prompt_before
    assert "FRESH_FILE_BODY" in prompt_before

    services = _CapturingServices(events, model_answer="clean summary")
    outcome = apply_projection(
        services,
        state=CompactionState(),
        version=0,
        config=CompactionConfig(keep_recent_tokens=0),
        reason="manual",
        events=recs,
        reached_end=True,
        measured_input_tokens=9_000,
    )
    assert outcome.status == "projected"
    assert outcome.pre_prune is not None and outcome.pre_prune.superseded_reads_pruned == 1
    assert len(captured_prompts) == 1 and "STALE_FILE_BODY_" not in captured_prompts[0]


def test_max_wire_and_stored_estimate_prevents_adaptive_shrink_delay() -> None:
    limits = ModelContextLimits(context_window=200_000, max_output_tokens=20_000)
    alloc = allocate_tool_text_budget(
        tool_count=2,
        fixed_characters=660_000,
        tool_schema_characters=2_000,
        images_present=False,
        limits=limits,
        rate_tokens_per_char=0.25,
        ceiling_bytes=51_200,
        shrinkable_characters=300_000,
    )
    assert alloc.policy == "adaptive"
    assert alloc.stored_estimate_tokens == int((660_000 + 300_000 + 2_000) * 0.25)

    # Propagated through fact_for_event
    intent = StoredEvent(
        SESSION_ID,
        1,
        RUN_ID,
        EventType.PROVIDER_INTENT,
        "core",
        "core",
        REVISION_ID,
        {
            "provider": "openai",
            "model": "gpt-5",
            "logical_turn": "turn-1",
            "projection_allocation": alloc.as_payload(),
        },
    )
    turn = StoredEvent(
        SESSION_ID,
        2,
        RUN_ID,
        EventType.MODEL_TURN,
        "core",
        "core",
        REVISION_ID,
        {
            "dispatch_sequence": 1,
            "result": encode_provider_result(ProviderTurnResult(output="ok", usage=ProviderTokenUsage(input_tokens=120_000))),
        },
    )
    decoded = fact_for_event(turn, (intent, turn))
    assert isinstance(decoded, UsageFact) and decoded.stored_estimate_tokens == alloc.stored_estimate_tokens

    # Compaction triggers on max(wire_tokens=120_000, stored_estimate_tokens=200_500) > trigger(170_000)
    assert effective_trigger_input_tokens(wire_tokens=120_000, stored_estimate=200_500) == 200_500
    assert effective_trigger_input_tokens(wire_tokens=None, stored_estimate=200_500) is None

    events = (
        _event(1, "core.user_message", {"content": "work on huge file"}),
        _event(
            2,
            "core.provider_intent",
            {
                "provider": "openai",
                "model": "gpt-5",
                "request_window": {"message_characters": 100, "tool_schema_characters": 0, "tool_count": 0, "segments": []},
            },
        ),
        _turn(3, output="done", input_tokens=120_000),
    )
    services = FakeServices(events, model_answer="compacted via stored estimate")
    recs = _records(events)
    fact = UsageFact(
        session_id=SESSION_ID,
        run_id=RUN_ID,
        revision_id=REVISION_ID,
        logical_turn="turn-1",
        event_sequence=3,
        dispatch_sequence=2,
        provider_name="openai",
        model_name="gpt-5",
        usage=ProviderTokenUsage(input_tokens=120_000),
        input_limit_tokens=200_000,
        stored_estimate_tokens=200_500,
    )
    compaction_observer(fact, _ctx(), services, config=CompactionConfig(keep_recent_tokens=0))
    assert len(services.projections) == 1
    assert estimate_stored_context_tokens(recs) >= 1
