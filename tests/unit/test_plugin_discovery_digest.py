"""Plugin discovery, plugin.json metadata, and source-digest pinning at admission."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from voidcode.bootstrap import (
    BUNDLED_PLUGIN_IDS,
    admit_live,
    bundled_sources,
    config_from_snapshot,
    discover_plugin_entries,
    merged_entries,
    restore_admission,
)
from voidcode.config import PluginEntry, parse_config
from voidcode.sdk.commands import CommandCatalog, PluginCatalogEntry

_MINIMAL_PLUGIN = """
from voidcode.sdk.plugin import Plugin


def create_plugin(config=None):
    return Plugin()
"""


def _all_bundled_disabled() -> dict[str, object]:
    return {plugin_id: {"enabled": False} for plugin_id in BUNDLED_PLUGIN_IDS}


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


def test_admit_live_discovers_and_records_source(tmp_path: Path) -> None:
    _discovered(tmp_path, manifest={"name": "My Plug", "version": "1.2.3", "description": "demo"})
    config = _config(dict(_all_bundled_disabled()))
    admission = admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-disc")
    assert [plugin.plugin_id for plugin in admission.plugins] == ["myplug"]
    sources = admission.revision_payload["plugin_sources"]
    assert isinstance(sources, Mapping)
    record = sources["myplug"]
    assert record["name"] == "My Plug"
    assert record["version"] == "1.2.3"
    assert record["description"] == "demo"
    assert len(record["sha256"]) == 64


def test_malformed_plugin_json_refused_at_admission(tmp_path: Path) -> None:
    root = _discovered(tmp_path)
    (root / "plugin.json").write_text("{not json", encoding="utf-8")
    config = _config(dict(_all_bundled_disabled()))
    with pytest.raises(ValueError, match="unreadable plugin.json"):
        admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-bad")

    (root / "plugin.json").write_text(json.dumps({"version": 3}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a string"):
        admit_live(config, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-bad2")


def _admitted(tmp_path: Path, plugin_id: str, *, bundled: dict[str, Path] | None = None) -> tuple[object, object, object]:
    root = tmp_path / "src" / plugin_id
    root.mkdir(parents=True)
    (root / "__init__.py").write_text(_MINIMAL_PLUGIN, encoding="utf-8")
    if bundled is None:
        config = _config({plugin_id: {"path": str(root), "enabled": True}})
        sources: dict[str, Path] = {}
    else:
        config = _config({})
        sources = bundled
    admission = admit_live(
        config,
        workspace=tmp_path,
        bundled_sources=sources,
        revision_id=f"rev-{plugin_id}",
    )
    return root, admission, config


def _restore(tmp_path: Path, admission: object, *, bundled: dict[str, Path] | None = None) -> object:
    snapshot = admission.private_snapshot  # ty: ignore[attr-defined]
    return restore_admission(
        admission.revision_payload,  # ty: ignore[attr-defined]
        snapshot,
        revision_id=admission.revision_id,  # ty: ignore[attr-defined]
        workspace=tmp_path,
        bundled_sources=bundled or {},
        config=config_from_snapshot(snapshot),
    )


def test_user_plugin_source_drift_refused_on_restore(tmp_path: Path) -> None:
    root, admission, _config_obj = _admitted(tmp_path, "userplug")
    _restore(tmp_path, admission)

    (root / "__init__.py").write_text(_MINIMAL_PLUGIN + "\n# drifted\n", encoding="utf-8")
    with pytest.raises(ValueError, match="source changed since this revision was admitted"):
        _restore(tmp_path, admission)


def test_pycache_churn_does_not_count_as_drift(tmp_path: Path) -> None:
    root, admission, _config_obj = _admitted(tmp_path, "userplug")
    cache = root / "__pycache__"
    cache.mkdir()
    (cache / "__init__.cpython-314.pyc").write_bytes(b"stale bytecode")
    _restore(tmp_path, admission)  # must not raise


def test_bundled_plugin_source_drift_not_pinned(tmp_path: Path) -> None:
    root = tmp_path / "bundled" / "bundledone"
    root.mkdir(parents=True)
    (root / "__init__.py").write_text(_MINIMAL_PLUGIN, encoding="utf-8")
    bundled = {"bundledone": root}
    _root, admission, _config_obj = _admitted(tmp_path, "bundledone", bundled=bundled)
    (root / "__init__.py").write_text(_MINIMAL_PLUGIN + "\n# product upgrade\n", encoding="utf-8")
    # Bundled sources ride the product build: restart imports current source.
    _restore(tmp_path, admission, bundled=bundled)


def test_command_catalog_round_trips_plugin_entries() -> None:
    catalog = CommandCatalog(
        revision_id="rev-1",
        commands=(),
        plugins=(PluginCatalogEntry(id="myplug", name="My Plug", version="1.0", source_sha256="ab" * 32),),
    )
    restored = CommandCatalog.from_payload(catalog.as_payload())
    assert restored.plugins == catalog.plugins
    assert restored.as_payload()["plugins"][0]["source_sha256"] == "ab" * 32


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
    assert entry.source_sha256 is not None and len(entry.source_sha256) == 64


def test_merged_entries_without_discovery_unchanged(tmp_path: Path) -> None:
    config = _config({})
    entries = merged_entries(config, bundled_sources())
    assert entries["files"].enabled is True
    assert entries["archive"].enabled is False
    assert PluginEntry(enabled=True) == PluginEntry(enabled=True)
