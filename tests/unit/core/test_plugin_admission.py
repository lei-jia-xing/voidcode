"""Configuration belongs to the factory. The runtime owns admission and cleanup."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.core.plugins import PluginRuntime, PluginSource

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


def test_plugin_module_cache_reuses_identical_bytes_and_isolates_edits(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    root = tmp_path / "cached_mod"
    root.mkdir()
    entry = root / "__init__.py"
    code_v1 = (
        "from pathlib import Path\n"
        "from voidcode.sdk import Plugin\n"
        "MARKER = Path(__file__).with_name('imports.txt')\n"
        "MARKER.write_text(MARKER.read_text() + '1' if MARKER.exists() else '1')\n"
        "VERSION = 'v1'\n"
        "def create_plugin(config): return Plugin()\n"
    )
    entry.write_text(code_v1, encoding="utf-8")
    source = PluginSource(root=root, plugin_id="cached-mod", config={})

    with PluginRuntime((source,), workspace=workspace, revision_id="rev-1") as rt1:
        first_keys = list(rt1._cached_module_keys)
        assert len(first_keys) == 1
        assert (root / "imports.txt").read_text(encoding="utf-8") == "1"

        # Second runtime with identical bytes reuses the cached module (no second import side effect).
        with PluginRuntime((source,), workspace=workspace, revision_id="rev-2") as rt2:
            assert rt2._cached_module_keys == first_keys
            assert (root / "imports.txt").read_text(encoding="utf-8") == "1"

            # Same-second source edit gets a new digest & namespace without disturbing rt1/rt2.
            entry.write_text(code_v1.replace("VERSION = 'v1'", "VERSION = 'v2'"), encoding="utf-8")
            with PluginRuntime((source,), workspace=workspace, revision_id="rev-3") as rt3:
                assert rt3._cached_module_keys != first_keys
                assert (root / "imports.txt").read_text(encoding="utf-8") == "11"

    # Closing rt1/rt2 keeps the cached entry warm for the next runtime on the edited source.
    with PluginRuntime((source,), workspace=workspace, revision_id="rev-4") as rt4:
        v2_key = rt4._cached_module_keys[0]
        assert (root / "imports.txt").read_text(encoding="utf-8") == "11"

    # Once v2 has zero live refs, loading v3 evicts stale v2 immediately instead of waiting for LRU overflow.
    from voidcode.core.plugins._catalog import _PLUGIN_MODULE_CACHE

    entry.write_text(code_v1.replace("VERSION = 'v1'", "VERSION = 'v3'"), encoding="utf-8")
    with PluginRuntime((source,), workspace=workspace, revision_id="rev-5") as rt5:
        v3_key = rt5._cached_module_keys[0]
        assert v3_key != v2_key
        assert v2_key not in _PLUGIN_MODULE_CACHE
        assert v3_key in _PLUGIN_MODULE_CACHE
