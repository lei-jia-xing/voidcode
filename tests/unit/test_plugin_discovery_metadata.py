"""Plugin discovery and plugin.json metadata at admission."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from voidcode.bootstrap import admit_live, bundled_sources, config_from_snapshot, discover_plugin_entries, merged_entries, restore_admission
from voidcode.config import PluginEntry, parse_config
from voidcode.sdk.commands import CommandCatalog, PluginCatalogEntry

_MINIMAL_PLUGIN = """
from voidcode.sdk.plugin import Plugin


def create_plugin(config=None):
    return Plugin()
"""


def _all_bundled_disabled() -> dict[str, object]:
    return bundled_plugin_config()


def _discovered(tmp_path: Path, plugin_id: str = "myplug", *, manifest: dict[str, object] | None = None) -> Path:
    root = tmp_path / ".voidcode" / "plugins" / plugin_id
    root.mkdir(parents=True)
    (root / "__init__.py").write_text(_MINIMAL_PLUGIN, encoding="utf-8")
    if manifest is not None:
        (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _config(plugins: dict[str, object]) -> object:
    return parse_config({"schema_version": 1, "plugins": plugins})


def test_discovery_finds_workspace_plugin_without_config_entry(tmp_path: Path) -> None:
    _discovered(tmp_path)
    entries = discover_plugin_entries(tmp_path)
    assert set(entries) == {"myplug"}
    assert entries["myplug"].path == ".voidcode/plugins/myplug"
    assert entries["myplug"].enabled is True


def test_discovery_ignores_non_plugin_directories(tmp_path: Path) -> None:
    base = tmp_path / ".voidcode" / "plugins"
    (base / "notes").mkdir(parents=True)
    (base / "notes" / "readme.txt").write_text("hi", encoding="utf-8")
    (base / "afile.py").write_text("# not a dir", encoding="utf-8")
    assert discover_plugin_entries(tmp_path) == {}


def test_discovery_rejects_invalid_plugin_id_directory(tmp_path: Path) -> None:
    _discovered(tmp_path, "Bad Name")
    with pytest.raises(ValueError, match="not a valid plugin id"):
        discover_plugin_entries(tmp_path)


def test_explicit_config_overrides_discovery(tmp_path: Path) -> None:
    _discovered(tmp_path)
    config = _config({**_all_bundled_disabled(), "myplug": {"enabled": False}})
    entries = merged_entries(config, bundled_sources(), discover_plugin_entries(tmp_path))
    assert entries["myplug"].enabled is False


def test_admit_live_discovers_and_records_metadata(tmp_path: Path) -> None:
    _discovered(tmp_path, manifest={"name": "My Plug", "version": "1.2.3", "description": "demo"})
    config = _config(dict(_all_bundled_disabled()))
    admission = admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-disc")
    assert [plugin.plugin_id for plugin in admission.plugins] == ["myplug"]
    metadata = admission.revision_payload["plugin_metadata"]
    assert isinstance(metadata, Mapping)
    assert dict(metadata["myplug"]) == {"name": "My Plug", "version": "1.2.3", "description": "demo"}
    assert "plugin_sources" not in admission.revision_payload


def test_malformed_plugin_json_refused_at_admission(tmp_path: Path) -> None:
    root = _discovered(tmp_path)
    (root / "plugin.json").write_text("{not json", encoding="utf-8")
    config = _config(dict(_all_bundled_disabled()))
    with pytest.raises(ValueError, match="unreadable plugin.json"):
        admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-bad")

    (root / "plugin.json").write_text(json.dumps({"version": 3}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a string"):
        admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-bad2")


def test_command_catalog_round_trips_plugin_entries() -> None:
    catalog = CommandCatalog(
        revision_id="rev-1",
        commands=(),
        plugins=(PluginCatalogEntry(id="myplug", name="My Plug", version="1.0", description="demo"),),
    )
    restored = CommandCatalog.from_payload(catalog.as_payload())
    assert restored.plugins == catalog.plugins
    assert restored.as_payload()["plugins"][0]["version"] == "1.0"


def test_command_catalog_displays_discovered_plugin_metadata(tmp_path: Path) -> None:
    from tests.fixtures.core_factory import bundled_plugin_config, open_core_for_test
    from voidcode.config import dumps_toml

    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    _discovered(workspace, manifest={"name": "My Plug", "version": "2.0", "description": "demo plugin"})
    config = {"schema_version": 1, "plugins": bundled_plugin_config()}
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")

    core = open_core_for_test(tmp_path)
    catalog = core.command_catalog()
    assert [entry.id for entry in catalog.plugins] == ["myplug"]
    entry = catalog.plugins[0]
    assert entry.name == "My Plug"
    assert entry.version == "2.0"
    assert entry.description == "demo plugin"
    assert entry.description == "demo plugin"


def test_merged_entries_without_discovery_unchanged(tmp_path: Path) -> None:
    config = _config({})
    entries = merged_entries(config, bundled_sources())
    assert entries["files"].enabled is True
    assert entries["archive"].enabled is False
    assert PluginEntry(enabled=True) == PluginEntry(enabled=True)


def test_restore_admission_ignores_unadmitted_discovered_workspace_plugins(tmp_path: Path) -> None:
    """Writing a new .voidcode/plugins/<id> directory before reload must not break recorded recovery."""
    config = _config(dict(_all_bundled_disabled()))
    sources = bundled_sources()
    initial = admit_live(config, workspace=tmp_path, bundled_sources=sources, revision_id="rev-before")
    assert [plugin.plugin_id for plugin in initial.plugins] == []

    # A new workspace plugin appears on disk before any reload admits it.
    _discovered(tmp_path, "greeter")

    restored_before = restore_admission(
        initial.revision_payload,
        initial.private_snapshot,
        revision_id="rev-before",
        workspace=tmp_path,
        bundled_sources=sources,
        config=config_from_snapshot(initial.private_snapshot),
    )
    assert [plugin.plugin_id for plugin in restored_before.plugins] == []

    # Live admission (reload) discovers and records greeter; restoring that revision preserves it.
    reloaded = admit_live(config, workspace=tmp_path, bundled_sources=sources, revision_id="rev-after")
    assert [plugin.plugin_id for plugin in reloaded.plugins] == ["greeter"]
    restored_after = restore_admission(
        reloaded.revision_payload,
        reloaded.private_snapshot,
        revision_id="rev-after",
        workspace=tmp_path,
        bundled_sources=sources,
        config=config_from_snapshot(reloaded.private_snapshot),
    )
    assert [plugin.plugin_id for plugin in restored_after.plugins] == ["greeter"]
