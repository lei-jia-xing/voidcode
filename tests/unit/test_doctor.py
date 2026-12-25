"""Offline plugin checks exercise the real CLI without provisioning dependencies."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import bundled_plugin_config
from voidcode import cli
from voidcode.auth_store import auth_path
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage import DATABASE_FILENAME
from voidcode.core.storage.store import SqliteStore


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(cli, "open_core", lambda *args, **kwargs: pytest.fail("doctor opened a Core"))
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _configure(workspace: Path, **plugins: object) -> None:
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}), encoding="utf-8")


def _checks(workspace: Path, *, status: int = 0, plugins: bool = True):
    args = ("--plugins",) if plugins else ()
    code, stdout, stderr = run_cli(workspace, workspace.parent / "state", "--json", "doctor", *args)
    assert code == status, (stdout, stderr)
    return {item["name"]: item for item in json.loads(stdout)["checks"]}


def test_doctor_plugin_failures_are_actionable_and_do_not_write_state(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(workspace, browser={"enabled": True}, repo_map={"enabled": True}, forge={"config": {"backend": "cli"}})
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", None)
    default = _checks(workspace, plugins=False)
    assert "plugins" in default and not any("." in name for name in default)
    checks = _checks(workspace, status=1)
    code, text, _ = run_cli(workspace, workspace.parent / "state", "--text", "doctor", "--plugins")
    assert code == 1
    for key, remedy in (("browser.playwright", "browser extra"), ("repo_map.grammars", "syntax extra"), ("forge.gh", "Install gh")):
        check = checks[key]
        assert check["status"] == "error" and remedy in check["hint"]
        assert key in text and check["hint"] in text
    assert not auth_path().parent.exists()
    assert not (workspace.parent / "state").exists()
    assert list(workspace.iterdir()) == [workspace / "voidcode.toml"]


@pytest.mark.parametrize("backend", ["auto", "http"])
def test_doctor_skips_disabled_local_and_automatic_dependencies(workspace: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    custom = workspace / "custom"
    custom.mkdir()
    (custom / "__init__.py").write_text("raise AssertionError('do not import workspace plugins')\n")
    _configure(workspace, browser={"enabled": False}, repo_map={"path": "custom"}, forge={"config": {"backend": backend}})
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", None)
    checks = _checks(workspace)
    assert checks["plugins"]["status"] == "ok"
    assert not any("." in name for name in checks)


@pytest.mark.parametrize("cache", ["0", "browsers"])
def test_doctor_requires_the_matching_headless_shell_and_installed_grammars(workspace: Path, monkeypatch: pytest.MonkeyPatch, cache: str) -> None:
    _configure(workspace, browser={"enabled": True}, repo_map={"enabled": True}, forge={"config": {"backend": "cli"}})
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", cache)
    package = workspace / "playwright"
    driver = package / "driver" / "package"
    driver.mkdir(parents=True)
    manifest = driver / "browsers.json"
    manifest.write_text('{"browsers":[{"name":"chromium-headless-shell","revision":"1234"}]}')
    api = SimpleNamespace(__file__=str(package / "async_api" / "__init__.py"))
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(async_api=api))
    grammars: list[str] = []
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", SimpleNamespace(available_languages=lambda: grammars))
    bin_dir = workspace / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    suffix = ".exe" if os.name == "nt" else ""
    gh = bin_dir / f"gh{suffix}"
    gh.touch(mode=0o755)
    root = driver / ".local-browsers" if cache == "0" else workspace / cache
    old = root / "chromium_headless_shell-1233" / "platform"
    old.mkdir(parents=True)
    (old / f"chrome-headless-shell{suffix}").touch(mode=0o755)
    missing = _checks(workspace, status=1)
    assert missing["browser.playwright"]["status"] == missing["forge.gh"]["status"] == "ok"
    assert "1234" in missing["browser.chromium"]["summary"] and "--only-shell" in missing["browser.chromium"]["hint"]
    assert "download" in missing["repo_map.grammars"]["hint"]
    grammars.append("python")
    old.parent.rename(root / "chromium_headless_shell-1234")
    ready = _checks(workspace)
    assert ready["browser.chromium"]["status"] == ready["repo_map.grammars"]["status"] == "ok"
    assert "python" in ready["repo_map.grammars"]["summary"]
    manifest.write_text('{"browsers":[]}')
    assert _checks(workspace, status=1)["browser.chromium"]["status"] == "error"


@pytest.mark.parametrize("recorded", ["admitted", "malformed"])
def test_doctor_reads_live_wal_and_leaves_closed_state_and_credentials_untouched(workspace: Path, recorded: str) -> None:
    state = workspace.parent / "state"
    state.mkdir()
    auth = auth_path()
    auth.parent.mkdir(parents=True)
    auth.write_text('{"openai":{"type":"api_key","key":"never-print-this"}}')
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "model": {"model": "openai/gpt-4o"}, "plugins": bundled_plugin_config("providers")}),
        encoding="utf-8",
    )
    if recorded == "admitted":
        # Exercise the real config comparison, not merely a storage marker.
        # The setup can open a core; doctor itself still may not.
        with open_core(workspace, state_dir=state) as core:
            rev = core.revision_id
        settled_paths = set(state.rglob("*"))
        exit_code, active_status = 0, "ok"
    else:
        rev = None
        settled_paths = {state / DATABASE_FILENAME}
        exit_code, active_status = 1, "error"

    with SqliteStore(state / DATABASE_FILENAME) as store:
        if rev is None:
            rev = store.put_revision({})
            store.record_workspace_revision(str(workspace), rev)
        store.create_session("one", str(workspace), rev)
        assert (state / f"{DATABASE_FILENAME}-wal").stat().st_size > 0
        checks = _checks(workspace, status=exit_code)
        assert "1 session(s)" in checks["state"]["summary"]
        assert checks["active_config"]["status"] == active_status
        store.create_session("two", str(workspace), rev)
        checks = _checks(workspace, status=exit_code)
        assert "2 session(s)" in checks["state"]["summary"]
        assert checks["active_config"]["status"] == active_status

    assert set(state.rglob("*")) == settled_paths
    assert not (state / f"{DATABASE_FILENAME}-wal").exists()
    assert not (state / f"{DATABASE_FILENAME}-shm").exists()

    def inventory() -> dict[Path, tuple[int, bytes | None]]:
        # Compare exact directory inventory, mtimes and file bytes, including
        # the private snapshot in the admitted case and fake stored credential.
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for root in (state, auth.parent)
            for path in root.rglob("*")
        }

    before = inventory()
    checks = _checks(workspace, status=exit_code)
    assert "2 session(s)" in checks["state"]["summary"] and "stored credential" in checks["credentials"]["summary"]
    assert checks["active_config"]["status"] == active_status
    assert "never-print-this" not in json.dumps(checks)
    assert inventory() == before
