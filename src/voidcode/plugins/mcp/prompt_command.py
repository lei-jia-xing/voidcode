"""Client commands for browsing and rendering MCP prompts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import ClassVar

from pydantic import Field

from voidcode.sdk.arguments import Arguments, NoArguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult, PydanticCommand
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect

from .types import McpCallError, McpManager, McpPromptResult


class McpPromptsCommand(PydanticCommand[NoArguments]):
    args_model = NoArguments
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="mcp.prompts",
        description="List prompts exposed by configured MCP servers without starting a model turn.",
        argument_schema=NoArguments.model_json_schema(),
        effects=frozenset({ToolEffect.WRITE, ToolEffect.NETWORK}),
    )

    def __init__(self, manager: McpManager) -> None:
        self._manager = manager

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = args
        lines: list[str] = []
        errors: list[str] = []
        for server_name in sorted(self._manager.configuration.servers):
            try:
                prompts = self._manager.list_prompts(
                    server_name=server_name,
                    workspace=invocation.context.require_workspace(),
                    session_id=invocation.context.require_session_id(),
                    process_services=services,
                    abort_signal=invocation.context.abort_signal,
                )
            except McpCallError as exc:
                errors.append(f"{server_name}: {exc}")
                continue
            lines.append(f"# {server_name}")
            if not prompts:
                lines.append("- no prompts")
            for prompt in prompts:
                arguments = ""
                if prompt.arguments is not None:
                    arguments = " (" + ", ".join(argument.name + ("*" if argument.required is True else "") for argument in prompt.arguments) + ")"
                lines.append(f"- {prompt.name}{arguments}: {prompt.description or prompt.title or ''}")
        if errors:
            lines.append("Errors:\n" + "\n".join(f"- {error}" for error in errors))
        if not lines:
            lines.append("No MCP prompts are configured.")
        return CommandResult(status="error" if errors and not any(line.startswith("# ") for line in lines) else "ok", output="\n".join(lines))


class _McpPromptArgs(Arguments):
    server: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    arguments: dict[str, str] = Field(default_factory=dict)


class McpPromptCommand(PydanticCommand[_McpPromptArgs]):
    args_model = _McpPromptArgs
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="mcp.prompt",
        description="Render one MCP prompt and enqueue it as a user message for the next model turn.",
        argument_schema=_McpPromptArgs.model_json_schema(),
        text_argument="prompt",
        effects=frozenset({ToolEffect.WRITE, ToolEffect.NETWORK, ToolEffect.SESSION}),
    )

    def __init__(self, manager: McpManager) -> None:
        self._manager = manager

    def invoke_args(self, args: _McpPromptArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        try:
            result = self._manager.get_prompt(
                server_name=args.server,
                prompt_name=args.prompt,
                arguments=args.arguments,
                workspace=invocation.context.require_workspace(),
                session_id=invocation.context.require_session_id(),
                process_services=services,
                abort_signal=invocation.context.abort_signal,
            )
        except McpCallError as exc:
            return CommandResult(status="error", error=str(exc))
        payload = json.dumps(json_wire_object(result.as_payload()), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        artifact = services.spill_artifact(payload, media_type="application/json")
        rendered = f"[Full MCP prompt result: {artifact.uri}]\n\n{_render_prompt(result)}"
        services.enqueue_continuation({"text": rendered}, role="user")
        return CommandResult(status="ok", output=f"Rendered MCP prompt {args.server}/{args.prompt} and queued it for the next turn.")


def _render_prompt(result: McpPromptResult) -> str:
    lines: list[str] = []
    if result.description:
        lines.append(result.description)
    for index, message in enumerate(result.messages):
        lines.append(f"[MCP prompt message {index}: {message.role}]")
        lines.append(_render_content(message.content))
    if not result.messages:
        lines.append("[no prompt messages]")
    return "\n\n".join(lines)


def _render_content(content: Mapping[str, object]) -> str:
    kind = content.get("type")
    if kind == "text":
        text = content.get("text")
        return text if isinstance(text, str) else "[invalid MCP text content]"
    if kind == "resource":
        resource = content.get("resource")
        if not isinstance(resource, Mapping):
            return "[invalid MCP embedded resource]"
        text = resource.get("text")
        if isinstance(text, str):
            return f"[MCP resource {resource.get('uri')}]\n{text}"
        return f"[MCP binary resource {resource.get('uri')}; see the prompts/get result artifact]"
    if kind in {"image", "audio"}:
        return f"[MCP {kind} content {content.get('mimeType')}; see the prompts/get result artifact]"
    if kind == "resource_link":
        return f"[MCP resource reference {content.get('uri')}; remote resources are not fetched]"
    return f"[unsupported MCP prompt content: {json.dumps(json_wire_object(content), ensure_ascii=False)}]"
