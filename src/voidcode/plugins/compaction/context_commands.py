"""Command, view, and query adapters for context statistics."""

from __future__ import annotations

from voidcode.capabilities.context_queries import CONTEXT_STATS, ContextStatsReport, ContextStatsRequest
from voidcode.sdk.arguments import NoArguments
from voidcode.sdk.commands import (
    Command,
    CommandInvocation,
    CommandPresentation,
    CommandResult,
    SlashEntry,
    command,
    present,
)
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import PluginView, ViewContent, view

from .compaction_plugin import CompactionConfig
from .context_render import render_context_markdown, render_context_ui
from .context_stats import ContextStatsCache, collect_context_stats


def create_context_command(config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> Command:

    def _capture(services: PluginServices) -> tuple[ContextStatsReport, UiViewData]:
        report = collect_context_stats(services, config)
        if cache is not None:
            cache.put(services.session_info().session_id, report)
        return report, render_context_ui(report)

    def prepare_input(invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = invocation
        _report, view_data = _capture(services)
        return present("Context Usage & Compaction", view_data)

    @command(
        args=NoArguments,
        prepare_input=prepare_input,
        name="context",
        description="Inspect current context window breakdown, prompt cache, and compaction savings.",
        effects=frozenset({ToolEffect.READ}),
        entry=SlashEntry(path=("context",)),
        busy_gate=False,
    )
    def handle(args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = (args, invocation)
        report, view_data = _capture(services)
        return CommandResult(
            status="ok",
            output=render_context_markdown(report),
            data=report.as_payload(),
            presentation=present("Context Usage & Compaction", view_data),
        )

    return handle


def create_context_view(config: CompactionConfig, *, cache: ContextStatsCache | None = None) -> PluginView:
    """Declarative plugin view exposing context breakdown and compaction savings."""

    @view(name="context")
    def render(session_id: str, services: PluginServices) -> ViewContent:
        report = collect_context_stats(services, config)
        if cache is not None:
            cache.put(session_id, report)
        return ViewContent("Context Usage & Compaction", render_context_ui(report), placement="overlay")

    return render


def query_context_stats(cache: ContextStatsCache, _request: ContextStatsRequest, caller: PluginQueryCaller) -> ContextStatsReport | None:
    """Return cached telemetry for ``caller.session_id`` when available."""
    return cache.get(caller.session_id)


def create_context_query(cache: ContextStatsCache):
    """Bind the optional ``context.stats`` capability query to ``cache``."""
    return CONTEXT_STATS.bind(lambda request, caller: query_context_stats(cache, request, caller))


__all__ = ["create_context_command", "create_context_view", "create_context_query", "query_context_stats"]
