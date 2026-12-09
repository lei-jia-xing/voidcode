"""Command, view, and query adapters for context statistics."""

from __future__ import annotations

from typing import ClassVar

from voidcode.capabilities.context_queries import CONTEXT_STATS, ContextStatsReport, ContextStatsRequest
from voidcode.sdk import ui
from voidcode.sdk.arguments import NoArguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandPresentation, CommandResult, PydanticCommand, SlashEntry
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import PluginViewDescriptor

from .compaction_plugin import CompactionConfig
from .context_render import render_context_markdown, render_context_ui
from .context_stats import ContextStatsCache, collect_context_stats


class ContextCommand(PydanticCommand[NoArguments]):
    """``/context``: inspect context window breakdown, prompt cache, and compaction savings."""

    args_model = NoArguments

    def __init__(self, config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> None:
        self._config = config
        self._cache = cache

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="context",
        description="Inspect current context window breakdown, prompt cache, and compaction savings.",
        effects=frozenset({ToolEffect.READ}),
        entry=SlashEntry(path=("context",)),
        busy_gate=False,
    )

    def _capture(self, services: PluginServices) -> tuple[ContextStatsReport, UiViewData]:
        report = collect_context_stats(services, self._config)
        if self._cache is not None:
            self._cache.put(services.session_info().session_id, report)
        return report, render_context_ui(report)

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = invocation
        _report, view_data = self._capture(services)
        return ui.ui_presentation(title="Context Usage & Compaction", root=view_data.root)

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = (args, invocation)
        report, view_data = self._capture(services)
        return CommandResult(
            status="ok",
            output=render_context_markdown(report),
            data=report.as_payload(),
            presentation=ui.ui_presentation(title="Context Usage & Compaction", root=view_data.root),
        )


class ContextStatsView:
    """Declarative plugin view exposing context breakdown and compaction savings."""

    name: str = "context"

    def __init__(self, config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> None:
        self._config = config
        self._cache = cache

    def render(self, session_id: str, services: PluginServices) -> PluginViewDescriptor:
        report = collect_context_stats(services, self._config)
        if self._cache is not None:
            self._cache.put(session_id, report)
        view_data = render_context_ui(report)
        return ui.ui_view(
            owner="compaction",
            name=self.name,
            title="Context Usage & Compaction",
            root=view_data.root,
            live=False,
            placement="overlay",
        )


def query_context_stats(cache: ContextStatsCache, _request: ContextStatsRequest, caller: PluginQueryCaller) -> ContextStatsReport | None:
    """Return cached telemetry for ``caller.session_id`` when available."""
    return cache.get(caller.session_id)


def create_context_query(cache: ContextStatsCache):
    """Bind the optional ``context.stats`` capability query to ``cache``."""
    return CONTEXT_STATS.bind(lambda request, caller: query_context_stats(cache, request, caller))


__all__ = ["ContextCommand", "ContextStatsView", "create_context_query", "query_context_stats"]
