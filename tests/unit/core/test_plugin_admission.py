"""Configuration belongs to the factory. The runtime owns admission and cleanup."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.sdk.plugin import StateSchema

_STRICT_PLUGIN = """
from voidcode.sdk.plugin import Plugin, strict_plugin_config


def create_plugin(config):
    options = strict_plugin_config(config, "strict", allowed=("level",))
    level = options.get("level")
    if type(level) is not int or level < 0:
        raise ValueError("level must be a non-negative integer")
    return Plugin()
"""

_FREE_PLUGIN = """
from voidcode.sdk.plugin import Plugin


def create_plugin(config=None):
    _ = config
    return Plugin()
"""

_CLOSING_PLUGIN = """
from pathlib import Path

from voidcode.sdk.plugin import Plugin

MARKER = Path(__file__).with_name("closed.txt")


def _close():
    MARKER.write_text("closed", encoding="utf-8")


def create_plugin(config=None):
    _ = config
    return Plugin(close=_close)
"""


def _source(tmp_path: Path, name: str, text: str, config: dict[str, object]) -> PluginSource:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "__init__.py").write_text(text, encoding="utf-8")
    return PluginSource(root=root, plugin_id=name, config=config)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


@pytest.mark.parametrize("schema", [{"type": "nonesuch"}, {"$defs": {"x": {"type": "bogus"}}}])
def test_invalid_state_schema_rejected_at_construction(schema: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="plugin state schema"):
        StateSchema(schema=schema)


@pytest.mark.parametrize("config", [{}, {"level": "high"}, {"level": -1}, {"level": True}, {"level": 1, "surprise": True}])
def test_factory_refuses_invalid_config(tmp_path: Path, config: dict[str, object]) -> None:
    source = _source(tmp_path, "strict", _STRICT_PLUGIN, config)
    with pytest.raises(ValueError, match="non-negative integer|unsupported keys"):
        PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1")


def test_strict_config_accepts_injected_keys(tmp_path: Path) -> None:
    source = _source(
        tmp_path,
        "strict",
        _STRICT_PLUGIN,
        {"level": 3, "providers": {"endpoint": {"api_key": "x"}}, "model_roles": {"fast": "endpoint/m"}},
    )
    with PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1"):
        pass


def test_factory_can_accept_arbitrary_config(tmp_path: Path) -> None:
    source = _source(tmp_path, "free", _FREE_PLUGIN, {"anything": [1, "two", {"three": True}]})
    with PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1"):
        pass


def test_duplicate_ids_fail_before_any_factory_runs(tmp_path: Path) -> None:
    source = _source(tmp_path, "strict", _STRICT_PLUGIN, {})
    with pytest.raises(ValueError, match="Duplicate plugin id"):
        PluginRuntime((source, source), workspace=_workspace(tmp_path), revision_id="rev-1")


def test_failed_admission_closes_previous_plugins(tmp_path: Path) -> None:
    first = _source(tmp_path, "closing", _CLOSING_PLUGIN, {})
    second = _source(tmp_path, "strict", _STRICT_PLUGIN, {})
    with pytest.raises(ValueError, match="non-negative integer"):
        PluginRuntime((first, second), workspace=_workspace(tmp_path), revision_id="rev-1")
    assert (tmp_path / "closing" / "closed.txt").read_text(encoding="utf-8") == "closed"
