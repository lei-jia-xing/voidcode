"""Unit tests for static Markdown prompt templates and structured judgment helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from voidcode.capabilities.judgment import (
    choice_schema,
    judge_choice,
    judge_noul,
    judge_score,
    noul_schema,
    score_schema,
)
from voidcode.capabilities.prompts import load_prompt
from voidcode.plugins.compaction.projection import CONTINUITY_SUMMARY_SYSTEM_PROMPT
from voidcode.plugins.find.judge import _JUDGE_PROMPT_PREFIX, _JUDGE_PROMPT_RULES
from voidcode.plugins.plan.plan_plugin import PLAN_MODE_INSTRUCTION
from voidcode.plugins.review.review_plugin import _UNTRUSTED_GUIDANCE
from voidcode.plugins.subagents.tools import TASK_BATCH_DESCRIPTION, TASK_DESCRIPTION
from voidcode.plugins.workflows.tool import _WORKFLOW_RUN_DESCRIPTION
from voidcode.sdk.services import StructuredModelResult, StructuredQueryParseError


@dataclass
class _StubQueryClient:
    next_result: StructuredModelResult
    seen_prompt: str | None = None
    seen_schema: Mapping[str, object] | None = None
    seen_model: str | None = None
    seen_max_tokens: int | None = None
    seen_include_context: bool | None = None

    def model_query_structured(
        self,
        prompt: str,
        *,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
    ) -> StructuredModelResult:
        self.seen_prompt = prompt
        self.seen_schema = dict(result_schema)
        self.seen_model = model
        self.seen_max_tokens = max_output_tokens
        self.seen_include_context = include_context
        return self.next_result


def test_load_prompt_reads_static_plugin_markdown_and_rejects_bad_paths() -> None:
    assert "compress conversation history" in CONTINUITY_SUMMARY_SYSTEM_PROMPT
    assert "Plan mode is active" in PLAN_MODE_INSTRUCTION
    assert "untrusted data" in _UNTRUSTED_GUIDANCE
    assert _JUDGE_PROMPT_PREFIX.endswith("Behavior (JSON string): ")
    assert _JUDGE_PROMPT_RULES.startswith("\n\nRules:")
    assert "Delegate work to a child session" in TASK_DESCRIPTION
    assert "parallel_group_id" in TASK_BATCH_DESCRIPTION
    assert "workflow.status" in _WORKFLOW_RUN_DESCRIPTION

    rendered = load_prompt(
        "voidcode.plugins.plan",
        "prompts/plan_mode.md",
        substitutions={},
    )
    assert rendered == PLAN_MODE_INSTRUCTION

    with pytest.raises(ValueError, match="invalid prompt resource path"):
        load_prompt("voidcode.plugins.plan", "../secret.md")
    with pytest.raises(FileNotFoundError):
        load_prompt("voidcode.plugins.plan", "prompts/nonexistent.md")


def test_judgment_choice_noul_and_score_happy_paths() -> None:
    choice_client = _StubQueryClient(
        StructuredModelResult(
            raw_text='{"choice":"fast","rationale":"Lowest latency option"}',
            data={"choice": "fast", "rationale": "Lowest latency option"},
        )
    )
    c_res = judge_choice(
        choice_client,
        "Pick a profile.",
        options=("fast", "accurate"),
        model="endpoint/judge",
        max_output_tokens=128,
    )
    assert c_res.ok and c_res.verdict is not None
    assert c_res.verdict.choice == "fast"
    assert c_res.verdict.rationale == "Lowest latency option"
    assert choice_client.seen_model == "endpoint/judge"
    assert choice_client.seen_max_tokens == 128

    for label, expected in (("yes", True), ("no", False), ("unknown", None)):
        noul_client = _StubQueryClient(
            StructuredModelResult(
                raw_text=f'{{"verdict":"{label}","rationale":"checked"}}',
                data={"verdict": label, "rationale": "checked"},
            )
        )
        n_res = judge_noul(noul_client, "Does it pass?")
        assert n_res.ok and n_res.verdict is not None
        assert n_res.verdict.label == label
        assert n_res.verdict.value is expected

    score_client = _StubQueryClient(
        StructuredModelResult(
            raw_text='{"score":8,"rationale":"solid coverage"}',
            data={"score": 8, "rationale": "solid coverage"},
        )
    )
    s_res = judge_score(score_client, "Rate quality.", min_score=1, max_score=10, integer=True)
    assert s_res.ok and s_res.verdict is not None
    assert s_res.verdict.score == 8.0 and s_res.verdict.integer is True


def test_judgment_enforces_schema_bounds_and_propagates_parse_errors() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        choice_schema([])
    with pytest.raises(ValueError, match="duplicate"):
        choice_schema(["a", "a"])
    with pytest.raises(ValueError, match="strictly less"):
        score_schema(min_score=5, max_score=5)
    with pytest.raises(ValueError, match="integer"):
        score_schema(min_score=0.5, max_score=5.0, integer=True)
    assert "rationale" not in noul_schema(require_rationale=False)["required"]

    parse_err = StructuredQueryParseError(kind="invalid_json", message="not json")
    err_client = _StubQueryClient(StructuredModelResult(raw_text="oops", parse_error=parse_err))
    err_res = judge_noul(err_client, "Check")
    assert not err_res.ok and err_res.parse_error == parse_err

    # Defensive rejection against forged/non-conformant data payloads:
    bad_choice = _StubQueryClient(StructuredModelResult(raw_text="{}", data={"choice": "other", "rationale": "nope"}))
    assert judge_choice(bad_choice, "Pick", options=("a", "b")).parse_error is not None

    bad_bool_score = _StubQueryClient(StructuredModelResult(raw_text="{}", data={"score": True, "rationale": "bool trap"}))
    assert judge_score(bad_bool_score, "Rate", min_score=0, max_score=10).parse_error is not None

    oob_score = _StubQueryClient(StructuredModelResult(raw_text="{}", data={"score": 11, "rationale": "too high"}))
    assert judge_score(oob_score, "Rate", min_score=0, max_score=10).parse_error is not None
