"""Passive session-scoped MCP inventory and bounded model context."""

from __future__ import annotations

from typing import ClassVar, Literal, Required, TypedDict

from pydantic import Field

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandPresentation, CommandResult, PydanticCommand, SlashEntry
from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices

from .types import (
    McpCachedServerSurface,
    McpCachedSurface,
    McpManager,
    McpManagerState,
    McpPromptDescriptor,
    McpServerStatus,
    McpToolDescriptor,
)

MAX_SERVERS = 32
MAX_TOOLS_PER_SERVER = 50
MAX_PROMPTS_PER_SERVER = 50
MAX_CONTEXT_BYTES = 4000
MAX_TOOL_NAME_CHARS = 96
MAX_DESCRIPTION_CHARS = 160
MAX_DISABLED_REASON_CHARS = 160
MAX_ERROR_CHARS = 800
MAX_SERVER_NAME_CHARS = 120
MCP_DISABLED_MESSAGE = "MCP support is disabled by configuration."

type McpInventoryStatus = McpServerStatus | Literal["configured", "unknown"]
type McpInventoryKind = Literal["tools", "prompts"]


class McpInventoryTool(TypedDict, total=False):
    name: Required[str]
    description: str
    enabled: bool
    disabled_reason: str | None


class McpInventoryPrompt(TypedDict, total=False):
    name: Required[str]
    title: str
    description: str
    arguments: list[str]


class McpInventoryServer(TypedDict):
    name: str
    status: McpInventoryStatus
    error: str | None
    tools: list[McpInventoryTool]
    tools_known: int | None
    prompts: list[McpInventoryPrompt]
    prompts_known: int | None


class _McpInventoryArgs(Arguments):
    server: str | None = Field(default=None, min_length=1)
    kind: McpInventoryKind = "tools"
    offset: int = Field(default=0, ge=0)


class McpInventoryCommand(PydanticCommand[_McpInventoryArgs]):
    """List configured MCP servers and this session's known tools/prompts without connecting."""

    args_model = _McpInventoryArgs
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="mcp",
        description="List configured MCP servers and their known tools or prompts.",
        entry=SlashEntry(argument="server", hint='[server] or {"server":"…","kind":"prompts","offset":0}'),
    )

    def __init__(self, manager: McpManager) -> None:
        self._manager = manager

    def invoke_args(self, args: _McpInventoryArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = services
        workspace = invocation.context.require_workspace()
        session_id = invocation.context.require_session_id()
        state = self._manager.current_state()
        if _disabled_with_servers(state):
            return _disabled_result()
        surface = self._manager.cached_surface(workspace=workspace, session_id=session_id)
        servers = _inventory_servers(state, surface)
        selected = args.server
        if selected is not None:
            server = next((row for row in servers if row["name"] == selected), None)
            if server is None:
                return CommandResult(status="error", error=f"Unknown MCP server: {selected}. Reopen /mcp to choose a configured server.")
            discovered = surface.servers.get(server["name"])
            items = _items_for(discovered, args.kind)
            if args.offset > len(items):
                return CommandResult(status="error", error=f"{args.kind.title()} offset is beyond the cached inventory; reopen /mcp.")
            known = server["tools_known"] if args.kind == "tools" else server["prompts_known"]
            lines = [
                f"# {_display_text(str(server['name']), MAX_SERVER_NAME_CHARS)}",
                f"Status: {server['status']}",
                f"{args.kind.title()}: {'not discovered' if known is None else known}",
            ]
            if server["error"]:
                lines.append(f"Error: {server['error']}")
            for item in items[args.offset : args.offset + 10]:
                if args.kind == "tools":
                    if not isinstance(item, McpToolDescriptor):
                        raise ValueError("MCP tools inventory contains a non-tool descriptor")
                    tool = _tool_payload(item)
                    status = "enabled" if tool["enabled"] else "disabled"
                    lines.append(f"- {str(tool['name'])[:120]} [{status}]: {str(tool['description'] or '')[:120]}")
                    if tool["disabled_reason"]:
                        lines.append(f"  Reason: {str(tool['disabled_reason'])[:120]}")
                else:
                    if not isinstance(item, McpPromptDescriptor):
                        raise ValueError("MCP prompts inventory contains a non-prompt descriptor")
                    prompt = _prompt_payload(item)
                    lines.append(f"- {str(prompt['name'])[:120]}: {str(prompt.get('title') or prompt.get('description') or '')[:120]}")
                    if prompt["arguments"]:
                        lines.append(f"  Arguments: {', '.join(prompt['arguments'])[:240]}")
            actions: list[dict[str, object]] = [{"label": "Back to servers", "action": "mcp"}]
            if args.offset:
                actions.append(
                    {
                        "label": f"Previous {args.kind}",
                        "action": "mcp",
                        "arguments": {"server": selected, "kind": args.kind, "offset": max(0, args.offset - 10)},
                    }
                )
            if args.offset + 10 < len(items):
                actions.append(
                    {
                        "label": f"Next {args.kind}",
                        "action": "mcp",
                        "arguments": {"server": selected, "kind": args.kind, "offset": args.offset + 10},
                    }
                )
            if isinstance(known, int):
                lines.append(f"Showing {args.kind} {args.offset}–{min(args.offset + 10, known)} of {known}.")
            return CommandResult(
                status="ok",
                output="\n".join(lines),
                data={"server": server, "kind": args.kind},
                presentation=CommandPresentation(
                    title="MCP server details",
                    view_type="markdown",
                    data={"content": "\n\n".join(lines), "actions": actions},
                ),
            )
        if not servers:
            presentation = CommandPresentation(
                title="MCP servers",
                view_type="notice",
                data={"message": "No MCP servers are configured. Configure servers in voidcode.toml, then run /reload."},
            )
        else:
            presentation = CommandPresentation(
                title="MCP servers",
                view_type="choices",
                data={
                    "options": [
                        {"id": row["name"], "label": f"{_display_text(str(row['name']), MAX_SERVER_NAME_CHARS)} · {row['status']}"} for row in servers
                    ],
                    "action": "mcp",
                    "argument_name": "server",
                },
            )
        return CommandResult(
            status="ok",
            output=_render_inventory(servers),
            data={"servers": servers},
            presentation=presentation,
        )


def context_contribution(manager: McpManager, context: ToolContext) -> ContextContribution | None:
    workspace = context.require_workspace()
    state = manager.current_state()
    if _disabled_with_servers(state):
        return ContextContribution(content=f"{MCP_DISABLED_MESSAGE} Do not call MCP tools.", cache_scope="dynamic")
    surface = manager.cached_surface(workspace=workspace, session_id=context.require_session_id())
    servers = _inventory_servers(state, surface, include_details=False)
    if not servers:
        return None
    lines = [
        "MCP servers (call mcp_discover to project remote tools natively; use mcp_list_resources/mcp_read_resource "
        "and mcp_list_resource_templates for resources):"
    ]
    for server in servers:
        tools = server["tools"]
        prompts = server["prompts"]
        tool_names = ", ".join(str(tool["name"]) for tool in tools) if tools else "no tools" if server["tools_known"] == 0 else "tools not discovered"
        prompt_names = (
            ", ".join(str(prompt["name"]) for prompt in prompts)
            if prompts
            else "no prompts"
            if server["prompts_known"] == 0
            else "prompts not discovered"
        )
        line = f"- {_display_text(str(server['name']), MAX_SERVER_NAME_CHARS)} [{server['status']}]: {tool_names}; {prompt_names}"
        if len("\n".join([*lines, line]).encode("utf-8")) > MAX_CONTEXT_BYTES:
            break
        lines.append(line)
    return ContextContribution(content="\n".join(lines), cache_scope="dynamic")


def _disabled_with_servers(state: McpManagerState) -> bool:
    return bool(state.configuration.servers) and state.configuration.configured_enabled is not True


def _disabled_result() -> CommandResult:
    return CommandResult(
        status="ok",
        output=MCP_DISABLED_MESSAGE,
        data={"enabled": False},
        presentation=CommandPresentation(
            title="MCP servers",
            view_type="notice",
            data={"message": MCP_DISABLED_MESSAGE},
        ),
    )


def _items_for(
    surface: McpCachedServerSurface | None,
    kind: McpInventoryKind,
) -> tuple[McpToolDescriptor, ...] | tuple[McpPromptDescriptor, ...]:
    if surface is None:
        return ()
    if kind == "tools":
        return surface.tools or ()
    return surface.prompts or ()


def _inventory_servers(
    state: McpManagerState,
    surface: McpCachedSurface,
    *,
    include_details: bool = True,
) -> list[McpInventoryServer]:
    configured = state.configuration.servers
    servers: list[McpInventoryServer] = []
    for name in sorted(set(configured) | set(surface.servers))[:MAX_SERVERS]:
        discovered = surface.servers.get(name)
        tools = () if discovered is None or discovered.tools is None else discovered.tools
        prompts = () if discovered is None or discovered.prompts is None else discovered.prompts
        bounded_tools = tools[:MAX_TOOLS_PER_SERVER]
        bounded_prompts = prompts[:MAX_PROMPTS_PER_SERVER]
        tool_rows: list[McpInventoryTool]
        prompt_rows: list[McpInventoryPrompt]
        if include_details:
            tool_rows = [_tool_payload(tool) for tool in bounded_tools]
            prompt_rows = [_prompt_payload(prompt) for prompt in bounded_prompts]
        else:
            tool_rows = [McpInventoryTool(name=_display_text(tool.tool_name, MAX_TOOL_NAME_CHARS)) for tool in bounded_tools]
            prompt_rows = [McpInventoryPrompt(name=_display_text(prompt.name, MAX_TOOL_NAME_CHARS)) for prompt in bounded_prompts]
        runtime = state.servers.get(name)
        status: McpInventoryStatus = runtime.status if runtime is not None else "configured" if name in configured else "unknown"
        servers.append(
            {
                "name": name,
                "status": status,
                "error": _display_text(runtime.error, MAX_ERROR_CHARS) if runtime is not None and runtime.error else None,
                "tools": tool_rows,
                "tools_known": len(tools) if discovered is not None and discovered.tools is not None else None,
                "prompts": prompt_rows,
                "prompts_known": len(prompts) if discovered is not None and discovered.prompts is not None else None,
            }
        )
    return servers


def _tool_payload(tool: McpToolDescriptor) -> McpInventoryTool:
    return {
        "name": _display_text(tool.tool_name, MAX_TOOL_NAME_CHARS),
        "description": _display_text(tool.description, MAX_DESCRIPTION_CHARS),
        "enabled": tool.enabled,
        "disabled_reason": _display_text(tool.disabled_reason, MAX_DISABLED_REASON_CHARS) if tool.disabled_reason else None,
    }


def _prompt_payload(prompt: McpPromptDescriptor) -> McpInventoryPrompt:
    return {
        "name": _display_text(prompt.name, MAX_TOOL_NAME_CHARS),
        "title": _display_text(prompt.title, MAX_DESCRIPTION_CHARS) if prompt.title else "",
        "description": _display_text(prompt.description, MAX_DESCRIPTION_CHARS) if prompt.description else "",
        "arguments": [_display_text(argument.name, MAX_TOOL_NAME_CHARS) for argument in prompt.arguments or ()],
    }


def _display_text(value: str, limit: int) -> str:
    cleaned = " ".join("".join(character if character.isprintable() else " " for character in value).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _render_inventory(servers: list[McpInventoryServer]) -> str:
    if not servers:
        return "No MCP servers are configured."
    lines = [f"{len(servers)} MCP server(s) configured:"]
    for server in servers:
        tools = server["tools"]
        prompts = server["prompts"]
        known_tools = server["tools_known"]
        known_prompts = server["prompts_known"]
        rendered_tools = ", ".join(str(tool["name"]) for tool in tools) if tools else "no tools" if known_tools == 0 else "tools not discovered"
        rendered_prompts = (
            ", ".join(str(prompt["name"]) for prompt in prompts) if prompts else "no prompts" if known_prompts == 0 else "prompts not discovered"
        )
        suffix = f" (+{known_tools - len(tools)} more)" if isinstance(known_tools, int) and known_tools > len(tools) else ""
        detail = f" error={server['error']}" if server["error"] else ""
        name = _display_text(str(server["name"]), MAX_SERVER_NAME_CHARS)
        lines.append(f"- {name} [{server['status']}]: {rendered_tools}{suffix}; {rendered_prompts}{detail}")
    return "\n".join(lines)
