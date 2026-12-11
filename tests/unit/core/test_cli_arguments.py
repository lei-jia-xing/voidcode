"""CLI boundaries: root values are never commands, client-only flags stay bare.

The read-only `show` and `sessions` surfaces exercise the real `main` argv path against an owned
SQLite fixture: no core, no config, no runtime, no provider.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode._cli_commands import _resolve_command_name
from voidcode.bootstrap import state_directory
from voidcode.cli import main
from voidcode.core.engine import Core
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore
from voidcode.sdk._client_run_models import ResumeRequest
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, SlashEntry


def _show_fixture(workspace: Path, state_dir: Path, session_id: str) -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    with SqliteStore(state_dir / "voidcode.db") as store:
        revision_id = store.put_revision({"marker": "cli-boundary"})
        store.record_workspace_revision(str(workspace.resolve()), revision_id)
        store.create_session(session_id, str(workspace.resolve()), revision_id)
    return revision_id


@pytest.mark.parametrize("command", [("--help",), ("show", "boundary-session", "--events"), ("sessions",), ("state-usage",)])
def test_light_cli_commands_skip_runtime_imports(tmp_path: Path, command: tuple[str, ...]) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    revision_id = _show_fixture(workspace, state, "boundary-session")
    source = Path(__file__).resolve().parents[3] / "src"
    script = """\
import runpy
import sys

sys.argv = ["voidcode", *sys.argv[1:]]
try:
    runpy.run_module("voidcode", run_name="__main__")
except SystemExit as exit:
    assert exit.code == 0, exit.code
modules = ["voidcode.bootstrap", "voidcode.core.engine", "voidcode.sdk._client_protocol", "voidcode.sdk.ui"]
if sys.argv[-1] != "sessions":
    modules.extend(("pydantic", "jsonschema"))
for module in modules:
    assert module not in sys.modules, module
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "--workspace", str(workspace), "--state-dir", str(state), *command],
        cwd=source,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if command == ("--help",):
        assert "usage: voidcode" in result.stdout
    elif command == ("sessions",):
        (session,) = json.loads(result.stdout)["sessions"]
        assert session["active_revision_id"] == revision_id
        assert session["session_id"] == "boundary-session"
    elif command == ("state-usage",):
        assert json.loads(result.stdout)["database"]["bytes"] > 0
    else:
        payload = json.loads(result.stdout)
        assert payload["revision_id"] == revision_id
        assert payload["events"] == []


def test_sessions_reads_committed_metadata_with_an_open_writer(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    revision_id = _show_fixture(workspace, state, "original")
    (workspace / "voidcode.toml").write_text("invalid [ config", encoding="utf-8")
    args = ["--workspace", str(workspace), "--state-dir", str(state), "sessions"]
    with SqliteStore(state / "voidcode.db") as store:
        other = str(tmp_path / "other")
        store.record_workspace_revision(other, revision_id)
        store.create_session("other", other, revision_id)
        store.create_session("fork", str(workspace), revision_id)
        store.commit_staged(
            "fork",
            run_id="run",
            revision_id=revision_id,
            events=(
                EventDraft(EventType.SESSION_REWOUND, "core", "core", {"source_session_id": "original", "through_sequence": 0}),
                EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "First line\nSecond line"}),
            ),
            status=SessionStatus.RUNNING,
        )
        before = store.session("fork")
        assert main([*args, "--limit", "1"]) == 0
        assert len(json.loads(capsys.readouterr().out)["sessions"]) == 1
        assert main(args) == 0
        sessions = {session["session_id"]: session for session in json.loads(capsys.readouterr().out)["sessions"]}
        assert sessions.keys() == {"original", "fork"}
        fork = sessions["fork"]
        assert fork["status"] == "running" and fork["last_event_sequence"] == 2
        assert (fork["summary"], fork["forked_from_session_id"], fork["forked_through_sequence"]) == ("First line", "original", 0)
        assert 0 < fork["created_at"] <= fork["updated_at"]
        assert store.session("fork") == before


def test_sessions_without_database_leaves_state_absent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert main(["--workspace", str(workspace), "--state-dir", str(state), "sessions"]) == 0
    assert json.loads(capsys.readouterr().out) == {"sessions": []}
    assert not state.exists()


def test_show_accepts_root_options_after_the_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    revision_id = _show_fixture(workspace, state, "boundary-session")
    assert main(["show", "boundary-session", "--workspace", str(workspace.resolve()), "--state-dir", str(state)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "boundary-session" and payload["revision_id"] == revision_id


def test_root_value_named_like_a_command_is_never_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    revision_id = _show_fixture(tmp_path / "run", tmp_path / "state", "boundary-session")
    assert main(["--workspace", "run", "show", "boundary-session", "--state-dir", str(tmp_path / "state")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "boundary-session" and payload["revision_id"] == revision_id


def test_bare_client_flag_before_a_command_is_rejected(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    _show_fixture(workspace, state, "other")
    with pytest.raises(SystemExit) as refused:
        main(["--session-id", "bare-client-session", "show", "other", "--workspace", str(workspace.resolve()), "--state-dir", str(state)])
    assert refused.value.code == 2


def test_show_accepts_inline_root_options(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    revision_id = _show_fixture(workspace, state, "boundary-session")
    assert main(["show", "boundary-session", f"--workspace={workspace.resolve()}", f"--state-dir={state}"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "boundary-session" and payload["revision_id"] == revision_id


def test_root_value_after_the_command_named_like_a_command_is_never_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    revision_id = _show_fixture(tmp_path / "serve", tmp_path / "state", "boundary-session")
    assert main(["show", "boundary-session", "--state-dir", str(tmp_path / "state"), "--workspace", "serve"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "boundary-session" and payload["revision_id"] == revision_id


def test_double_dash_prompt_is_not_read_as_a_root_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode import cli

    seen: dict[str, object] = {}

    class _FakeCore:
        def __enter__(self) -> _FakeCore:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    def fake_open_core(workspace: Path, *, state_dir: Path | None = None) -> _FakeCore:
        seen["workspace"] = workspace
        seen["state_dir"] = state_dir
        return _FakeCore()

    def fake_dispatch(core: object, args: argparse.Namespace) -> int:
        seen["prompt"] = args.prompt
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_core", fake_open_core)
    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)
    assert main(["run", "--", "--workspace"]) == 0
    assert seen["prompt"] == "--workspace"
    assert seen["workspace"] == tmp_path.resolve()
    assert seen["state_dir"] == state_directory(tmp_path.resolve())


def test_removed_tui_command_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(SystemExit) as refused:
        main(["tui", "--workspace", str(workspace.resolve())])
    assert refused.value.code == 2


def test_state_directory_structure(tmp_path: Path) -> None:
    from voidcode.bootstrap import state_directory

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = state_directory(workspace)
    assert state_dir.parent.name == "voidcode"


@pytest.mark.parametrize("raw", ["-1", "nan", "inf"])
def test_bad_wait_timeout_rejected_before_any_state_exists(tmp_path: Path, raw: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    assert (
        main(
            [
                "invoke",
                "s1",
                "workflow.run",
                "--arguments",
                '{"workflow": "x"}',
                "--expected-revision",
                "rev",
                "--wait-background",
                "--wait-timeout",
                raw,
                "--workspace",
                str(workspace.resolve()),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 1
    )
    assert not state_dir.exists(), "a rejected timeout must not create state or run anything"


def test_tui_style_choices_match_config_literal() -> None:
    from typing import get_args

    from voidcode._cli_parser import _TUI_STYLE_CHOICES
    from voidcode.config import TuiStyleName

    assert _TUI_STYLE_CHOICES == get_args(TuiStyleName)


def test_tui_prefs_read_the_workspace_file(tmp_path: Path) -> None:
    from argparse import Namespace

    from voidcode.cli import _tui_prefs

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        'schema_version = 1\n\n[tui]\nborder = "box"\nfooter = "compact"\nshow_session = true\n',
        encoding="utf-8",
    )
    prefs = _tui_prefs(Namespace(server=None, no_border=False, footer=None, show_session=False), workspace=workspace)
    assert (prefs.border, prefs.footer, prefs.show_session) == ("box", "compact", True)


def test_tui_prefs_fail_visibly_on_a_malformed_file(tmp_path: Path) -> None:
    from argparse import Namespace

    from voidcode.cli import _tui_prefs

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text("[not toml", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot read TUI preferences"):
        _tui_prefs(Namespace(server=None, no_border=False, footer=None, show_session=False), workspace=workspace)


class _CatalogCore(Core):
    """Minimal typed Core double: `_resolve_command_name` only reads `command_catalog()`."""

    def __init__(self, catalog: CommandCatalog) -> None:
        self._catalog = catalog

    def command_catalog(self) -> CommandCatalog:
        return self._catalog


def _catalog(*names: str) -> _CatalogCore:
    commands = tuple(CommandDescriptor(name=name, owner="p", description=name) for name in names)
    catalog = CommandCatalog(revision_id="rev-1", commands=commands)
    return _CatalogCore(catalog)


def test_invoke_resolves_public_path_to_the_canonical_id() -> None:
    core = _catalog("goal", "goal.set", "reload", "sub.cmd")
    assert _resolve_command_name(core, "goal.set") == "goal.set"
    assert _resolve_command_name(core, "goal  set") == "goal.set"
    assert _resolve_command_name(core, "sub cmd") == "sub.cmd"
    assert _resolve_command_name(core, "reload") == "reload"
    assert _resolve_command_name(core, "missing command") == "missing command"


def test_invoke_refuses_an_ambiguous_declared_public_path() -> None:
    commands = tuple(
        CommandDescriptor(name=name, owner="plugin", description=name, entry=SlashEntry(path=("goal", "set"))) for name in ("goal.set", "goal_set")
    )
    catalog = CommandCatalog(revision_id="rev-1", commands=commands)
    core = _CatalogCore(catalog)
    with pytest.raises(ValueError, match="Ambiguous command path: goal set"):
        _resolve_command_name(core, "goal set")


def test_exact_command_id_wins_over_a_public_alias() -> None:
    commands = (
        CommandDescriptor(name="help", owner="core", description="Help", entry=None),
        CommandDescriptor(name="help_alias", owner="plugin", description="Alias", entry=SlashEntry(path=("help",))),
    )
    catalog = CommandCatalog(revision_id="rev-1", commands=commands)
    core = _CatalogCore(catalog)
    assert _resolve_command_name(core, "help") == "help"


def test_bare_client_startup_error_writes_stderr_without_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "does-not-exist"
    state = tmp_path / "state"
    assert main(["--workspace", str(missing), "--state-dir", str(state)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error:")


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--decision", "allow"], "approval_request_id and decision"),
        (["--approval-request-id", "request", "--decision", "deny", "--reason", "   "], "reason must be a non-empty string"),
        (["--extend-root-actions", "0"], "extend_root_actions must be a positive integer"),
    ],
)
def test_resume_semantic_validation_precedes_core_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    from voidcode import cli

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"

    def unexpected_open(*args: object, **kwargs: object) -> object:
        raise AssertionError("invalid resume must not open a core")

    monkeypatch.setattr(cli, "open_core", unexpected_open)
    assert main(["resume", "session", *arguments, "--workspace", str(workspace), "--state-dir", str(state)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert message in payload["error"]
    assert not state.exists()


def test_cli_resume_builds_one_shared_request_before_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode import cli

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seen: dict[str, object] = {}

    class FakeCore:
        def __enter__(self) -> FakeCore:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    def fake_dispatch(core: object, args: argparse.Namespace) -> int:
        seen["request"] = args.resume_request
        return 0

    monkeypatch.setattr(cli, "open_core", lambda workspace, *, state_dir: FakeCore())
    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)
    assert main(["resume", "session", "--extend-root-actions", "1", "--workspace", str(workspace), "--state-dir", str(tmp_path / "state")]) == 0
    request = seen["request"]
    assert isinstance(request, ResumeRequest)
    assert request.session_id == "session"
    assert request.spec.root_action_extension is not None
    assert request.spec.root_action_extension.actions == 1
    assert len(request.spec.root_action_extension.grant_id) == 32
