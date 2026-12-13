"""Tests for standardized stdlib logging config, context correlation, and redaction."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from voidcode import cli
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.log_context import LogContext, LogContextFilter, bind_log_context, current_log_context
from voidcode.log_config import (
    LOG_FILENAME,
    JsonLogFormatter,
    TextLogFormatter,
    configure_logging,
    redact_log_text,
    reset_logging,
)
from voidcode.plugins.web.web_fetch import _safe_log_url

_PROBE_PLUGIN = """
from __future__ import annotations

import logging

from voidcode.sdk.commands import CommandDefinition, CommandResult
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.tools import TextOutput, ToolCall, ToolDefinition, ToolEffect, ToolSuccess

logger = logging.getLogger("voidcode.plugins.probe_test")


class ProbeProvider:
    name = "probe"

    def propose_turn(self, request):
        logger.info("provider proposing turn with Bearer provider-secret-token")
        if any(getattr(msg, "role", None) == "tool" for msg in request.messages):
            return ProviderTurnResult(output="done", tool_calls=())
        return ProviderTurnResult(
            output="",
            tool_calls=(
                ToolCall("probe_read", {"tag": "first"}, "call-1"),
                ToolCall("probe_read", {"tag": "second"}, "call-2"),
            ),
            done_reason="tool_calls",
        )


class ProbeReadTool:
    @property
    def definition(self):
        return ToolDefinition(
            name="probe_read",
            description="Read probe for logging context tests",
            effects=frozenset({ToolEffect.READ}),
        )

    def invoke(self, call, *, context, services):
        logger.info("tool executing tag=%s api_key=tool-secret-123", call.arguments.get("tag"))
        return ToolSuccess(call.tool_name, TextOutput(f"ok:{call.arguments.get('tag')}"))


class ProbePingCommand:
    @property
    def definition(self):
        return CommandDefinition(name="probe.ping", description="Command probe for logging context tests")

    def invoke(self, invocation, services):
        logger.info("command executing session=%s", invocation.context.session_id)
        return CommandResult(status="ok", output="pong")


def create_plugin(config=None):
    return Plugin(
        providers=(ProbeProvider(),),
        tools=(ProbeReadTool(),),
        commands=(ProbePingCommand(),),
    )
"""


def test_bind_log_context_nested_merge_reset_and_filter_override() -> None:
    assert current_log_context() == LogContext()

    with bind_log_context(session_id="sess-1", revision_id="rev-1") as outer:
        assert outer == LogContext(session_id="sess-1", revision_id="rev-1")
        with bind_log_context(run_id="run-1", invocation_id="inv-1") as inner:
            assert inner == LogContext(
                session_id="sess-1",
                run_id="run-1",
                revision_id="rev-1",
                invocation_id="inv-1",
            )
            with bind_log_context(session_id="sess-isolated", clear=True) as isolated:
                assert isolated == LogContext(session_id="sess-isolated")
            assert current_log_context() == inner
        assert current_log_context() == outer

    assert current_log_context() == LogContext()

    record = logging.LogRecord("voidcode.test", logging.INFO, __file__, 1, "msg", (), None)
    filt = LogContextFilter()
    with bind_log_context(session_id="sess-ctx", run_id="run-ctx"):
        record.session_id = "explicit-sess"
        assert filt.filter(record) is True

    for field_name, expected in (
        ("session_id", "explicit-sess"),
        ("run_id", "run-ctx"),
        ("revision_id", "-"),
        ("invocation_id", "-"),
    ):
        value = getattr(record, field_name)
        assert isinstance(value, str)
        assert value == expected


def test_redact_log_text_and_web_fetch_safe_url() -> None:
    assert redact_log_text("") == ""
    raw = (
        "Authorization: Bearer sk-secret-abc123; "
        "proxy=https://alice:hunter2@proxy.example.com:8443/path?api_key=xyz&token=tok123; "
        "auth=Basic dXNlcjpwYXNz; password='my pass'; plain=ok"
    )
    cleaned = redact_log_text(raw)
    assert "sk-secret-abc123" not in cleaned
    assert "hunter2" not in cleaned
    assert "xyz" not in cleaned
    assert "tok123" not in cleaned
    assert "dXNlcjpwYXNz" not in cleaned
    assert "my pass" not in cleaned
    assert "Authorization: Bearer [REDACTED]" in cleaned
    assert "auth=Basic [REDACTED]" in cleaned
    assert "https://[REDACTED]@proxy.example.com:8443/path" in cleaned
    assert "plain=ok" in cleaned

    assert _safe_log_url("https://user:pass@example.com:8443/v1/docs?token=secret#frag") == "https://example.com:8443/v1/docs"
    assert _safe_log_url("http://[::1") == "<invalid-url>"

    # JSON-shaped logs: quoted keys must redact exactly like kv pairs.
    jsonish = '{"api_key": "sk-json-secret", "nested": {"access_token": "tok-json"}, "plain": "ok"}'
    cleaned_json = redact_log_text(jsonish)
    assert "sk-json-secret" not in cleaned_json
    assert "tok-json" not in cleaned_json
    assert '"api_key": [REDACTED]' in cleaned_json
    assert '"plain": "ok"' in cleaned_json


def test_text_and_json_log_formatters_include_context_and_redact() -> None:
    filt = LogContextFilter()
    text_fmt = TextLogFormatter()
    json_fmt = JsonLogFormatter()

    with bind_log_context(session_id="s1", run_id="r1", invocation_id="inv1"):
        try:
            raise RuntimeError("failed for Bearer exc-secret-999")
        except RuntimeError as exc:
            record = logging.LogRecord(
                "voidcode.test",
                logging.ERROR,
                __file__,
                1,
                "request failed token=%s",
                ("msg-secret-111",),
                (type(exc), exc, exc.__traceback__),
            )
        filt.filter(record)

    text_line = text_fmt.format(record)
    assert "Z ERROR voidcode.test [session_id=s1 run_id=r1 invocation_id=inv1]: request failed token=[REDACTED]" in text_line
    assert "msg-secret-111" not in text_line
    assert "exc-secret-999" not in text_line
    assert "Bearer [REDACTED]" in text_line

    record_no_ctx = logging.LogRecord("voidcode.plain", logging.INFO, __file__, 1, "hello", (), None)
    filt.filter(record_no_ctx)
    assert "[] " not in text_fmt.format(record_no_ctx)

    # Clear cached exc_text so JsonLogFormatter runs exception redaction directly too.
    record.exc_text = None
    json_line = json_fmt.format(record)
    assert "\n" not in json_line
    payload = json.loads(json_line)
    assert payload["level"] == "ERROR"
    assert payload["logger"] == "voidcode.test"
    assert payload["session_id"] == "s1"
    assert payload["run_id"] == "r1"
    assert payload["invocation_id"] == "inv1"
    assert "revision_id" not in payload
    assert payload["message"] == "request failed token=[REDACTED]"
    assert "exc-secret-999" not in payload["exception"]
    assert "Bearer [REDACTED]" in payload["exception"]


def test_configure_logging_validation_and_reset(tmp_path: Path) -> None:
    try:
        with pytest.raises(ValueError, match="VOIDCODE_LOG_LEVEL"):
            configure_logging(console_stderr=False, env={"VOIDCODE_LOG_LEVEL": "VERBOSE"})

        with pytest.raises(ValueError, match="VOIDCODE_LOG_FORMAT"):
            configure_logging(console_stderr=False, env={"VOIDCODE_LOG_FORMAT": "yaml"})

        with pytest.raises(ValueError, match="NUL"):
            configure_logging(console_stderr=False, env={"VOIDCODE_LOG_FILE": "bad\x00.log"})

        real_target = tmp_path / "real.log"
        real_target.write_text("", encoding="utf-8")
        symlink_log = tmp_path / "link.log"
        symlink_log.symlink_to(real_target)
        with pytest.raises(ValueError, match="symlink"):
            configure_logging(console_stderr=False, log_file_override=symlink_log)

        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        symlink_dir = tmp_path / "link_dir"
        symlink_dir.symlink_to(real_dir, target_is_directory=True)
        with pytest.raises(ValueError, match="symlink"):
            configure_logging(console_stderr=False, log_file_override=symlink_dir / "app.log")

        pkg_logger = logging.getLogger("voidcode")
        unmanaged = logging.NullHandler()
        pkg_logger.addHandler(unmanaged)
        try:
            configure_logging(state_dir=tmp_path / "state", console_stderr=False, env={})
            assert unmanaged in pkg_logger.handlers
            reset_logging()
            assert unmanaged in pkg_logger.handlers
            assert pkg_logger.propagate is True
            assert pkg_logger.level == logging.NOTSET
        finally:
            pkg_logger.removeHandler(unmanaged)
    finally:
        reset_logging()


def test_configure_logging_tui_mode_and_posix_permissions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    try:
        settings = configure_logging(
            state_dir=state_dir,
            workspace=workspace,
            console_stderr=False,
            env={"VOIDCODE_LOG_FORMAT": "json", "VOIDCODE_LOG_LEVEL": "INFO"},
        )
        expected_log = state_dir.resolve() / "logs" / LOG_FILENAME
        assert settings.log_file == expected_log
        assert settings.console_stderr is False

        logging.getLogger("voidcode.tui.probe").error("tui error api_key=hidden999")
        captured = capsys.readouterr()
        assert captured.err == ""

        for handler in logging.getLogger("voidcode").handlers:
            handler.flush()

        lines = expected_log.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["level"] == "ERROR"
        assert record["message"] == "tui error api_key=[REDACTED]"
        if os.name == "posix":
            assert expected_log.stat().st_mode & 0o777 == 0o600
    finally:
        reset_logging()


def test_configure_logging_skips_state_dir_inside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    nested_state = workspace / ".voidcode-state"
    try:
        settings = configure_logging(state_dir=nested_state, workspace=workspace, console_stderr=False, env={})
        assert settings.log_file is None
        assert not (nested_state / "logs").exists()
    finally:
        reset_logging()


def test_cli_show_skips_log_file_and_resets_handlers(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    rc = cli.main(["--workspace", str(workspace), "--state-dir", str(state_dir), "session", "show", "missing-session"])
    assert rc != 0
    assert not (state_dir / "logs").exists()
    pkg_logger = logging.getLogger("voidcode")
    assert pkg_logger.handlers == []
    assert pkg_logger.propagate is True


def test_core_run_and_command_propagate_correlation_ids(tmp_path: Path) -> None:
    source = tmp_path / "probe_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(_PROBE_PLUGIN, encoding="utf-8")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins: dict[str, object] = {name: {"enabled": False} for name in bundled_sources()}
    plugins["probe"] = {"path": str(source)}
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "probe/test"},
                "providers": {"probe": {"base_url": "http://127.0.0.1/unused"}},
                "plugins": plugins,
            }
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    log_file = state_dir / "logs" / LOG_FILENAME
    try:
        configure_logging(
            state_dir=state_dir,
            workspace=workspace,
            console_stderr=False,
            env={"VOIDCODE_LOG_LEVEL": "INFO", "VOIDCODE_LOG_FORMAT": "json"},
        )
        with open_core(workspace, state_dir=state_dir) as core:
            result = core.run("run probe")
            assert result.status == "completed"
            assert result.output == "done"

            cmd_res = core.invoke_command(
                result.session_id,
                "probe.ping",
                {},
                expected_revision=core.revision_id,
            )
            assert cmd_res.status == "ok"

        for handler in logging.getLogger("voidcode").handlers:
            handler.flush()

        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        probe_entries = [entry for entry in entries if entry["logger"] == "voidcode.plugins.probe_test"]

        provider_logs = [e for e in probe_entries if "provider proposing turn" in e["message"]]
        tool_logs = [e for e in probe_entries if "tool executing" in e["message"]]
        command_logs = [e for e in probe_entries if "command executing" in e["message"]]

        assert len(provider_logs) == 2
        assert len(tool_logs) == 2
        assert len(command_logs) == 1

        for entry in provider_logs:
            assert entry["session_id"] == result.session_id
            assert entry["run_id"] == result.run_id
            assert entry["revision_id"] == core.revision_id
            assert "provider-secret-token" not in entry["message"]
            assert "Bearer [REDACTED]" in entry["message"]

        tool_invocation_ids = {entry.get("invocation_id") for entry in tool_logs}
        assert len(tool_invocation_ids) == 2
        assert None not in tool_invocation_ids
        for entry in tool_logs:
            assert entry["session_id"] == result.session_id
            assert entry["run_id"] == result.run_id
            assert entry["revision_id"] == core.revision_id
            assert "tool-secret-123" not in entry["message"]
            assert "api_key=[REDACTED]" in entry["message"]

        cmd_entry = command_logs[0]
        assert cmd_entry["session_id"] == result.session_id
        assert cmd_entry["run_id"] == result.run_id
        assert cmd_entry["revision_id"] == core.revision_id
    finally:
        reset_logging()
