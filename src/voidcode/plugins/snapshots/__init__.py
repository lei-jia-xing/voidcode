"""Workspace file snapshot plugin: pre-change CAS snapshots and file-level undo for `/rewind`."""

from __future__ import annotations

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin

from .snapshots_plugin import create_snapshots_plugin, prepare_snapshots_deactivation


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    _coord, plugin = create_snapshots_plugin(config)
    assert isinstance(plugin, Plugin)
    return plugin


__all__ = ["create_plugin", "prepare_snapshots_deactivation"]
