"""Unit tests for static Markdown prompt templates across bundled plugins."""

from __future__ import annotations

import pytest

from voidcode.capabilities.prompts import load_prompt
from voidcode.plugins.compaction.projection import CONTINUITY_SUMMARY_SYSTEM_PROMPT
from voidcode.plugins.find.judge import _JUDGE_PROMPT_PREFIX, _JUDGE_PROMPT_RULES
from voidcode.plugins.plan.plan_plugin import PLAN_MODE_INSTRUCTION
from voidcode.plugins.review.review_plugin import _UNTRUSTED_GUIDANCE
from voidcode.plugins.subagents.tools import TASK_BATCH_DESCRIPTION, TASK_DESCRIPTION
from voidcode.plugins.workflows.tool import _WORKFLOW_RUN_DESCRIPTION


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
