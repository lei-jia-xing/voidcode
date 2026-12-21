"""Hooks plugin: user argv hooks for the four surfaces the core offers."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin

from .hook_config import parse_hooks_config
from .hooks_plugin import ToolHooks


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    parsed = parse_hooks_config(config)
    hooks = ToolHooks(parsed)
    enabled = parsed.enabled
    return Plugin(
        pre_tool=hooks.pre_tool if enabled and parsed.pre_tool_rules else None,
        # Core matching understands exact names or a literal "*" only. The plugin's
        # executor applies the configured fnmatch filter, so every configured glob
        # must reach it through the wildcard registration.
        pre_tool_match=("*",),
        pre_tool_mutating=True,
        post_tool=hooks.post_tool if enabled and parsed.post_tool_rules else None,
        post_tool_match=("*",),
        post_tool_mutating=True,
        session_start=hooks.lifecycle if enabled and parsed.on_session_start else None,
        session_end=hooks.lifecycle if enabled and parsed.on_session_end else None,
    )
