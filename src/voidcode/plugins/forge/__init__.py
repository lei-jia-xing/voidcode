"""Optional ``forge`` plugin providing read-only ``pr://``, ``issue://``, and ``ci://`` readers."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, parse_plugin_config

from .config import ForgeConfig
from .readers import make_forge_readers


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    """Create the optional ``forge`` plugin from validated configuration."""
    parsed = parse_plugin_config(config, "forge", ForgeConfig)
    return Plugin(resource_readers=make_forge_readers(parsed))
