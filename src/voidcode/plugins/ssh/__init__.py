"""Optional ``ssh`` plugin: allowlisted OpenSSH ``ssh://`` reader and ``ssh_exec`` tool."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.services import PluginServices

from .config import SshPluginConfig, parse_ssh_config
from .reader import make_ssh_reader
from .tool import create_ssh_exec_tool
from .transport import SshSessionPool


def _ssh_context(cfg: SshPluginConfig) -> Callable[[ToolContext, PluginServices], ContextContribution | None]:
    def _contribute(context: ToolContext, services: PluginServices) -> ContextContribution | None:
        _ = (context, services)
        if not cfg.hosts:
            return None
        summaries = [f"{alias} ({entry.destination}{':ro' if entry.read_only else ''})" for alias, entry in cfg.hosts.items()]
        return ContextContribution(
            content=f"Configured SSH hosts (read via ssh://<alias>/<path> or run via ssh_exec): {', '.join(summaries)}.",
            role="system",
            cache_scope="static",
        )

    return _contribute


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    """Create the optional ``ssh`` plugin from validated config."""
    parsed = parse_ssh_config(config)
    pool = SshSessionPool(parsed)
    return Plugin(
        tools=(create_ssh_exec_tool(parsed, pool=pool),),
        resource_readers=(make_ssh_reader(parsed, pool=pool),),
        context=_ssh_context(parsed),
        close=pool.close,
    )
