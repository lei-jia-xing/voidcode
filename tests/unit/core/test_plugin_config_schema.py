"""Plugin config_schema admission validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.sdk.plugin import Plugin

_SCHEMA_PLUGIN = """
from voidcode.sdk.plugin import Plugin


def create_plugin(config=None):
    _ = config
    return Plugin(
        config_schema={
            "type": "object",
            "properties": {"level": {"type": "integer", "minimum": 0}},
            "required": ["level"],
            "additionalProperties": False,
        },
    )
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
    return Plugin(config_schema={"type": "object", "required": ["needed"]}, close=_close)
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


def test_invalid_config_schema_rejected_at_plugin_construction() -> None:
    with pytest.raises(ValueError, match="plugin config schema"):
        Plugin(config_schema={"type": "nonesuch"})  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="plugin config schema"):
        Plugin(config_schema={"$defs": {"x": {"type": "bogus"}}})  # ty: ignore[invalid-argument-type]


def test_config_schema_violation_refused_at_admission(tmp_path: Path) -> None:
    source = _source(tmp_path, "strict", _SCHEMA_PLUGIN, {"level": "high"})
    with pytest.raises(ValueError, match="config does not match its declared config_schema"):
        PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1")


def test_config_schema_minimum_and_additional_properties(tmp_path: Path) -> None:
    below = _source(tmp_path, "strict", _SCHEMA_PLUGIN, {"level": -1})
    with pytest.raises(ValueError, match="config_schema"):
        PluginRuntime((below,), workspace=_workspace(tmp_path), revision_id="rev-1")

    extra = _source(tmp_path, "strict", _SCHEMA_PLUGIN, {"level": 1, "surprise": True})
    with pytest.raises(ValueError, match="config_schema"):
        PluginRuntime((extra,), workspace=_workspace(tmp_path), revision_id="rev-1")


def test_config_schema_excludes_injected_keys(tmp_path: Path) -> None:
    # The product layer injects providers (and model_roles for the providers plugin);
    # a strict schema must not fail on keys the plugin never authored.
    source = _source(
        tmp_path,
        "strict",
        _SCHEMA_PLUGIN,
        {"level": 3, "providers": {"endpoint": {"api_key": "x"}}, "model_roles": {"fast": "endpoint/m"}},
    )
    with PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1"):
        pass


def test_plugin_without_config_schema_accepts_any_config(tmp_path: Path) -> None:
    source = _source(tmp_path, "free", _FREE_PLUGIN, {"anything": [1, "two", {"three": True}]})
    with PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1"):
        pass


def test_config_schema_refusal_still_closes_factory_plugin(tmp_path: Path) -> None:
    source = _source(tmp_path, "closing", _CLOSING_PLUGIN, {})
    with pytest.raises(ValueError, match="config_schema"):
        PluginRuntime((source,), workspace=_workspace(tmp_path), revision_id="rev-1")
    assert (tmp_path / "closing" / "closed.txt").read_text(encoding="utf-8") == "closed"
