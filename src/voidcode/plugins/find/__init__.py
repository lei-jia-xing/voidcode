"""Behavioral ``find`` plugin: locate code by what it does, not its name."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .tool import find

__all__ = ["find", "create_plugin"]


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "find")
    return Plugin(tools=(find,))
