"""Per-request provider context: skill catalog, file rules and rulebook."""

from __future__ import annotations

from voidcode.capabilities.workspace_queries import FILE_RULES, FileRulesAnswer, FileRulesRequest
from voidcode.sdk._text import truncate_utf8
from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.sdk.services import PluginServices

from .catalog import catalog_skill_context
from .config import SkillsConfig
from .limits import MAX_SKILL_CONTEXT_BYTES
from .registry import build_registry
from .rules import build_rule_catalog, render_file_rules, render_rule_diagnostics, rulebook_prompt_context, runtime_file_rule_result
from .state import load_rules_state


class SkillsContextProvider:
    """Per-dispatch contribution: skill catalog, file rules, then the rulebook.

    Rule context is independent of the skills config, exactly like the legacy runtime: the
    file-rule transform shipped the workspace ``AGENTS.md`` hierarchy and the rulebook whether
    or not skills were enabled. The skills catalog stays gated on ``enabled``.
    """

    def __init__(self, config: SkillsConfig) -> None:
        self._config = config

    def __call__(
        self,
        context: ToolContext,
        services: PluginServices,
    ) -> ContextContribution | tuple[ContextContribution, ...] | None:
        config = self._config
        workspace = context.require_workspace()
        static_parts: list[str] = []
        if config.enabled:
            registry = build_registry(workspace=workspace, config=config)
            tool_lookup = getattr(services, "tool_definition", None)
            read_tool_available = None if tool_lookup is None else tool_lookup("read") is not None
            catalog = catalog_skill_context(registry, read_tool_available=read_tool_available)
            if catalog:
                static_parts.append(catalog)
        rulebook_catalog = build_rule_catalog(workspace)
        if rulebook_catalog.entries or rulebook_catalog.diagnostics:
            rulebook = rulebook_prompt_context(rulebook_catalog)
            if rulebook:
                static_parts.append(rulebook)

        state, _version = load_rules_state(services)
        dynamic_parts: list[str] = []
        file_rules = runtime_file_rule_result(workspace=workspace, touched_paths=state.touched_paths)
        rendered_file_rules = render_file_rules(file_rules.contexts)
        if rendered_file_rules:
            dynamic_parts.append(rendered_file_rules)
        rule_diagnostics = render_rule_diagnostics(file_rules.diagnostics)
        if rule_diagnostics:
            dynamic_parts.append(rule_diagnostics)

        suffix = "\n[skills context truncated by runtime context policy]"
        contributions: list[ContextContribution] = []
        remaining = MAX_SKILL_CONTEXT_BYTES
        if static_parts:
            static_text = truncate_utf8("\n\n".join(static_parts), limit=remaining, suffix=suffix)
            remaining = max(0, remaining - len(static_text.encode("utf-8")))
            contributions.append(ContextContribution(content=static_text, cache_scope="static"))
        if dynamic_parts and remaining > 0:
            dynamic_text = truncate_utf8("\n\n".join(dynamic_parts), limit=remaining, suffix=suffix)
            contributions.append(ContextContribution(content=dynamic_text, cache_scope="dynamic"))
        if not contributions:
            return None
        return contributions[0] if len(contributions) == 1 else tuple(contributions)


def scoped_file_rules(request: FileRulesRequest, caller: PluginQueryCaller) -> FileRulesAnswer:
    result = runtime_file_rule_result(
        workspace=caller.workspace,
        touched_paths=tuple(request.paths),
        include_workspace_root=False,
    )
    text = "\n\n".join(part for part in (render_file_rules(result.contexts), render_rule_diagnostics(result.diagnostics)) if part)
    return FileRulesAnswer(truncate_utf8(text, limit=24 * 1024, suffix="\n[Scoped review rules truncated]"))


FILE_RULES_QUERY = FILE_RULES.bind(scoped_file_rules)
