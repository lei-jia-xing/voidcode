"""Tests for the optional ``ssh`` plugin (config, OpenSSH transport, ssh:// reader, ssh_exec tool)."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.fixtures.core_factory import readonly_services
from tests.fixtures.fake_services import FakeServices
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.plugins.ssh import create_plugin
from voidcode.plugins.ssh.config import parse_ssh_config
from voidcode.plugins.ssh.transport import build_ssh_argv
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import AbortSignal
from voidcode.sdk.resources import ResourceEnumRequest, ResourceReadRequest, ResourceSearchRequest
from voidcode.sdk.testing import MemoryResourceReaderServices, make_resource_caller, make_tool_context
from voidcode.sdk.tools import CONFIRMED_CANCELLED_STOP, TOOL_OUTPUT_BYTES, ToolCall, ToolEffect, ToolFailure, ToolSuccess


def _install_fake_ssh(tmp_path: Path) -> tuple[Path, Path, Path]:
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

if "-O" in argv and "exit" in argv:
    sys.exit(0)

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
    return script_path, remote_root, log_path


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

    with pytest.raises((ValidationError, ValueError)):
        parse_ssh_config({"ssh_binary": "-oProxyCommand=id"})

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


def test_ssh_reader_roundtrips_uris_pages_large_files_and_guards_hosts(tmp_path: Path) -> None:
    fake_ssh, remote_root, log_path = _install_fake_ssh(tmp_path)
    (remote_root / "app").mkdir()
    (remote_root / "app" / "service.log").write_text("alpha line\nbeta target\ngamma line\n", encoding="utf-8")
    (remote_root / "app" / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
    # > 1.5 MiB remote log file to prove remote line slicing never hits a whole-file cap.
    (remote_root / "app" / "huge.log").write_text("".join(f"line-{idx:05d} " + ("x" * 60) + "\n" for idx in range(1, 25001)), encoding="utf-8")

    plugin = create_plugin(
        {
            "ssh_binary": str(fake_ssh),
            "control_persist": 30,
            "hosts": {
                "staging": {"host": "staging.internal", "user": "ops", "default_cwd": "app"},
                "prod-ro": {"host": "prod.internal", "read_only": True},
            },
        }
    )
    assert len(plugin.resource_readers) == 1
    reader = plugin.resource_readers[0]
    assert reader.capabilities.pattern_filter is True
    ws = tmp_path / "workspace"
    ws.mkdir()
    caller = make_resource_caller(workspace=ws)
    services = MemoryResourceReaderServices(owner="ssh")

    # 1. Root inventory lists configured aliases only
    inv = reader.handler(ResourceReadRequest("ssh://"), caller, services)
    assert inv is not None
    assert "ssh://staging/" in inv.output.text
    assert "ssh://prod-ro/" in inv.output.text

    enum_root = reader.enumerate(ResourceEnumRequest("ssh://"), caller, services)
    assert enum_root is not None
    assert [e.uri for e in enum_root.entries] == ["ssh://prod-ro/", "ssh://staging/"]

    # 2. Read line-paged remote UTF-8 file relative to default_cwd (scheme case-insensitive)
    file_page = reader.handler(ResourceReadRequest("SSH://staging/service.log", offset=2, limit=1), caller, services)
    assert file_page is not None
    assert file_page.body["raw_content"] == "beta target\n"
    assert "Next offset: 3" in file_page.output.text
    assert file_page.body.get("truncated") is True

    # 3. Large > 1.5 MiB remote file reads mid-file slice cleanly
    huge_page = reader.handler(ResourceReadRequest("ssh://staging/huge.log", offset=20000, limit=2), caller, services)
    assert huge_page is not None
    assert "line-20000 " in str(huge_page.body["raw_content"])
    assert "line-20001 " in str(huge_page.body["raw_content"])
    assert huge_page.body["next_offset"] == 20002

    # 4. Absent path returns None; out-of-range offset raises ValueError
    assert reader.handler(ResourceReadRequest("ssh://staging/missing.txt"), caller, services) is None
    with pytest.raises(ValueError, match="out of range"):
        reader.handler(ResourceReadRequest("ssh://staging/service.log", offset=99), caller, services)

    # 5. Binary file fails cleanly
    with pytest.raises(ValueError, match="binary"):
        reader.handler(ResourceReadRequest("ssh://staging/bin.dat"), caller, services)

    # 6. Unconfigured host is refused
    with pytest.raises(PermissionError, match="not configured"):
        reader.handler(ResourceReadRequest("ssh://unlisted/etc/passwd"), caller, services)

    # 7. Enumerate & Search URIs round-trip cleanly back into read() without double-prefixing default_cwd!
    listed = reader.enumerate(ResourceEnumRequest("ssh://staging/"), caller, services)
    assert listed is not None
    uris = {e.uri for e in listed.entries}
    assert "ssh://staging/service.log" in uris
    roundtripped = reader.handler(ResourceReadRequest("ssh://staging/service.log", offset=1, limit=1), caller, services)
    assert roundtripped is not None and roundtripped.body["raw_content"] == "alpha line\n"

    # 7b. Pattern pushdown finds *.log on page 1 even behind >220 non-matching files!
    for idx in range(230):
        (remote_root / "app" / f"a-{idx:03d}.txt").write_text("noise\n", encoding="utf-8")
    filtered = reader.enumerate(ResourceEnumRequest("ssh://staging/", pattern="*.log", limit=10), caller, services)
    assert filtered is not None
    assert {e.uri for e in filtered.entries} == {"ssh://staging/huge.log", "ssh://staging/service.log"}

    matches = reader.search(ResourceSearchRequest("ssh://staging/", pattern="TARGET", ignore_case=True), caller, services)
    assert matches is not None
    assert len(matches.matches) == 1
    assert matches.matches[0].uri == "ssh://staging/service.log"
    assert matches.matches[0].line == 2
    match_read = reader.handler(ResourceReadRequest(matches.matches[0].uri, offset=matches.matches[0].line, limit=1), caller, services)
    assert match_read is not None and match_read.body["raw_content"] == "beta target\n"

    # 8. Invalid regex surfaces grep failure instead of silently returning empty matches
    with pytest.raises(RuntimeError, match="failed"):
        reader.search(ResourceSearchRequest("ssh://staging/service.log", pattern="[unclosed", regex=True), caller, services)

    # 9. Plugin close tears down ControlMaster sockets opened during the session
    assert plugin.close is not None
    plugin.close()
    logged_argvs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert any("-O" in argv and "exit" in argv for argv in logged_argvs)


def test_ssh_exec_tool_execution_utf8_spill_read_only_timeout_and_cancel(tmp_path: Path) -> None:
    fake_ssh, remote_root, _log_path = _install_fake_ssh(tmp_path)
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

    # Large multi-byte UTF-8 (CJK) output stays strictly <= TOOL_OUTPUT_BYTES and spills to artifact://
    cjk_cmd = "python3 -c 'print(\"中文测试输出\" * 4000)'"
    big = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": cjk_cmd}), context=ctx, services=services)
    assert isinstance(big, ToolSuccess)
    assert len(big.output.text.encode("utf-8")) <= TOOL_OUTPUT_BYTES
    assert big.result_reference is not None
    assert big.result_reference.uri in big.output.text
    assert big.output.bounds.truncated is True and big.output.bounds.reference == big.result_reference

    # Non-zero exit mapped to ToolFailure
    failed = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "echo oops >&2; exit 7"}), context=ctx, services=services)
    assert isinstance(failed, ToolFailure)
    assert "exit" in failed.error.lower() and "7" in failed.error

    # Timeout reports timeout_seconds
    timed_out = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "sleep 3", "timeout": 1}), context=ctx, services=services)
    assert isinstance(timed_out, ToolFailure)
    assert timed_out.timeout_seconds == 1
    assert "timed out" in timed_out.error.lower()

    # Pre-cancelled abort signal reports CONFIRMED_CANCELLED_STOP
    abort = AbortSignal(cancelled=True, reason="user_stop")
    cancel_ctx = make_tool_context(workspace=tmp_path, invocation_id="inv2", abort_signal=abort)
    cancelled = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "sleep 5"}), context=cancel_ctx, services=services)
    assert isinstance(cancelled, ToolFailure)
    assert cancelled.execution == CONFIRMED_CANCELLED_STOP
    assert "cancel" in cancelled.error.lower()

    # Mid-flight cancellation via AbortSignal.on_cancel terminates sleep promptly
    live_abort = AbortSignal()
    timer = threading.Timer(0.1, lambda: live_abort.set_cancelled(True, reason="user_stop"))
    timer.start()
    started = time.monotonic()
    try:
        mid_ctx = make_tool_context(workspace=tmp_path, invocation_id="inv3", abort_signal=live_abort)
        mid_cancel = tool.invoke(ToolCall("ssh_exec", {"alias": "dev", "command": "sleep 5"}), context=mid_ctx, services=services)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert isinstance(mid_cancel, ToolFailure)
    assert mid_cancel.execution == CONFIRMED_CANCELLED_STOP
    assert elapsed < 2.0


def test_ssh_plugin_opt_in_end_to_end_read_glob_grep_and_governance(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX fake ssh script")
    fake_ssh, remote_root, _log_path = _install_fake_ssh(tmp_path)
    (remote_root / "app").mkdir()
    (remote_root / "app" / "note.log").write_text("remote hello TARGET\n", encoding="utf-8")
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
                            "hosts": {"dev": {"host": "127.0.0.1", "default_cwd": "app"}},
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

            # End-to-end files.glob -> files.read roundtrip
            glob_res = core.plugin_runtime.tool_bindings["glob"].tool.invoke(
                ToolCall("glob", {"path": "ssh://dev/", "pattern": "*.log"}),
                context=ctx,
                services=services,
            )
            assert isinstance(glob_res, ToolSuccess)
            assert "ssh://dev/note.log" in glob_res.output.text

            read_res = core.plugin_runtime.tool_bindings["read"].tool.invoke(
                ToolCall("read", {"path": "ssh://dev/note.log"}),
                context=ctx,
                services=services,
            )
            assert isinstance(read_res, ToolSuccess)
            assert "remote hello TARGET" in read_res.output.text

            # End-to-end files.grep
            grep_res = core.plugin_runtime.tool_bindings["grep"].tool.invoke(
                ToolCall("grep", {"path": "ssh://dev/", "pattern": "target", "ignore_case": True}),
                context=ctx,
                services=services,
            )
            assert isinstance(grep_res, ToolSuccess)
            assert "ssh://dev/note.log" in grep_res.output.text
