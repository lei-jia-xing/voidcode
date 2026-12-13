"""Tests for the optional ``ssh`` plugin (config, OpenSSH transport, ssh:// reader, ssh_exec tool)."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.fixtures.core_factory import open_core_for_test, readonly_services
from tests.fixtures.fake_services import FakeServices
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.plugins.ssh import create_plugin
from voidcode.plugins.ssh.config import parse_ssh_config
from voidcode.plugins.ssh.transport import build_ssh_argv
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceEnumRequest, ResourceReadCaller, ResourceReadRequest, ResourceSearchRequest
from voidcode.sdk.tools import ToolCall, ToolEffect, ToolFailure, ToolSuccess


@dataclass
class _StubAbortSignal:
    cancelled: bool = False
    reason: str | None = None


def _install_fake_ssh(tmp_path: Path) -> tuple[Path, Path]:
    """Create an executable fake `ssh` script backed by a real remote root directory."""
    remote_root = tmp_path / "remote_root"
    remote_root.mkdir()
    log_path = tmp_path / "ssh_argv.log"
    script_path = tmp_path / "fake_ssh.py"
    script_path.write_text(
        f"""#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path

LOG = Path({str(log_path)!r})
ROOT = Path({str(remote_root)!r})
argv = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")

if "--" not in argv:
    sys.stderr.write("missing -- separator\\n")
    sys.exit(255)
sep = argv.index("--")
_dest = argv[sep + 1]
remote_cmd = argv[sep + 2]
os.chdir(ROOT)
completed = subprocess.run(["sh", "-c", remote_cmd], capture_output=True)
sys.stdout.buffer.write(completed.stdout)
sys.stderr.buffer.write(completed.stderr)
sys.exit(completed.returncode)
""",
        encoding="utf-8",
    )
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path, remote_root


def test_ssh_config_strictness_and_injection_guards() -> None:
    cfg = parse_ssh_config(
        {
            "providers": {"openai": {"api_key": "secret"}},
            "default_timeout": 15,
            "control_persist": 30,
            "hosts": {
                "prod": {
                    "host": "10.0.0.5",
                    "user": "deploy",
                    "port": 2222,
                    "read_only": True,
                }
            },
        }
    )
    assert cfg.default_timeout == 15
    assert cfg.hosts["prod"].destination == "deploy@10.0.0.5"
    assert cfg.hosts["prod"].read_only is True

    with pytest.raises(ValueError, match="unsupported keys"):
        parse_ssh_config({"unknown_key": True})

    for bad_host in ("-oProxyCommand=id", "host with space", ""):
        with pytest.raises((ValidationError, ValueError)):
            parse_ssh_config({"hosts": {"bad": {"host": bad_host}}})

    for bad_alias in ("-prod", "../prod", "a/b"):
        with pytest.raises((ValidationError, ValueError)):
            parse_ssh_config({"hosts": {bad_alias: {"host": "10.0.0.5"}}})


def test_build_ssh_argv_enforces_batchmode_and_control_master() -> None:
    cfg = parse_ssh_config(
        {
            "ssh_binary": "ssh",
            "control_persist": 120,
            "hosts": {
                "box": {
                    "host": "example.internal",
                    "user": "ops",
                    "port": 2200,
                    "identity_file": "/keys/id_ed25519",
                    "connect_timeout": 7,
                }
            },
        }
    )
    argv = build_ssh_argv(cfg, cfg.hosts["box"], "uname -a")
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=7" in argv
    assert "ControlMaster=auto" in argv
    assert "ControlPersist=120" in argv
    assert "StrictHostKeyChecking=no" not in " ".join(argv)
    assert "-p" in argv and "2200" in argv
    assert "-i" in argv and "IdentitiesOnly=yes" in argv
    dash_idx = argv.index("--")
    assert argv[dash_idx + 1 :] == ("ops@example.internal", "uname -a")


def test_ssh_reader_reads_lists_searches_and_guards_hosts(tmp_path: Path) -> None:
    fake_ssh, remote_root = _install_fake_ssh(tmp_path)
    (remote_root / "app").mkdir()
    (remote_root / "app" / "service.log").write_text("alpha line\nbeta target\ngamma line\n", encoding="utf-8")
    (remote_root / "app" / "bin.dat").write_bytes(b"\x00\x01\x02\x03")

    plugin = create_plugin(
        {
            "ssh_binary": str(fake_ssh),
            "control_persist": 0,
            "hosts": {
                "staging": {"host": "staging.internal", "user": "ops", "default_cwd": "app"},
                "prod-ro": {"host": "prod.internal", "read_only": True},
            },
        }
    )
    assert len(plugin.resource_readers) == 1
    reader = plugin.resource_readers[0]
    ws = tmp_path / "workspace"
    ws.mkdir()
    core = open_core_for_test(tmp_path)
    caller = ResourceReadCaller(session_id="s1", workspace=ws, revision_id=core.revision_id, run_id="r1")
    ctx = ToolContext(ws, "s1", "r1", "inv1", core.revision_id, "model")
    with readonly_services(core.plugin_runtime, ctx, owner="ssh") as (_lease, services):
        # 1. Root inventory lists configured aliases only
        inv = reader.handler(ResourceReadRequest("ssh://"), caller, services)
        assert inv is not None
        assert "ssh://staging/" in inv.output.text
        assert "ssh://prod-ro/" in inv.output.text

        enum_root = reader.enumerate(ResourceEnumRequest("ssh://"), caller, services)
        assert enum_root is not None
        assert [e.uri for e in enum_root.entries] == ["ssh://prod-ro/", "ssh://staging/"]

        # 2. Read line-paged remote UTF-8 file relative to default_cwd
        file_page = reader.handler(ResourceReadRequest("ssh://staging/service.log", offset=2, limit=1), caller, services)
        assert file_page is not None
        assert file_page.body["raw_content"] == "beta target\n"
        assert "Next offset: 3" in file_page.output.text
        assert file_page.body.get("truncated") is True

        # 3. Absent path returns None
        assert reader.handler(ResourceReadRequest("ssh://staging/missing.txt"), caller, services) is None

        # 4. Binary file fails cleanly
        with pytest.raises(ValueError, match="binary"):
            reader.handler(ResourceReadRequest("ssh://staging/bin.dat"), caller, services)

        # 5. Unconfigured host is refused
        with pytest.raises(PermissionError, match="not configured"):
            reader.handler(ResourceReadRequest("ssh://unlisted/etc/passwd"), caller, services)

        # 6. Directory read returns listing
        dir_page = reader.handler(ResourceReadRequest("ssh://staging/"), caller, services)
        assert dir_page is not None
        assert "service.log" in dir_page.output.text

        # 7. Enumerate & Search on remote directory
        found_files = reader.enumerate(ResourceEnumRequest("ssh://staging/*.log"), caller, services)
        assert found_files is not None
        assert [e.uri for e in found_files.entries] == ["ssh://staging/app/service.log"]

        matches = reader.search(ResourceSearchRequest("ssh://staging/service.log", pattern="TARGET", ignore_case=True), caller, services)
        assert matches is not None
        assert len(matches.matches) == 1
        assert matches.matches[0].line == 2
        assert "beta target" in matches.matches[0].text


def test_ssh_exec_tool_execution_read_only_and_cancel(tmp_path: Path) -> None:
    fake_ssh, remote_root = _install_fake_ssh(tmp_path)
    plugin = create_plugin(
        {
            "ssh_binary": str(fake_ssh),
            "control_persist": 0,
            "hosts": {
                "dev": {"host": "dev.internal", "default_cwd": "sub"},
                "prod-ro": {"host": "prod.internal", "read_only": True},
            },
        }
    )
    (remote_root / "sub").mkdir()
    tool = plugin.tools[0]
    ctx = ToolContext(tmp_path, "s1", "r1", "inv1", "rev1", "model")
    services = FakeServices()

    # Unknown host refused
    unknown = tool.invoke(ToolCall("ssh_exec", {"alias": "unknown", "command": "pwd"}), context=ctx, services=services)
    assert isinstance(unknown, ToolFailure)
    assert "not configured" in unknown.error

    # Read-only host refused
    ro = tool.invoke(ToolCall("ssh_exec", {"alias": "prod-ro", "command": "rm -rf /"}), context=ctx, services=services)
    assert isinstance(ro, ToolFailure)
    assert "read_only" in ro.error

    # Successful execution inside default_cwd
    ok = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "pwd && echo hello"}), context=ctx, services=services)
    assert isinstance(ok, ToolSuccess)
    assert "hello" in ok.output.text
    assert ok.body is not None and ok.body.as_payload()["exit_code"] == 0

    # Non-zero exit mapped to ToolFailure
    failed = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "echo oops >&2; exit 7"}), context=ctx, services=services)
    assert isinstance(failed, ToolFailure)
    assert "exit" in failed.error.lower() and "7" in failed.error

    # Pre-cancelled abort signal fails immediately
    abort = _StubAbortSignal(cancelled=True, reason="user_stop")
    cancel_ctx = ToolContext(tmp_path, "s1", "r1", "inv2", "rev1", "model", abort_signal=abort)
    cancelled = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "sleep 5"}), context=cancel_ctx, services=services)
    assert isinstance(cancelled, ToolFailure)
    assert "cancel" in cancelled.error.lower()


def test_ssh_plugin_opt_in_and_global_read_only_governance(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX fake ssh script")
    fake_ssh, remote_root = _install_fake_ssh(tmp_path)
    (remote_root / "note.txt").write_text("remote hello\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "policy": {"read_only": True, "approval_mode": "yolo"},
                "plugins": {
                    "ssh": {
                        "enabled": True,
                        "config": {
                            "ssh_binary": str(fake_ssh),
                            "control_persist": 0,
                            "hosts": {"dev": {"host": "127.0.0.1"}},
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with open_core(ws, state_dir=tmp_path / "state") as core:
        assert "ssh" in {cap.scheme for cap in core.plugin_runtime.resource_capabilities()}
        assert "ssh_exec" in core.plugin_runtime.tool_bindings
        ssh_def = core.plugin_runtime.tool_bindings["ssh_exec"].tool.definition
        assert ToolEffect.EXECUTE in ssh_def.effects

        sess = core.create_session("ro-ssh")
        ctx = ToolContext(ws, sess.session_id, "r", "inv", core.revision_id, "model")
        with readonly_services(core.plugin_runtime, ctx, owner="files") as (_lease, services):
            assert services.session_read_only() is True
            result = core.plugin_runtime.tool_bindings["read"].tool.invoke(
                ToolCall("read", {"path": "ssh://dev/note.txt"}),
                context=ctx,
                services=services,
            )
            assert isinstance(result, ToolSuccess)
            assert "remote hello" in result.output.text
