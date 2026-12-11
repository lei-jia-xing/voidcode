"""The ``review`` command: governed child review of workspace Git changes."""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .git_reader import GIT_READER
from .review_plugin import ReviewCommand


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "review")
    return Plugin(commands=(ReviewCommand(),), resource_readers=(GIT_READER,))
