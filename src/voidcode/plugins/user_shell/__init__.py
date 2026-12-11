"""The ``!`` command plugin."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .user_shell_plugin import ShellCommand


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "user_shell")
    return Plugin(commands=(ShellCommand(),))
