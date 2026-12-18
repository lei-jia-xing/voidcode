"""Real process lifecycles with and without the optional native helper."""

from __future__ import annotations

import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

import psutil
import pytest

from tests.fixtures.core_factory import register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.polling import wait_for
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode._cli_doctor import inspect_doctor
from voidcode.bootstrap import open_core
from voidcode.config import SandboxConfig, dumps_toml
from voidcode.core.engine import Core
from voidcode.core.plugins import LeaseContext, LeaseIdentity
from voidcode.core.processes import ProcessRegistry
from voidcode.core.services import RuntimeServices
from voidcode.extensions.sandbox import NativeSandbox
from voidcode.sdk.hooks import InvocationFinishedFact
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.tools import ToolEffect


def _helper_available() -> bool:
    return bool(os.environ.get("VOIDCODE_SANDBOX_HELPER")) and shutil.which("bwrap") is not None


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


@pytest.mark.parametrize("isolated", [False, pytest.param(True, marks=needs_helper)])
def test_exec_observations_distinguish_unknown_from_no_changes(tmp_path: Path, isolated: bool) -> None:
    replies = [
        _turn(_call("c1", "shell_exec", command="echo one > merged.txt && echo DONE")),
        _turn(_call("c2", "shell_exec", command="echo NO_CHANGES")),
        _turn(output="done"),
    ]
    server = OpenAILoopbackServer(replies)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        core = _core(
            tmp_path,
            sandbox={"mode": "workspace-write"} if isolated else None,
            extra={
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo", "read_only": False},
                "providers": {"endpoint": {"api_key": "x", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            },
        )
        assert core.run("make the file", session_id="s1").status == "completed"
        path = core.workspace / "merged.txt"
        assert path.read_text() == "one\n"
        page = core.plugin_runtime.fact_page("s1", 0, 100)
        write, noop = (fact for fact in page.facts if isinstance(fact, InvocationFinishedFact))
        assert write.effects == noop.effects == (ToolEffect.EXECUTE,)
        if isolated:
            assert write.changes is not None
            assert [(item.path, item.operation) for item in write.changes] == [(str(path), "create")]
            assert str(path) in write.resource_paths
            assert noop.changes == ()
        else:
            assert write.changes is None and noop.changes is None
            assert write.resource_paths == ()
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("isolated", [False, pytest.param(True, marks=needs_helper)])
def test_shell_command_preserves_observed_changes(tmp_path: Path, isolated: bool) -> None:
    core = _core(tmp_path, sandbox={"mode": "workspace-write"} if isolated else None)
    core.create_session("shell")
    result = core.invoke_command("shell", "shell", {"command": "echo changed > command.txt"}, expected_revision=core.revision_id)
    assert result.status == "ok"
    assert (core.workspace / "command.txt").read_text() == "changed\n"
    completed = [e for e in core.store.events("shell") if e.event_type == "core.command_completed"]
    assert len(completed) == 1
    payload = json_wire_object(completed[0].payload)
    if not isolated:
        assert payload["observed_changes"] is None
        return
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
    assert core.plugin_runtime.processes.sandbox is None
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
    backend = core.plugin_runtime.processes.sandbox
    assert isinstance(backend, NativeSandbox) and backend.policy.mode == "read-only"
    assert tmp_path / "state" / ".state-lock" in backend.protected_paths
    core.close()
    with open_core(core.workspace, state_dir=tmp_path / "state") as restarted:
        restored = restarted.plugin_runtime.processes.sandbox
        assert isinstance(restored, NativeSandbox)
        assert restored.policy.mode == backend.policy.mode
        assert restored.policy.effective_network == backend.policy.effective_network
        assert set(restored.protected_paths) == set(backend.protected_paths)


@pytest.fixture(params=[pytest.param(False, id="host"), pytest.param(True, marks=needs_helper, id="isolated")])
def registry(request: pytest.FixtureRequest) -> ProcessRegistry:
    sandbox = NativeSandbox.configure(SandboxConfig(), ()) if request.param else None
    return ProcessRegistry(sandbox=sandbox)


def test_oneshot_keeps_child_status_streams_and_limits(registry: ProcessRegistry, tmp_path: Path) -> None:
    result = registry.run(
        ["/bin/sh", "-c", 'read -r line; printf "%s" "$line"; printf error >&2; exit 23'],
        cwd=tmp_path,
        env=None,
        stdin=b"input-data\n",
        timeout_seconds=20,
        max_output_bytes=4,
    )
    assert (result.exit_code, result.stdout, result.stderr) == (23, "inpu", "erro")
    assert result.truncated and not result.timed_out and not result.cancelled
    assert (result.effects is not None) == (registry.sandbox is not None)
    assert registry.live_group_count() == 0


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_oneshot_stop_keeps_prefix_and_reaps_descendants(registry: ProcessRegistry, tmp_path: Path, stop: str) -> None:
    cancelled = threading.Event()
    children: list[psutil.Process] = []

    def observe(stream: str, data: bytes) -> None:
        if stream == "stdout" and b"ready" in data:
            for child in psutil.Process().children():
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    if child.cwd() == str(tmp_path):
                        children.extend([child, *child.children(recursive=True)])
            if stop == "cancel":
                cancelled.set()

    result = registry.run(
        ["/bin/sh", "-c", """trap '' TERM; sleep 30 & printf 'ready'; wait"""],
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_seconds=2 if stop == "timeout" else 15,
        max_output_bytes=1024,
        cancel_event=cancelled,
        on_output=observe,
    )
    assert result.cancelled is (stop == "cancel")
    assert result.timed_out is (stop == "timeout")
    assert result.exit_code is None and result.stdout == "ready"
    assert result.capture_issue is None
    assert registry.live_group_count() == 0
    assert len(children) >= 2
    wait_for(
        lambda: all(not child.is_running() or child.status() == psutil.STATUS_ZOMBIE for child in children),
        what="stopped process tree",
        timeout=5,
    )


@needs_helper
def test_process_stdin_is_independent_of_launch_frame(tmp_path: Path) -> None:
    services = _services(_core(tmp_path, sandbox={"mode": "workspace-write"}))
    payload = b"\0\xff\n" * (2 * 1024 * 1024)
    result = services.run_process(["/usr/bin/wc", "-c"], stdin=payload, timeout_seconds=20)
    assert result.exit_code == 0 and int(result.stdout) == len(payload)


@needs_helper
def test_query_and_live_service_cannot_write_to_workspace_or_extra_root(tmp_path: Path) -> None:
    extra = tmp_path / "extra"
    extra.mkdir()
    core = _core(tmp_path, sandbox={"mode": "workspace-write", "writable_roots": [str(extra)]})
    services = _services(core)
    query = services.run_query_process(["/bin/sh", "-c", "echo query > query.txt"], timeout_seconds=20)
    assert query.exit_code != 0 and not (core.workspace / "query.txt").exists()
    handle = services.spawn_query_service_process(
        [
            "/bin/sh",
            "-c",
            'while read -r line; do if echo "$line" > "$1"; then printf wrote; else printf blocked; fi; done',
            "sh",
            str(extra / "log"),
        ],
        live_stdio=True,
    )
    transport = services.open_service_process_transport(handle.process_id)
    try:
        for i in (1, 2):
            assert transport.write(b"hello\n") == 6
            wait_for(
                lambda size=7 * i: Path(handle.stdout_path).stat().st_size >= size or not services.list_processes()[0].running, what="live response"
            )
            assert transport.read(7) == b"blocked", Path(handle.stderr_path).read_text()
        transport.close_input()
        wait_for(lambda: not services.list_processes()[0].running, what="service EOF")
        assert services.list_processes()[0].exit_code == 0
        assert not (extra / "log").exists()
    finally:
        transport.close()
        services.cancel_process(handle.process_id)


@needs_helper
def test_job_retains_launch_policy_and_report_across_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    core = _core(tmp_path, sandbox={"mode": "workspace-write"})
    core.create_session("s")
    old = _services(core)
    job = old.spawn_process(["/bin/sh", "-c", 'printf ready; read -r line; echo "$line" > original; exit 17'], stdin=True)
    service = old.spawn_service_process(["/bin/cat"], live_stdio=True)
    wait_for(lambda: Path(job.stdout_path).read_bytes() == b"ready", what="running writer")
    (core.workspace / "voidcode.toml").write_text('schema_version = 1\n[sandbox]\nmode = "read-only"\n')
    result = core.invoke_command("s", "reload", {}, expected_revision=core.revision_id)
    assert result.status == "ok", result.error
    current = _services(core)
    assert [p.process_id for p in current.list_processes()] == [job.process_id]
    assert not psutil.pid_exists(service.pid)
    assert current.write_process(job.process_id, b"retained\n") == 9
    wait_for(lambda: not current.list_processes()[0].running, what="original background job")
    assert current.list_processes()[0].exit_code == 17
    assert (core.workspace / "original").read_text() == "retained\n"
    effects = core.plugin_runtime.processes.process_effects(job.process_id, owner="test", session_id="s")
    assert effects is not None and [c.path for c in effects.changes] == [str(core.workspace / "original")]
    refused = current.run_process(["/bin/sh", "-c", "echo blocked > later"], timeout_seconds=20)
    assert refused.exit_code != 0 and not (core.workspace / "later").exists()
    assert not list(runtime_dir.iterdir())


@needs_helper
def test_concurrent_commands_have_independent_reports_and_tmp_dirs(tmp_path: Path) -> None:
    core = _core(tmp_path, sandbox={"mode": "danger-full-access"})

    def execute(i: int) -> str:
        result = _services(core).run_process(["/bin/sh", "-c", 'printf "%s" "$TMPDIR"; exit "$1"', "sh", str(i)], timeout_seconds=20)
        assert result.exit_code == i
        assert result.effects is not None and result.effects.backend == "unconfined"
        assert result.stdout and not Path(result.stdout).exists()
        return result.stdout

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert len(set(pool.map(execute, (1, 2, 3)))) == 3
