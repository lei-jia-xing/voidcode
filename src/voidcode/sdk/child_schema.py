"""Prompt contract for delegated tasks with an optional result schema."""

from __future__ import annotations

from collections.abc import Mapping

from .json_values import canonical_json

DELIVERY_SENTENCE = "Deliver your final result as exactly one JSON object matching this schema and nothing else:"

#: Child prompts (spawn requests and review briefs) must fit this many UTF-8 bytes.
CHILD_PROMPT_MAX_BYTES = 256 * 1024


def compose_child_prompt(base_prompt: str, result_schema: Mapping[str, object] | None) -> str:
    """Append the validated delivery contract only when the parent declared one."""
    if result_schema is None:
        return base_prompt
    return f"{base_prompt}\n\n{DELIVERY_SENTENCE}\n{canonical_json(result_schema)}"
