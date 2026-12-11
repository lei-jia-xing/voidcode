"""Bundled plugin exposing the model-facing structured ``ask`` tool."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .tool import AskTool

__all__ = ["AskTool", "create_plugin"]


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "ask")
    return Plugin(tools=(AskTool(),))
