"""The official ``web`` plugin: search and fetch pages over HTTP(S).

Search runs against the first configured backend; fetch retrieves one page and
renders it to Markdown. Credentials and endpoint overrides come from the
process environment. The plugin keeps no state of its own.
"""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .web_fetch import web_fetch_tool
from .web_search import web_search_tool


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "web")
    return Plugin(tools=(web_search_tool, web_fetch_tool))
