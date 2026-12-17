"""Consumer-visible sandbox backend tests: confinement is real, merge is transparent.

Proves on the real core stack: confined exec observes accurate effects that land in
durable fact changes with ZERO tool edits, outside-root writes never touch the host,
custom log paths refuse under confinement, and the absent section preserves today's
behavior exactly. Skips loudly when the helper or bwrap is unavailable (locals without
the toolchain), never silently.
"""

from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path

import pytest

from tests.fixtures.core_factory import register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode._cli_doctor import inspect_doctor
from voidcode.bootstrap import locate_sandbox_helper, open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.plugins import LeaseContext, LeaseIdentity
from voidcode.core.services import RuntimeServices
from voidcode.sdk.json_values import json_wire_object


def _helper_available() -> bool:
    helper = locate_sandbox_helper()
    return helper is not None and shutil.which("bwrap") is not None


needs_helper = pytest.mark.skipif(not _helper_available(), reason="sandbox helper or bwrap unavailable on this host")


def test_missing_explicit_helper_fails_only_when_sandbox_is_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOIDCODE_SANDBOX_HELPER", str(tmp_path / "missing-helper"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"

    def sandbox_check() -> dict[str, object]:
        checks = as_sequence(inspect_doctor(workspace, state)["checks"], what="doctor checks")
        by_name = [as_mapping(check, what="doctor check") for check in checks]
        return dict(next(check for check in by_name if check["name"] == "sandbox"))

    assert sandbox_check()["status"] == "ok"
    (workspace / "voidcode.toml").write_text('schema_version = 1\n[sandbox]\nmode = "read-only"\n', encoding="utf-8")
    check = sandbox_check()
    assert check["status"] == "error" and "VOIDCODE_SANDBOX_HELPER" in str(check["hint"])
    with pytest.raises(ValueError, match="VOIDCODE_SANDBOX_HELPER"):
        with open_core(workspace, state_dir=state):
            pytest.fail("Core opened without the configured sandbox helper")


def _core(tmp_path: Path, *, sandbox: dict | None, extra: dict | None = None) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    config: dict[str, object] = {"schema_version": 1}
    if sandbox is not None:
        config["sandbox"] = sandbox
    if extra:
        config.update(extra)
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    core = open_core(workspace, state_dir=state_dir)
    register_core(core)
    return core


def _services(core: Core) -> RuntimeServices:
    runtime = core.plugin_runtime
    lease = LeaseContext(
        LeaseIdentity(
            token="test",
            owner="test",
            session_id="s",
            workspace=core.workspace,
            run_id="r",
            revision_id=runtime.revision_id,
            invocation_id="i",
            readonly=False,
        )
    )
    return RuntimeServices(runtime, lease)


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


@needs_helper
def test_confined_exec_changes_land_in_facts_with_zero_tool_edits(tmp_path: Path) -> None:
    replies = [
        _turn(_call("c1", "shell_exec", command="echo one > merged.txt && echo DONE")),
        _turn(output="done"),
    ]
    server = OpenAILoopbackServer(replies)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        core = _core(
            tmp_path,
            sandbox={"mode": "workspace-write"},
            extra={
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo", "read_only": False},
                "providers": {"endpoint": {"api_key": "x", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            },
        )
        assert core.run("make the file", session_id="s1").status == "completed"
        completed = [e for e in core.store.events("s1") if e.event_type == "core.tool_completed"]
        assert len(completed) == 1
        metadata = json_wire_object(as_mapping(completed[0].payload.get("fact_metadata", {}), what="fact_metadata"))
        changes = as_sequence(metadata["changes"], what="changes")
        resource_paths = as_sequence(metadata["resource_paths"], what="resource_paths")
        assert {"old_path": None, "operation": "create", "path": str(core.workspace / "merged.txt")} in changes
        assert str(core.workspace / "merged.txt") in resource_paths
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


@needs_helper
def test_confined_shell_command_preserves_observed_changes(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox={"mode": "workspace-write"})
    core.create_session("shell")
    result = core.invoke_command("shell", "shell", {"command": "echo changed > command.txt"}, expected_revision=core.revision_id)
    assert result.status == "ok"
    assert (core.workspace / "command.txt").read_text() == "changed\n"
    completed = [e for e in core.store.events("shell") if e.event_type == "core.command_completed"]
    assert len(completed) == 1
    payload = json_wire_object(completed[0].payload)
    changes = [as_mapping(change, what="change") for change in as_sequence(payload["observed_changes"], what="observed_changes")]
    assert any(change["path"] == str(core.workspace / "command.txt") and change["operation"] == "create" for change in changes)


@needs_helper
def test_outside_root_write_never_touches_host(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox={"mode": "workspace-write"})
    services = _services(core)
    marker = tmp_path / "host-evil.txt"
    result = services.run_process(
        ["/bin/sh", "-c", f"echo evil > {marker} && echo WROTE"],
        cwd=core.workspace,
        timeout_seconds=60,
    )
    assert not marker.exists()
    assert result.effects is not None
    assert result.effects.backend == "bubblewrap"


@needs_helper
def test_custom_log_path_refused_under_confinement(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox={"mode": "workspace-write"})
    services = _services(core)
    with pytest.raises(ValueError, match="sandbox refuses custom log paths"):
        services.spawn_process(["/bin/sleep", "30"], stdout_path=tmp_path / "custom.log")
    handle = services.spawn_process(["/bin/sh", "-c", "echo hi"], process_id="spool-ok")
    assert "process-spool" in handle.stdout_path
    assert services.cancel_process("spool-ok") is True


@needs_helper
def test_danger_mode_labels_observation_best_effort(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox={"mode": "danger-full-access"})
    services = _services(core)
    result = services.run_process(["/bin/sh", "-c", "echo hi > d.txt"], cwd=core.workspace, timeout_seconds=60)
    assert result.exit_code == 0
    assert result.effects is not None
    assert result.effects.backend == "unconfined"
    assert result.effects.network is not None and result.effects.network.allowed is True
    assert "best-effort" in result.effects.network.detail


def test_absent_section_preserves_host_behavior(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox=None)
    assert core.plugin_runtime.sandbox_backend is None
    services = _services(core)
    result = services.run_process(["/bin/sh", "-c", "echo HOST"], cwd=core.workspace, timeout_seconds=30)
    assert result.exit_code == 0
    assert result.stdout.strip() == "HOST"
    assert result.effects is None
    handle = services.spawn_process(["/bin/sh", "-c", "echo hi"], stdout_path=tmp_path / "custom.log")
    assert handle.stdout_path == str(tmp_path / "custom.log")
    assert services.cancel_process(handle.process_id) is True


@needs_helper
def test_reload_uses_the_same_sandbox_policy_and_protected_paths_as_restart(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox=None)
    core.create_session("s")
    config = {"schema_version": 1, "sandbox": {"mode": "read-only"}}
    (core.workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    result = core.invoke_command("s", "reload", {}, expected_revision=core.revision_id)
    assert result.status == "ok", result.error
    backend = core.plugin_runtime.sandbox_backend
    assert backend is not None and backend.policy.mode == "read-only"
    assert str(tmp_path / "state" / ".state-lock") in backend.protected_paths
    core.close()
    with open_core(core.workspace, state_dir=tmp_path / "state") as restarted:
        restored = restarted.plugin_runtime.sandbox_backend
        assert restored is not None
        assert restored.policy == backend.policy
        assert set(restored.protected_paths) == set(backend.protected_paths)
