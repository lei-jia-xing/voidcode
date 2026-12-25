"""Zero-plugin core manages session and database without assuming files, shell, or model."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.cli import main
from voidcode.config import dumps_toml
from voidcode.core.storage.store import EventDraft, SessionStatus, StagedBudgetUpdate
from voidcode.sdk.services import PluginBudget


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "plugins": bundled_plugin_config(),
            }
        ),
        encoding="utf-8",
    )
    return workspace


def test_zero_plugins_core_manages_sessions_and_database(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    state_dir = tmp_path / "state"
    with open_core(workspace, state_dir=state_dir) as core:
        assert core.plugin_runtime.plugin_ids == ()
        assert not core.plugin_runtime.tool_bindings
        assert len(core.plugin_runtime.providers) == 0

        session = core.create_session("sess-zero-1")
        assert session.session_id == "sess-zero-1"
        assert session.status == "idle"

        sessions = core.sessions()
        assert len(sessions) == 1
        assert sessions[0].session_id == "sess-zero-1"

    # Reopening restores persisted state without plugins
    with open_core(workspace, state_dir=state_dir) as reopened:
        assert reopened.plugin_runtime.plugin_ids == ()
        assert not reopened.plugin_runtime.tool_bindings
        sessions = reopened.sessions()
        assert len(sessions) == 1
        assert sessions[0].session_id == "sess-zero-1"


def test_core_truth_and_catalog_surface_work_without_plugins(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    state_dir = tmp_path / "state"
    with open_core(workspace, state_dir=state_dir) as core:
        session_id = core.create_session("sess-status").session_id
        revision = core.revision_id
        core.store.commit_staged(
            session_id,
            run_id="run-status",
            revision_id=revision,
            events=(
                EventDraft("core.user_message", "client", "user", {"content": "hi"}),
                EventDraft("core.command_completed", "plugin.probe", "user", {"name": "usage", "result": {"status": "ok"}}),
            ),
            status=SessionStatus.IDLE,
            staged_budgets=(
                StagedBudgetUpdate(owner="goal", action="set", budget=PluginBudget(owner="goal", max_total_tokens=100)),
                StagedBudgetUpdate(owner="probe", action="set", budget=PluginBudget(owner="probe", max_total_tokens=50)),
            ),
        )
        assert {cmd.name for cmd in core.command_catalog().commands} == {"resume", "help", "reload"}
        assert core.store.event_type_counts(session_id) == {"core.command_completed": 1, "core.user_message": 1}
        assert core.reports.usage(session_id).turn_count == 0
        assert {item.owner: item.max_total_tokens for item in core.store.session_budgets(session_id)} == {"goal": 100, "probe": 50}
        help_res = core.invoke_command(session_id, "help", {}, expected_revision=revision)
        assert help_res.status == "ok" and "Available commands:" in (help_res.output or "")
        for removed in ("run", "show", "status", "session_status", "core.reload"):
            with pytest.raises(ValueError, match="Unknown command"):
                core.invoke_command(session_id, removed, {}, expected_revision=revision)


def test_core_help_stays_read_only_direct_receipt(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"policy": {"approval_mode": "ask", "read_only": True}, "plugins": bundled_plugin_config()}),
        encoding="utf-8",
    )
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session_id = core.create_session("sess-ro").session_id
        before = core.store.events(session_id)
        result = core.invoke_command(session_id, "help", {}, expected_revision=core.revision_id)
        assert result.status == "ok"
        detail = core.invoke_command(session_id, "help", {"name": "help"}, expected_revision=core.revision_id)
        assert detail.status == "ok"
        assert detail.output is not None and "owner: core" in detail.output
        assert "invocation: /help [name]" in (detail.output or "")
        assert detail.data is not None and detail.data["command"]["name"] == "help"  # type: ignore[index]
        unknown = core.invoke_command(session_id, "help", {"name": "hel"}, expected_revision=core.revision_id)
        assert unknown.status == "error"
        assert unknown.error is not None and "Unknown command 'hel'" in unknown.error and "help" in unknown.error
        assert core.store.events(session_id) == before


def test_zero_plugin_example_disables_every_bundled_plugin_and_loads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/zero-plugins/voidcode.toml"
    config = tomllib.loads(example.read_text(encoding="utf-8"))
    assert set(config["plugins"]) == set(BUNDLED_PLUGIN_IDS)
    assert all(entry == {"enabled": False} for entry in config["plugins"].values())

    # Run the actual documented CLI against a byte-identical copy of the
    # example, rather than synthesizing another no-plugin configuration.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shutil.copyfile(example, workspace / "voidcode.toml")
    args = ["--workspace", str(workspace), "--state-dir", str(tmp_path / "state"), "--json"]
    assert main([*args, "rpc", "catalog"]) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert {cmd["name"] for cmd in catalog["commands"]} == {"resume", "help", "reload"}
    assert all(cmd["owner"] == "core" for cmd in catalog["commands"])

    assert main([*args, "session", "new", "--session", "demo"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["session_id"] == "demo" and created["status"] == "idle"
    assert main([*args, "session", "list"]) == 0
    sessions = json.loads(capsys.readouterr().out)
    assert [row["session_id"] for row in sessions["sessions"]] == ["demo"]
