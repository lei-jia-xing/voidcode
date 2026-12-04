"""Bundled plugin exposing the model-facing structured ``ask`` tool."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin

from .tool import AskTool

__all__ = ["AskTool", "create_plugin"]


def create_plugin(_config: Mapping[str, object] | None = None) -> Plugin:
    return Plugin(tools=(AskTool(),))
