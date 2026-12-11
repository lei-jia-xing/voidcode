"""The ``btw`` command: answer one side question from the conversation window."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .btw_plugin import BtwCommand


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "btw")
    return Plugin(commands=(BtwCommand(),))
