"""Governed remote execution tool (``ssh_exec``) over allowlisted SSH hosts."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from typing import ClassVar

from pydantic import Field

from voidcode.capabilities.tool_errors import expected_failures
from voidcode.sdk import ui
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    TOOL_OUTPUT_BYTES,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)
from voidcode.sdk.ui import HighlightGroup, UiViewData

from .config import SshPluginConfig
from .transport import run_ssh_command, wrap_remote_cwd

_MAX_CAPTURE_BYTES = 128 * 1024
_PREVIEW_CHARS = TOOL_OUTPUT_BYTES // 2


class _SshExecArgs(Arguments):
    alias: str = Field(min_length=1, description="Configured host alias from plugins.ssh.config.hosts.")
    command: str = Field(min_length=1, description="Shell command to execute on the configured remote host.")
    cwd: str | None = Field(default=None, min_length=1, description="Optional remote working directory.")
    timeout: int | None = Field(default=None, ge=1, le=300, description="Timeout in seconds (defaults to plugin default_timeout).")


@dataclass(frozen=True, slots=True)
class _SshExecBody:
    alias: str
    destination: str
    command: str
    exit_code: int
    duration_ms: int
    cwd: str | None = None
    truncated: bool = False

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "alias": self.alias,
            "destination": self.destination,
            "command": self.command,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
        }
        if self.cwd is not None:
            payload["cwd"] = self.cwd
        if self.truncated:
            payload["truncated"] = True
        return payload


def _format_output(stdout_text: str, stderr_text: str, *, truncated: bool) -> str:
    parts: list[str] = []
    if stdout_text:
        parts.append(stdout_text[:_PREVIEW_CHARS])
    if stderr_text:
        prefix = "[stderr]\n" if parts else ""
        parts.append(f"{prefix}{stderr_text[: _PREVIEW_CHARS // 2]}")
    text = "\n".join(parts) or "(no output)"
    if truncated or len(stdout_text) > _PREVIEW_CHARS or len(stderr_text) > (_PREVIEW_CHARS // 2):
        text += "\n... (output truncated)"
    return text


class SshExecTool(PydanticTool[_SshExecArgs]):
    """Run one governed command on an allowlisted SSH host."""

    args_model = _SshExecArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="ssh_exec",
        icon=Icon(glyph="⇄"),
        description="Execute a shell command on an explicitly configured SSH host alias.",
        input_schema=_SshExecArgs.model_json_schema(),
        effects=frozenset({ToolEffect.EXECUTE, ToolEffect.NETWORK}),
        replay_policy="never",
        deferred=True,
    )

    def __init__(self, config: SshPluginConfig) -> None:
        self._config = config

    @expected_failures
    def invoke_args(self, args: _SshExecArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        _ = services
        host_cfg = self._config.hosts.get(args.alias)
        if host_cfg is None:
            configured = ", ".join(sorted(self._config.hosts)) or "none"
            message = f"SSH host '{args.alias}' is not configured in plugins.ssh.config.hosts (configured: {configured})."
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(text=message),
                diagnostics=ToolDiagnostics(
                    kind="permission_denied",
                    summary=message,
                    guidance="Use an alias declared under [plugins.ssh.config.hosts] in voidcode.toml.",
                ),
            )
        if host_cfg.read_only:
            message = f"SSH host '{args.alias}' is marked read_only; ssh_exec is disabled for this host."
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(text=message),
                diagnostics=ToolDiagnostics(
                    kind="permission_denied",
                    summary=message,
                    guidance="Use read-only ssh:// resource inspection or update host read_only=false if mutation is intended.",
                ),
            )

        effective_cwd = args.cwd if args.cwd is not None else host_cfg.default_cwd
        timeout = args.timeout if args.timeout is not None else self._config.default_timeout
        remote_cmd = wrap_remote_cwd(args.command, effective_cwd)
        try:
            res = run_ssh_command(
                self._config,
                host_cfg,
                remote_cmd,
                timeout=timeout,
                max_output_bytes=_MAX_CAPTURE_BYTES,
                abort_signal=context.abort_signal,
            )
        except CancelledError as exc:
            return ToolFailure(tool_name=self.definition.name, error=str(exc), output=TextOutput(text=str(exc)))
        except (TimeoutError, FileNotFoundError, OSError) as exc:
            return ToolFailure(tool_name=self.definition.name, error=str(exc), output=TextOutput(text=str(exc)))

        stdout_text = res.stdout.decode("utf-8", errors="replace")
        stderr_text = res.stderr.decode("utf-8", errors="replace")
        truncated = res.stdout_truncated or res.stderr_truncated
        rendered = _format_output(stdout_text, stderr_text, truncated=truncated)
        body = _SshExecBody(
            alias=args.alias,
            destination=host_cfg.destination,
            command=args.command,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            cwd=effective_cwd,
            truncated=truncated,
        )
        rail_hl: HighlightGroup = "accent" if res.exit_code == 0 else "dim"
        badge_hl: HighlightGroup = "success" if res.exit_code == 0 else "error"
        display = UiViewData(
            root=ui.text(
                ui.span("▎ ", highlight=rail_hl),
                ui.span(f"exit {res.exit_code}", highlight=badge_hl, bold=True),
                ui.span(f" · {host_cfg.destination} · {res.duration_ms}ms", highlight="dim"),
            )
        )
        if res.exit_code != 0:
            err = f"SSH command on '{args.alias}' exited with code {res.exit_code}."
            return ToolFailure(
                tool_name=self.definition.name,
                error=err,
                output=TextOutput(text=f"{err}\n\n{rendered}"),
                body=body,
                display=display,
            )
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(text=rendered),
            body=body,
            display=display,
        )
