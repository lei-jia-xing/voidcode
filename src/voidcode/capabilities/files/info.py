"""Manual topics available through the files plugin's info:// reader."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import get_protocol_members

from voidcode.sdk.command_help import command_usage
from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceReaderServices
from voidcode.sdk.services import PluginServices


def _home(services: ResourceReaderServices) -> str:
    lines = ["# VoidCode", "", "Read a URI directly, glob a directory, or grep a searchable scope.", ""]
    lines.extend(f"- info://{name} — {label}" for name, (label, _) in PAGES.items() if name)
    lines.extend(("", "## Available directories", ""))
    for caps in services.resource_capabilities():
        if caps.inventory_uri and caps.scheme != "info":
            lines.append(f"- {caps.inventory_uri} — {caps.detail}")
    return "\n".join(lines)


def _plugin(_services: ResourceReaderServices) -> str:
    return """# Write a plugin

Plugins run as trusted Python code. Review the source before approving activation.
Save this module as .voidcode/plugins/hello/__init__.py in the workspace.

```python
from voidcode.sdk import Plugin, TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class Hello:
    definition = ToolDefinition(
        name="hello",
        description="Return a greeting.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.READ}),
    )

    def invoke(self, call, *, context, services):
        return ToolSuccess(call.tool_name, TextOutput("Hello from the workspace."))


def create_plugin(config):
    return Plugin(tools=(Hello(),))
```

1. The workspace discovers this directory automatically. Explicit plugin configuration
   in voidcode.toml takes precedence. Keep config["providers"] private.
2. Call reload with {} if visible, or ask the user to run /reload. Writes and reload
   follow the active approval policy. Reload validates and replaces the entire generation.
3. On the next turn, read tool://hello and call hello with {}. Check for the greeting.
4. To change the tool, read the file for its current hash, edit it and reload again.
   A rejected generation leaves the prior tools available. Inspect the reported blocker.
5. To remove it, set enabled = false under [plugins.hello] in voidcode.toml and reload
   before deleting the directory. Check that tool://hello and the callable tool are gone.

Declare the actual effects of your tools. Use Plugin.resource_readers for inspectable
data and Plugin.tool_source for a changing tool catalog. See info://services for the
scoped SDK methods, info://resources for URIs and info://config for admitted plugins."""


def _services(_services: ResourceReaderServices) -> str:
    lines = ["# PluginServices", "", "Access depends on the active callback and its lease.", ""]
    for name in sorted(get_protocol_members(PluginServices)):
        member = getattr(PluginServices, name)
        if isinstance(member, property):
            declaration = name
        else:
            signature = inspect.signature(member)
            public = signature.replace(parameters=tuple(signature.parameters.values())[1:])
            declaration = name + public.format(quote_annotation_strings=False)
        lines.append(f"- {declaration}")
        if doc := inspect.getdoc(member):
            lines.append(f"  {doc.splitlines()[0]}")
    return "\n".join(lines)


def _commands(services: ResourceReaderServices) -> str:
    lines = ["# Admitted commands", ""]
    for descriptor in services.list_commands():
        usage = command_usage(descriptor) if descriptor.entry is not None else "(no slash entry)"
        description = descriptor.description.partition("\n")[0]
        lines.append(f"- {descriptor.name} (owner: {descriptor.owner}) — {usage} — {description}")
    return "\n".join(lines)


def _resources(services: ResourceReaderServices) -> str:
    lines = ["# Admitted resources", "", "Use read on a URI, glob to enumerate, and grep to search.", ""]
    for caps in services.resource_capabilities():
        operations = ["read"]
        if caps.enumerable:
            operations.append("glob")
        if caps.pattern_filter:
            operations.append("pattern")
        if caps.searchable:
            operations.append("grep")
        if caps.search_path_filter:
            operations.append("include/exclude")
        if caps.line_paging:
            operations.append("offset")
        if caps.byte_paging:
            operations.append("byte_offset")
        inventory = f" Inventory: {caps.inventory_uri}" if caps.inventory_uri else ""
        lines.append(f"- {caps.scheme}:// — {caps.detail} [{', '.join(operations)}]{inventory}")
    return "\n".join(lines)


def _config(services: ResourceReaderServices) -> str:
    summary = services.config_summary()
    lines = [
        "# Effective execution configuration (this revision)",
        "",
        f"model: {summary.model if summary.model is not None else '(none configured)'}",
        f"reasoning_effort: {summary.reasoning_effort if summary.reasoning_effort is not None else '(default)'}",
        f"approval_mode: {summary.approval_mode}",
        f"read_only: {str(summary.read_only).lower()}",
        f"max_root_children: {summary.max_root_children}",
        "",
        f"## Admitted plugins ({len(summary.plugins)})",
        "",
    ]
    lines.extend(f"- {plugin.id} ({plugin.root})" for plugin in summary.plugins)
    lines.extend(
        (
            "",
            "Values come from voidcode.toml through admission. Edit the file and reload to change them.",
            "Provider credentials and product-layer settings (sandbox, TUI) are not execution",
            "configuration and are never rendered here. Use `auth check` for credential readiness.",
        )
    )
    return "\n".join(lines)


def _runtime(services: ResourceReaderServices) -> str:
    providers = services.list_providers()
    views = services.list_views()
    queries = services.list_queries()
    hooks = services.list_hooks()
    observers = services.list_observers()
    lines = ["# Runtime introspection (active revision)", ""]

    lines.append(f"## Providers ({len(providers)})")
    lines.append("")
    if providers:
        lines.extend(f"- {name}" for name in providers)
    else:
        lines.append("- (none)")

    lines.extend(("", f"## Views ({len(views)})", ""))
    if views:
        lines.extend(f"- {entry.owner}.{entry.name}" for entry in views)
    else:
        lines.append("- (none)")

    lines.extend(("", f"## Queries ({len(queries)})", ""))
    if queries:
        lines.extend(f"- {name}" for name in queries)
    else:
        lines.append("- (none)")

    lines.extend(("", f"## Hooks ({len(hooks)})", ""))
    if hooks:
        for hook in hooks:
            lines.append(f"- {hook.owner}: {', '.join(hook.hooks)}")
    else:
        lines.append("- (none)")

    lines.extend(("", f"## Observers ({len(observers)})", ""))
    if observers:
        for obs in observers:
            lines.append(f"- {obs.owner}: {', '.join(obs.kinds)}")
    else:
        lines.append("- (none)")
    return "\n".join(lines)


def _session(services: ResourceReaderServices) -> str:
    info = services.session_info()
    overlays = services.list_overlays()
    read_only = services.session_read_only()
    visible_tools = services.list_tools()
    lines = [
        "# Active session introspection",
        "",
        f"session_id: {info.session_id}",
        f"status: {info.status}",
        f"turn: {info.turn}",
        f"read_only: {str(read_only).lower()}",
    ]
    if info.parent_session_id is not None:
        lines.append(f"parent_session_id: {info.parent_session_id}")
    lines.extend(("", f"## Active overlays / minor modes ({len(overlays)})", ""))
    if overlays:
        for ov in overlays:
            bits = [ov.tier]
            if ov.model:
                bits.append(f"model={ov.model}")
            if ov.reasoning_effort:
                bits.append(f"effort={ov.reasoning_effort}")
            lines.append(f"- {ov.owner}: {', '.join(bits)}")
    else:
        lines.append("- (none)")

    local_dir = services.session_local_dir()
    local_files: list[str] = []
    if local_dir is not None and local_dir.is_dir():
        for path in sorted(local_dir.rglob("*")):
            if not path.is_symlink() and path.is_file():
                rel = path.relative_to(local_dir).as_posix()
                local_files.append(f"local://{rel} ({path.stat().st_size} B)")
    lines.extend(("", f"## Session scratch files ({len(local_files)})", ""))
    if local_files:
        lines.extend(f"- {entry}" for entry in local_files[:50])
        if len(local_files) > 50:
            lines.append(f"- … ({len(local_files) - 50} more)")
    else:
        lines.append("- (none)")

    lines.extend(("", f"## Visible tools ({len(visible_tools)})", ""))
    lines.append(", ".join(tool.name for tool in visible_tools) if visible_tools else "(none)")
    return "\n".join(lines)


PAGES: dict[str, tuple[str, Callable[[ResourceReaderServices], str]]] = {
    "": ("Manual", _home),
    "plugin": ("Write, load, verify and disable a plugin", _plugin),
    "services": ("PluginServices methods and signatures", _services),
    "resources": ("Resource URIs, operations and paging", _resources),
    "commands": ("Available commands and usage", _commands),
    "config": ("Effective settings and admitted plugins", _config),
    "runtime": ("Admitted providers, views, queries, hooks, and observers", _runtime),
    "session": ("Current session status, active overlays, local:// files, and visible tools", _session),
}

_FILES_STATIC_ORIENTATION = (
    "Workspace & Resource Orientation:\n"
    "- Read info:// for the runtime manual (info://plugin, info://services, info://resources, info://commands, info://config, "
    "info://runtime, info://session).\n"
    "- Read tool:// for visible tools and tool://<name> for detailed manuals/schemas; grep path='tool://' searches all manuals.\n"
    "- Use local://<path> (e.g. local://plan.md, local://notes.md) for session-local scratch files — readable, writable, and editable "
    "with read/write/edit/range_edit/glob/grep (even during /plan without workspace approval).\n"
    "- glob/grep skip standard dirs (.git, node_modules, __pycache__, dist, build, target, vendor, .venv, tmp, logs); "
    "pass an explicit path or leading directory prefix to search inside one.\n"
    "- Call reload after modifying plugin source or voidcode.toml to admit a new generation."
)


def files_context(context: ToolContext, services: PluginServices) -> ContextContribution:
    """Contribute immutable workspace/resource orientation at the cached static system prefix."""
    _ = context, services
    return ContextContribution(
        content=_FILES_STATIC_ORIENTATION,
        role="system",
        cache_scope="static",
    )
