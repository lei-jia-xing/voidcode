"""First boot without ``voidcode.toml``: providerless core, strict everywhere else."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode.bootstrap import open_core
from voidcode.core.engine import MODEL_CONFIGURATION_GUIDANCE
from voidcode.core.storage.store import SqliteStore
from voidcode.projections.session import show_session
from voidcode.sdk.commands import SlashEntry
from voidcode.sdk.services import ModelQueryModelUnavailable

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _fresh_workspace(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace, tmp_path / "state"


def test_fresh_state_without_config_opens_providerless_and_keeps_commands(tmp_path: Path) -> None:
    """No file is required on first boot, but nothing pretends a model or provider exists."""
    workspace, state = _fresh_workspace(tmp_path)
    with open_core(workspace, state_dir=state) as core:
        assert core.config.model is None
        assert not (workspace / "voidcode.toml").exists()
        revision = core.revision_id
        core.create_session("fresh-session")

        catalog = core.command_catalog()
        core_commands = {command.name: command for command in catalog.commands if command.owner == "core"}
        assert set(core_commands) == {"resume", "help", "reload"}
        assert core_commands["resume"].entry is None
        assert core_commands["help"].entry == SlashEntry(path=("help",), argument="name")
        assert core_commands["reload"].entry == SlashEntry()

        help_result = core.invoke_command("fresh-session", "help", {}, expected_revision=revision)
        assert help_result.status == "ok"
        assert "Available commands:" in (help_result.output or "")

        shown = show_session(core, "fresh-session")
        assert {key: shown[key] for key in ("session_id", "status", "run_id", "revision_id", "turn", "last_event_sequence")} == {
            "session_id": "fresh-session",
            "status": "idle",
            "run_id": None,
            "revision_id": revision,
            "turn": 0,
            "last_event_sequence": 0,
        }
        assert core.store.event_type_counts("fresh-session") == {}
        assert core.reports.usage("fresh-session").turn_count == 0
        assert core.store.session_budgets("fresh-session") == ()

        failed = core.run("hello", session_id="fresh-session")
        assert failed.status == "failed"
        assert failed.error == MODEL_CONFIGURATION_GUIDANCE
        with pytest.raises(ModelQueryModelUnavailable, match="no model configured"):
            core.governed_model_query("fresh-session", "hello")

        assert not (workspace / "voidcode.toml").exists()
        assert (state / "voidcode.db").is_file()
        assert list((state / "private").glob("*.json"))


def test_fresh_cli_catalog_without_config_opens(tmp_path: Path) -> None:
    workspace, state = _fresh_workspace(tmp_path)
    script = """\
import sys
from voidcode.cli import main

status = main(sys.argv[1:])
for package in ("mcp", "lsprotocol"):
    assert package not in sys.modules, package
raise SystemExit(status)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            script,
            "--workspace",
            str(workspace),
            "--state-dir",
            str(state),
            "rpc",
            "catalog",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT / "src")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert {command["name"] for command in payload["commands"]} >= {"lsp", "mcp"}
    assert not (workspace / "voidcode.toml").exists()


def test_existing_revision_restores_without_live_config_and_reload_stays_strict(tmp_path: Path) -> None:
    workspace, state = _fresh_workspace(tmp_path)
    config_path = workspace / "voidcode.toml"
    config_path.write_text("schema_version = 1\n[model]\n", encoding="utf-8")
    with open_core(workspace, state_dir=state) as core:
        revision = core.revision_id
        core.create_session("restore-session")

    config_path.unlink()
    with open_core(workspace, state_dir=state) as core:
        assert core.revision_id == revision
        core.create_session("restored-live")
        assert core.config.model is None

        reloaded = core.invoke_command("restored-live", "reload", {}, expected_revision=revision)
        assert reloaded.status == "error"
        assert "configuration not found" in (reloaded.error or "")
        assert core.revision_id == revision
        assert not config_path.exists()


def test_existing_database_without_a_workspace_revision_stays_strict(tmp_path: Path) -> None:
    workspace, state = _fresh_workspace(tmp_path)
    state.mkdir(parents=True)
    with SqliteStore(state / "voidcode.db") as store:
        assert store.workspace_current(str(workspace)) is None
    with pytest.raises(FileNotFoundError, match="configuration not found"):
        open_core(workspace, state_dir=state)


def test_unknown_config_field_stays_strict(tmp_path: Path) -> None:
    workspace, state = _fresh_workspace(tmp_path)
    (workspace / "voidcode.toml").write_text("schema_version = 1\nunknown = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported field: unknown"):
        open_core(workspace, state_dir=state)
