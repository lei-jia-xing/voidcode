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
    ELIDED_EMPTY_SEARCH_NOTICE,
    ELIDED_NOOP_WAIT_NOTICE,
    SUPERSEDED_READ_NOTICE,
    elide_useless_tool_results,
    is_artifact_recovery_read,
    prune_superseded_reads,
    shake_records,
    shake_text_blocks,
)
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.hooks import UsageFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult
from voidcode.sdk.services import ArtifactReference, EventView
from voidcode.sdk.tools import OutputBounds, ReadObservation, TextOutput, ToolCall, ToolFailure, ToolSuccess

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
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 1},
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
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 1},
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
                "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": 2},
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
                "request_window": {"message_characters": 100, "tool_schema_characters": 0, "tool_count": 4},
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
                "request_window": {"message_characters": 100, "tool_schema_characters": 0, "tool_count": 0},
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


def test_elide_useless_tool_results_handles_real_empty_outputs_and_preserves_protected_records() -> None:
    def _tool_full(
        sequence: int,
        *,
        batch_sequence: int,
        call: ToolCall,
        text: str,
        error: str | None = None,
        truncated: bool = False,
        partial: bool = False,
        coverage: tuple[ReadObservation, ...] = (),
        reference: ArtifactReference | None = None,
    ) -> EventView:
        out = TextOutput(text, bounds=OutputBounds(truncated=truncated, partial=partial, reference=reference))
        res = ToolSuccess(call.tool_name, out, coverage=coverage) if error is None else ToolFailure(call.tool_name, error, out)
        return _event(
            sequence,
            "core.tool_completed",
            {"batch_sequence": batch_sequence, "call": encode_tool_call(call), "result": encode_tool_result(res)},
        )

    glob_empty = ToolCall("glob", {"pattern": "*.rs"}, "g1")
    grep_empty = ToolCall("grep", {"pattern": "needle"}, "g2")
    find_empty = ToolCall("find", {"query": "missing helper"}, "f1")
    find_auto_empty = ToolCall("find", {"query": "missing concept"}, "f2")
    ast_empty = ToolCall("ast_grep", {"pattern": "foo()", "path": "src"}, "a1")
    ast_preview_empty = ToolCall("ast_grep", {"pattern": "foo()", "rewrite": "bar()", "mode": "preview", "path": "src"}, "a2")
    wait_nothing = ToolCall("wait", {}, "w1")
    wait_zero = ToolCall("wait", {}, "w2")

    grep_hit = ToolCall("grep", {"pattern": "hit"}, "k1")
    grep_fail = ToolCall("grep", {"pattern": "bad"}, "k2")
    grep_art_arg = ToolCall("grep", {"pattern": "needle", "path": "artifact://abc"}, "k3")
    grep_skill_text = ToolCall("grep", {"pattern": "skill://guide", "path": "."}, "k4")
    grep_local_text = ToolCall("grep", {"pattern": "local://plan.md", "path": "."}, "k5")
    grep_cov = ToolCall("grep", {"pattern": "needle"}, "k6")
    find_failed_prescreen = ToolCall("find", {"query": "x"}, "k7")
    ast_warn = ToolCall("ast_grep", {"pattern": "foo(", "path": "src"}, "k8")
    wait_pending = ToolCall("wait", {}, "k9")
    grep_warm_tail = ToolCall("grep", {"pattern": "tail"}, "k10")

    all_calls = (
        glob_empty,
        grep_empty,
        find_empty,
        find_auto_empty,
        ast_empty,
        ast_preview_empty,
        wait_nothing,
        wait_zero,
        grep_hit,
        grep_fail,
        grep_art_arg,
        grep_skill_text,
        grep_local_text,
        grep_cov,
        find_failed_prescreen,
        ast_warn,
        wait_pending,
        grep_warm_tail,
    )
    events = (
        _event(1, "core.user_message", {"content": "search around"}),
        _event(
            2,
            "core.provider_intent",
            {"provider": "p", "model": "m", "request_window": {"message_characters": 10, "tool_schema_characters": 0, "tool_count": len(all_calls)}},
        ),
        _turn(3, calls=all_calls, input_tokens=9_000),
        _tool_full(4, batch_sequence=3, call=glob_empty, text="No files found."),
        _tool_full(5, batch_sequence=3, call=grep_empty, text="Found 0 match(es) for 'needle' in src/app"),
        _tool_full(6, batch_sequence=3, call=find_empty, text="find: no match for 'missing helper' (keyword prescreen and literal grep both empty)"),
        _tool_full(7, batch_sequence=3, call=find_auto_empty, text="find [no_hit]: 0 verified location(s)\nmodel calls: 1"),
        _tool_full(8, batch_sequence=3, call=ast_empty, text="Found 0 AST match(es) in src/app"),
        _tool_full(9, batch_sequence=3, call=ast_preview_empty, text="Previewed 0 AST replacement(s) in src/app"),
        _tool_full(10, batch_sequence=3, call=wait_nothing, text="Nothing to wait for."),
        _tool_full(11, batch_sequence=3, call=wait_zero, text="Delivered 0 child result(s); 0 current child run(s) remain pending."),
        _tool_full(12, batch_sequence=3, call=grep_hit, text="Found 1 match(es) for 'hit' in src/app.py\nsrc/app.py:1:1: hit"),
        _tool_full(13, batch_sequence=3, call=grep_fail, text="Found 0 match(es) for 'bad' in src", error="search failed"),
        _tool_full(14, batch_sequence=3, call=grep_art_arg, text="Found 0 match(es) for 'needle' in artifact://abc"),
        _tool_full(15, batch_sequence=3, call=grep_skill_text, text="Found 0 match(es) for 'skill://guide' in ."),
        _tool_full(16, batch_sequence=3, call=grep_local_text, text="Found 0 match(es) for 'local://plan.md' in ."),
        _tool_full(
            17,
            batch_sequence=3,
            call=grep_cov,
            text="Found 0 match(es) for 'needle' in src",
            coverage=(ReadObservation("src/a.py", "a" * 64, (1, 1), 1, True, False),),
        ),
        _tool_full(
            18,
            batch_sequence=3,
            call=find_failed_prescreen,
            text="find: no match for 'x' (keyword prescreen failed for x and literal grep was empty)",
        ),
        _tool_full(
            19,
            batch_sequence=3,
            call=ast_warn,
            text=(
                "Found 0 AST match(es) in src\nWarnings:\n- parse error\nNote: Parse errors occurred with 0 matches; this is not evidence of absence."
            ),
        ),
        _tool_full(20, batch_sequence=3, call=wait_pending, text="Delivered 0 child result(s); 1 current child run(s) remain pending."),
        _event(21, "core.user_message", {"content": "keep warm"}),
        _tool_full(22, batch_sequence=3, call=grep_warm_tail, text="Found 0 match(es) for 'tail' in src/app"),
    )
    recs = _records(events)

    report = elide_useless_tool_results(recs, protect_tokens=20)
    assert set(report.replacements) == {4, 5, 6, 7, 8, 9, 10, 11}
    for seq in (4, 5, 6, 7, 8, 9):
        assert report.replacements[seq] == ELIDED_EMPTY_SEARCH_NOTICE
    for seq in (10, 11):
        assert report.replacements[seq] == ELIDED_NOOP_WAIT_NOTICE
    assert report.elided_results == 8
    assert report.tokens_saved > 0
    assert 22 not in report.replacements  # warm tail protected

    # plan_projection runs elision before model_query and reports it cleanly.
    plan = plan_projection(recs, previous_covered_to_sequence=None, keep_recent_tokens=0, reached_end=True)
    assert plan is not None
    assert plan.pre_prune.elided_results >= 8
    assert plan.pre_prune.elided_tokens_saved > 0
    prompt = summary_prompt(plan)
    assert ELIDED_EMPTY_SEARCH_NOTICE in prompt
    assert ELIDED_NOOP_WAIT_NOTICE in prompt
    assert "src/app.py:1:1: hit" in prompt
    assert "search failed" in prompt
    assert "parse error" in prompt
    assert "1 current child run(s) remain pending." in prompt
