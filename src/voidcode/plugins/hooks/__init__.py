"""Hooks plugin: user argv hooks for the four surfaces the core offers."""

from collections.abc import Mapping

from voidcode.sdk.hooks import PostToolHook, PreToolHook
from voidcode.sdk.plugin import Plugin

from .hook_config import parse_hooks_config
from .hooks_plugin import ToolHooks


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    parsed = parse_hooks_config(config)
    hooks = ToolHooks(parsed)
    enabled = parsed.enabled
    # Core matches exact names and the literal wildcard; the plugin executor
    # applies configured fnmatch globs before spawning commands.
    return Plugin(
        pre_tool=PreToolHook(hooks.pre_tool, match=("*",), mutating=True) if enabled and parsed.pre_tool_rules else None,
        post_tool=PostToolHook(hooks.post_tool, match=("*",), mutating=True) if enabled and parsed.post_tool_rules else None,
        run_start=hooks.lifecycle if enabled and parsed.on_run_start else None,
        run_end=hooks.lifecycle if enabled and parsed.on_run_end else None,
    )
