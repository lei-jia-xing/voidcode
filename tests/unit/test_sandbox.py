"""The optional extension owns the native protocol and launch environment."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode.config import SandboxConfig
from voidcode.extensions.sandbox import NativeSandbox, probe_helper
from voidcode.sdk.services import ProcessFailure


def _sandbox(root: Path) -> NativeSandbox:
    return NativeSandbox(
        policy=SandboxConfig(writable_roots=(str(root),)),
        helper=root / "helper",
        protected_paths=(root / "private",),
        baseline=(("PATH", "/usr/bin"),),
    )


@pytest.mark.parametrize("read_only", [False, True])
def test_frame_is_scoped_to_lease_workspace_and_keeps_environment_out_of_json(tmp_path: Path, read_only: bool) -> None:
    workspace = tmp_path / "worktree"
    cwd = workspace / "pkg"
    launch = _sandbox(tmp_path).prepare(
        ("echo", "a b"), workspace=workspace, cwd=cwd, env={"EXPLICIT": "value", "PYTHONPATH": "bad", "LD_PRELOAD": "bad"}, read_only=read_only
    )
    assert launch.argv == (str(tmp_path / "helper"), "exec")
    assert launch.cwd == workspace
    assert launch.env is not None and launch.env["EXPLICIT"] == "value" and launch.env["HOME"] == str(cwd)
    assert "PYTHONPATH" not in launch.env and "LD_PRELOAD" not in launch.env
    frame = launch.stdin_prefix
    assert int.from_bytes(frame[:8], "big") == len(frame[8:])
    assert json.loads(frame[8:]) == {
        "argv": ["echo", "a b"],
        "cwd": str(cwd),
        "policy": {
            "mode": "read-only" if read_only else "workspace-write",
            "network": False,
            "workspace": str(workspace),
            "scratch": launch.env["TMPDIR"],
            "writable_roots": [] if read_only else [str(tmp_path)],
            "protected_paths": [str(tmp_path / "private")],
        },
    }


@pytest.mark.parametrize(
    "data",
    [
        b"bad json",
        b'{"backend":"bubblewrap"}',
        b'{"changes":[false],"denials":[],"network":null,"helper":"fixture","backend":"test"}',
        b'{"changes":[],"denials":[],"network":null,"helper":"fixture","backend":"test","unexpected":1}',
    ],
)
def test_missing_and_malformed_reports_are_distinct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    sandbox = _sandbox(tmp_path)
    first, second = [sandbox.prepare(("echo",), workspace=tmp_path, cwd=tmp_path, env={}, read_only=False) for _ in range(2)]
    assert first.env is not None and second.env is not None
    assert first.env["TMPDIR"] != second.env["TMPDIR"]
    assert first.collect is not None and second.collect is not None
    scratch = Path(second.env["TMPDIR"])
    scratch.mkdir()
    (scratch / "effects.json").write_bytes(data)
    assert first.collect() is None
    with pytest.raises(ProcessFailure) as failure:
        second.collect()
    assert failure.value.kind == "sandbox_failed"
    assert not scratch.exists()


@pytest.mark.parametrize(
    ("status", "report"),
    [
        (0, {"usable": True}),
        (0, {"protocol": 1, "usable": True, "native_backend": "test"}),
        (0, {"protocol": 2.0, "usable": True, "native_backend": "test"}),
        (0, {"protocol": 2, "usable": "false", "native_backend": "test"}),
        (1, {"protocol": 2, "usable": True, "native_backend": "test"}),
    ],
)
def test_invalid_or_failed_probe_cannot_enable_sandbox(monkeypatch: pytest.MonkeyPatch, status: int, report: dict[str, object]) -> None:
    monkeypatch.setenv("VOIDCODE_SANDBOX_HELPER", sys.executable)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], status, json.dumps(report).encode()))
    with pytest.raises(ValueError, match="sandbox"):
        probe_helper()


def test_protocol_mismatch_error_names_helper_versions_and_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOIDCODE_SANDBOX_HELPER", sys.executable)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps({"protocol": 1, "usable": True, "native_backend": "test"}).encode()),
    )
    with pytest.raises(ValueError) as exc:
        probe_helper()
    message = str(exc.value)
    assert sys.executable in message
    assert "expected protocol 2, got 1" in message
    assert "mise run build:sandbox" in message
    assert "VOIDCODE_SANDBOX_HELPER" in message


def test_collect_normalizes_workspace_change_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    sandbox = _sandbox(tmp_path)
    launch = sandbox.prepare(("echo",), workspace=workspace, cwd=workspace, env={}, read_only=False)
    assert launch.env is not None and launch.collect is not None
    scratch = Path(launch.env["TMPDIR"])
    scratch.mkdir()
    (scratch / "effects.json").write_text(
        json.dumps(
            {
                "changes": [
                    {"path": str(workspace / "src" / "new.py"), "operation": "move", "old_path": str(workspace / "src" / "old.py")},
                    {"path": str(outside), "operation": "update"},
                    {"path": str(workspace / "tmp.txt"), "operation": "create", "scratch": True},
                ],
                "denials": [],
                "network": None,
                "backend": "test",
                "helper": "fixture",
            }
        ),
        encoding="utf-8",
    )
    effects = launch.collect()
    assert effects is not None
    assert effects.changes[0].path == "src/new.py"
    assert effects.changes[0].old_path == "src/old.py"
    assert effects.changes[1].path == str(outside)
    assert effects.changes[2].path == str(workspace / "tmp.txt")


def test_bootstrap_fixes_readonly_sandbox_missing_plugin_credentials_and_empty_adopt(tmp_path: Path) -> None:
    from voidcode.bootstrap import _execution_config, _plugin_root, adopt_generation, open_core, validate_providers
    from voidcode.config import PluginEntry, parse_config

    cfg = parse_config({"schema_version": 1, "sandbox": {"mode": "read-only"}, "policy": {"read_only": False}})
    assert _execution_config(cfg).policy.read_only is True

    with pytest.raises(ValueError, match="missing_plugin"):
        _plugin_root(tmp_path, {}, "missing_plugin", PluginEntry(enabled=True, path="does/not/exist"))

    openai_cfg = parse_config({"schema_version": 1, "model": {"model": "openai/gpt-6-luna"}})
    with pytest.raises(ValueError) as cred_err:
        validate_providers(openai_cfg, {"openai": "workspace"}, providers={})
    assert "OPENAI_API_KEY" in str(cred_err.value)
    assert "voidcode auth login openai" in str(cred_err.value)

    from voidcode.core.storage.store import ForeignDatabaseError

    empty_state = tmp_path / "empty-state"
    empty_state.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(ForeignDatabaseError):
        adopt_generation(workspace=ws, state_dir=empty_state, session_id=None)
    assert not (empty_state / "voidcode.db").exists()

    fresh_state = tmp_path / "fresh-state"
    (ws / "voidcode.toml").write_text('schema_version = 1\n[model]\nmodel = "openai/gpt-6-luna"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        open_core(ws, state_dir=fresh_state)
    assert not (fresh_state / "voidcode.db").exists()
    assert not list((fresh_state / "private").glob("*.json")) if (fresh_state / "private").exists() else True
