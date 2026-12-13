"""Runtime coverage for the pure lifecycle transforms activation relies on."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.reload_plugin import write_reload_plugin
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.core.services import RuntimeServices
from voidcode.core.storage.store import PluginStateRow, SqliteStore
from voidcode.sdk.services import StateConflict

PLUGIN_ID = "reload-fixture"


def _source(path: Path) -> PluginSource:
    return PluginSource(root=path, plugin_id=PLUGIN_ID, config={})


def test_deactivation_transforms_run_in_the_runtime(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", deactivation="pause")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with PluginRuntime((_source(source),), workspace=workspace, revision_id="rev-lifecycle") as runtime:
        row = PluginStateRow(PLUGIN_ID, "session", "sess-1", {"note": "v1"}, 3, 1, "rev-lifecycle")
        paused = runtime.prepare_deactivation(row, 7)
        assert paused is not None
        assert paused.payload == {"note": "v1", "paused": True, "tip": 7}
        assert paused.expected_version == row.version
        assert paused.schema_version == row.schema_version
        assert paused.scope_key == row.scope_key
        shared = PluginStateRow(PLUGIN_ID, "workspace", str(workspace), {"note": "v1"}, 1, 1, "rev-lifecycle")
        workspace_copy = runtime.prepare_deactivation(shared, None)
        assert workspace_copy is not None
        assert workspace_copy.payload == {"note": "v1", "paused": True, "tip": None}


def test_unsupported_and_failing_transforms_are_visible(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    write_reload_plugin(plain, tool_output="v1")
    failing = tmp_path / "failing"
    write_reload_plugin(failing, tool_output="v1", deactivation="raise")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    row = PluginStateRow(PLUGIN_ID, "session", "s", {}, 1, 1, "rev-plain")
    with PluginRuntime((_source(plain),), workspace=workspace, revision_id="rev-plain") as runtime:
        assert runtime.prepare_deactivation(row, 1) is None
    with PluginRuntime((_source(failing),), workspace=workspace, revision_id="rev-failing") as runtime:
        with pytest.raises(ValueError, match="state deactivation"):
            runtime.prepare_deactivation(row, 1)


def test_lifecycle_hook_arity_is_enforced_before_activation(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", deactivation="pause")
    module = source / "__init__.py"
    old = "def prepare_deactivate(state, scope, scope_key, tip_sequence):"
    module.write_text(module.read_text(encoding="utf-8").replace(old, "def prepare_deactivate(state, scope):"), encoding="utf-8")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(ValueError, match="prepare_deactivate callback"):
        with PluginRuntime((_source(source),), workspace=workspace, revision_id="rev-arity"):
            pass


def test_state_writes_share_one_lease_version_and_validate_before_staging(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, state_schema={"type": "object", "required": ["counts"], "properties": {"counts": {"type": "array"}}})
    with SqliteStore(tmp_path / "state.db") as store:
        revision = store.put_revision({"plugins": [PLUGIN_ID]})
        store.record_workspace_revision(str(tmp_path), revision)
        store.create_session("s", str(tmp_path), revision)
        with PluginRuntime((_source(source),), workspace=tmp_path, revision_id=revision, store=store) as runtime:
            lease = runtime._open_lease(owner=PLUGIN_ID, session_id="s", run_id="run", invocation_id="test", actor="model", readonly=False)
            try:
                services = RuntimeServices(runtime, lease)
                counts = [1]
                assert services.replace_state({"counts": counts}, expected_version=0) == 1
                counts.append(2)
                assert services.get_state() == ({"counts": (1,)}, 1)
                with pytest.raises(ValueError, match="declared state schema"):
                    services.replace_state({"counts": 2}, expected_version=1)
                with pytest.raises(StateConflict):
                    services.replace_state({"counts": counts}, expected_version=0)
                assert services.get_state() == ({"counts": (1,)}, 1)
                assert services.replace_state({"counts": counts}, expected_version=1) == 1
                assert services.get_state() == ({"counts": (1, 2)}, 1)
                assert store.plugin_state(PLUGIN_ID, "session", "s") == (None, 0)
            finally:
                runtime._revoke_lease(lease)
