"""Every bundled plugin factory refuses unknown config keys at admission time.

A typo'd or stale key under ``[plugins.<id>.config]`` must fail visibly instead
of being silently recorded into the private snapshot.
"""

from __future__ import annotations

import importlib

import pytest

from voidcode.bootstrap import BUNDLED_PLUGIN_IDS


@pytest.mark.parametrize("plugin_id", BUNDLED_PLUGIN_IDS)
def test_bundled_plugin_rejects_unknown_config_keys(plugin_id: str) -> None:
    module = importlib.import_module(f"voidcode.plugins.{plugin_id.replace('-', '_')}")
    with pytest.raises(ValueError, match="bogus|unsupported|accepts no configuration"):
        module.create_plugin({"bogus": 1})
