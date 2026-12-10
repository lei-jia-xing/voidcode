"""SDK thinking parameter defaults combined with official model capabilities.

The provider table here only describes protocol spellings and budget conversion.
Per-model effort levels, disable support and interleaved fields come from the
models.dev snapshot; no model-name matching is used for those facts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import field, replace
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StrictBool
from pydantic.dataclasses import dataclass

from voidcode.sdk.provider import ProviderEffortLevel

from ..registry import require_provider_id

type ThinkingMode = Literal["effort", "binary", "budget", "google-level"]

type DisableMode = Literal[
    "lowest-effort",
    "none-effort",
    "openrouter-enabled-false",
    "zai-thinking-disabled",
    "qwen-enable-thinking-false",
]

type MaxTokensField = Literal["max_tokens", "max_completion_tokens"]


@dataclass(frozen=True, slots=True, config=ConfigDict(extra="forbid"))
class ThinkingRule:
    """One provider/model's resolved thinking behaviour."""

    provider: str
    mode: ThinkingMode = "effort"
    budgets: Mapping[str, Annotated[int, Field(strict=True, gt=0)]] = field(default_factory=dict)
    disable_mode: DisableMode = "lowest-effort"
    max_tokens_field: MaxTokensField | None = None
    #: Whether the request always carries an output cap. True for the kimi family
    #: (see `is_kimi_family_model`); no row has to state it.
    sends_output_cap_by_default: StrictBool = False
    reasoning_content_field: str | None = None
    requires_reasoning_content_for_tool_calls: StrictBool = False

    def max_tokens_field_or_default(self) -> MaxTokensField:
        """The output-cap field: the row's own value, else OMP's default rule.

        OMP sends ``max_tokens`` only for the vendors its resolver lists
        (``resolve.ts``); those rows name the field explicitly, so an
        unnamed field means the ``max_completion_tokens`` default.
        """
        return self.max_tokens_field or "max_completion_tokens"

    def budget_for(self, effort: ProviderEffortLevel) -> int | None:
        """The token budget this rule gives one ladder member, ``None`` when it has none."""
        return self.budgets.get(effort)


_ANTHROPIC_BUDGETS: Mapping[str, int] = {"minimal": 1024, "low": 4096, "medium": 8192, "high": 16384, "xhigh": 32768, "max": 32768}

_GOOGLE_BUDGETS: Mapping[str, int] = {"minimal": 1024, "low": 4096, "medium": 8192, "high": 16384, "xhigh": 24575, "max": 32768}


def _build_rules() -> dict[str, ThinkingRule]:
    rules: dict[str, ThinkingRule] = {}
    for rule in (
        # anthropic-messages wire carries thinking.budget_tokens (anthropic.ts)
        ThinkingRule(provider="anthropic", mode="budget", budgets=_ANTHROPIC_BUDGETS),
        # google.kdl thinking-mode budget
        ThinkingRule(provider="google", mode="budget", budgets=_GOOGLE_BUDGETS),
        # deepseek.kdl: effort mode with max_tokens output-cap field,
        # reasoning_content response field, and reasoning content required on
        # tool-call turns
        ThinkingRule(
            provider="deepseek",
            max_tokens_field="max_tokens",
            reasoning_content_field="reasoning_content",
            requires_reasoning_content_for_tool_calls=True,
        ),
        # zai.kdl thinking-mode budget on OMP's anthropic wire; voidcode serves
        # zai over openai-completions, where the request knob is the thinking-format
        # binary switch; resolve.ts isZai -> max_tokens
        ThinkingRule(provider="zai", mode="binary", disable_mode="zai-thinking-disabled", max_tokens_field="max_tokens"),
        # zhipu-coding-plan.kdl thinking-format zai with reasoning-content
        # field; resolve.ts isZhipu -> max_tokens
        ThinkingRule(
            provider="zhipuai",
            mode="binary",
            disable_mode="zai-thinking-disabled",
            max_tokens_field="max_tokens",
            reasoning_content_field="reasoning_content",
        ),
        # moonshot.kdl thinking-format zai; resolve.ts isMoonshotNative ->
        # max_tokens
        ThinkingRule(provider="moonshot", mode="binary", disable_mode="zai-thinking-disabled", max_tokens_field="max_tokens"),
        # descriptor-only provider on the anthropic-messages wire (anthropic.ts)
        ThinkingRule(provider="minimax-cn", mode="budget", budgets=_ANTHROPIC_BUDGETS),
        # opencode-zen.kdl thinking-mode effort; the anthropic-wire models it
        # serves carry their own budget rows; opencode-zen.kdl reasoning-content-
        # field + requires-reasoning-content-for-tool-calls
        ThinkingRule(provider="opencode-zen", reasoning_content_field="reasoning_content", requires_reasoning_content_for_tool_calls=True),
        # opencode-go.kdl effort with max_tokens output-cap field and
        # reasoning-content required on tool-call turns
        ThinkingRule(
            provider="opencode-go",
            max_tokens_field="max_tokens",
            reasoning_content_field="reasoning_content",
            requires_reasoning_content_for_tool_calls=True,
        ),
        # fireworks.kdl minimal->none effort mapping; resolve.ts
        # isFireworks -> max_tokens
        ThinkingRule(provider="fireworks", max_tokens_field="max_tokens"),
        # mistral.kdl effort; resolve.ts isMistral -> max_tokens
        ThinkingRule(provider="mistral", max_tokens_field="max_tokens"),
        # openrouter.kdl; resolveReasoningDisableMode openrouter
        ThinkingRule(provider="openrouter", disable_mode="openrouter-enabled-false"),
        # kimi-code.kdl reasoning-content-field; anthropic-messages wire carries
        # thinking.budget_tokens
        ThinkingRule(provider="kimi-code", mode="budget", budgets=_ANTHROPIC_BUDGETS, reasoning_content_field="reasoning_content"),
        # resolveReasoningDisableMode: dashscope host -> thinkingFormat qwen -> qwen-
        # enable-thinking-false
        ThinkingRule(provider="qwen", disable_mode="qwen-enable-thinking-false"),
    ):
        provider = require_provider_id(rule.provider, source="thinking rules")
        if provider in rules:
            raise ValueError(f"duplicate thinking protocol default: {provider}")
        rules[provider] = rule
    return rules


THINKING_RULES = _build_rules()


_MODEL_ID_SEPARATOR = re.compile(r"[^a-z0-9]+")


def is_kimi_family_model(model_id: str) -> bool:
    """Whether one model id belongs to the kimi lineage.

    OMP classifies the kimi family by model lineage, not by provider (the
    ``class "kimi"`` rules in ``compat/rules/classes/kimi.kdl`` select on model
    ids), and ``alwaysSendMaxTokens = facts.is("kimi")`` (``compat/resolve.ts``)
    reads that class -- so a kimi-lineage model on *any* provider always sends its
    output cap. The lineage is the id's own ``kimi`` token, which covers every id
    OMP classifies (``kimi-k3``, ``kimi/kimi-k2.5``, ``moonshotai/kimi-k2.6``,
    ``accounts/fireworks/models/kimi-k3``).
    """
    return "kimi" in _MODEL_ID_SEPARATOR.split(model_id.lower())


def thinking_rule_for(provider_id: str, model_id: str) -> ThinkingRule:
    """Protocol defaults plus authoritative upstream model capabilities."""
    # Local import keeps the catalog's canonical effort vocabulary independent.
    from .model_catalog import static_catalog_metadata

    rule = THINKING_RULES.get(provider_id, ThinkingRule(provider=provider_id))
    metadata = static_catalog_metadata(provider_id, model_id)
    if metadata is not None:
        if metadata.api == "anthropic-messages":
            rule = replace(rule, mode="budget", budgets=THINKING_RULES["anthropic"].budgets)
        elif metadata.api == "google-generative-ai":
            mode = "google-level" if metadata.supports_reasoning_effort else "budget"
            rule = replace(rule, mode=mode, budgets=THINKING_RULES["google"].budgets)
        elif metadata.supports_reasoning_effort:
            rule = replace(rule, mode="effort")
        if metadata.supports_reasoning_off:
            rule = replace(rule, disable_mode="none-effort")
        if metadata.reasoning_content_field is not None:
            rule = replace(rule, reasoning_content_field=metadata.reasoning_content_field)
    if is_kimi_family_model(model_id):
        rule = replace(rule, sends_output_cap_by_default=True)
    return rule


__all__ = [
    "DisableMode",
    "MaxTokensField",
    "THINKING_RULES",
    "ThinkingMode",
    "ThinkingRule",
    "is_kimi_family_model",
    "thinking_rule_for",
]
