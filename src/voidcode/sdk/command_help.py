"""Pure command-catalog projections shared by every help surface.

Catalog metadata is the only authority for command labels and usage.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .commands import CommandDescriptor, PrefixEntry, SlashEntry

__all__ = [
    "CommandHelpEntry",
    "command_argument_hints",
    "command_detail_lines",
    "command_label",
    "command_usage",
    "grouped_help_entries",
    "help_entries",
    "public_command_parts",
]


@dataclass(frozen=True, slots=True)
class CommandHelpEntry:
    """One visible catalog command with its derived help presentation."""

    name: str
    group: str
    path: str
    usage: str
    description: str
    root: str = ""
    depth: int = 1
    derived: bool = False


def public_command_parts(descriptor: CommandDescriptor) -> tuple[str, ...] | None:
    """Slash path tokens, or ``None`` when the command has no slash entry."""
    entry = descriptor.entry
    if not isinstance(entry, SlashEntry):
        return None
    parts = entry.path or tuple(descriptor.name.replace(".", " ").split())
    return parts or None


def command_label(descriptor: CommandDescriptor) -> str:
    """Visible label: slash spelling, semantic prefix label, or description."""
    entry = descriptor.entry
    if isinstance(entry, SlashEntry):
        parts = public_command_parts(descriptor)
        return "/" + " ".join(parts) if parts is not None else descriptor.description
    if isinstance(entry, PrefixEntry):
        return entry.label
    return descriptor.description


def command_argument_hints(descriptor: CommandDescriptor) -> tuple[str, ...]:
    """Schema argument names, unless the entry defines one natural-text argument."""
    entry = descriptor.entry
    if not isinstance(entry, SlashEntry):
        return ()
    properties = descriptor.argument_schema.get("properties")
    if not isinstance(properties, Mapping):
        properties = {}
    raw_required = descriptor.argument_schema.get("required")
    required = {name for name in raw_required if isinstance(name, str)} if isinstance(raw_required, (list, tuple, set, frozenset)) else set()
    if entry.argument is not None:
        return (f"<{entry.argument}>" if entry.argument in required else f"[{entry.argument}]",)
    return tuple(f"<{name}>" if name in required else f"[{name}]" for name in properties if isinstance(name, str) and name)


def command_usage(descriptor: CommandDescriptor) -> str:
    """Render the public invocation form, including its declared trailing argument."""
    entry = descriptor.entry
    if entry is None:
        return descriptor.description
    if isinstance(entry, PrefixEntry):
        return f"{entry.prefix}<{entry.argument}>"

    parts = public_command_parts(descriptor)
    if parts is None:
        return descriptor.description
    usage = "/" + " ".join(parts)
    if entry.hint is not None:
        return f"{usage} {entry.hint}" if entry.hint else usage
    hints = command_argument_hints(descriptor)
    if hints:
        return f"{usage} {' '.join(hints)}"
    if descriptor.has_input or (descriptor.argument_schema and not isinstance(descriptor.argument_schema.get("properties"), Mapping)):
        return f"{usage} …"
    return usage


def command_detail_lines(descriptor: CommandDescriptor) -> tuple[str, ...]:
    """Where-is detail for one command: every catalog fact projected in one place."""
    properties = descriptor.argument_schema.get("properties")
    property_names = tuple(name for name in properties if isinstance(name, str) and name) if isinstance(properties, Mapping) else ()
    raw_required = descriptor.argument_schema.get("required")
    required = {name for name in raw_required if isinstance(name, str)} if isinstance(raw_required, (list, tuple, set, frozenset)) else set()
    arguments = " ".join(f"<{name}>" if name in required else f"[{name}]" for name in property_names) or "(none)"
    effects = ", ".join(sorted(effect.value for effect in descriptor.effects)) or "(none)"
    if descriptor.entry is None:
        invocation = f"canonical id `{descriptor.name}` only (no slash entry)"
    else:
        invocation = command_usage(descriptor)
    return (
        descriptor.name,
        f"  {descriptor.description}",
        f"  owner: {descriptor.owner}",
        f"  invocation: {invocation}",
        f"  effects: {effects}",
        f"  busy gate: {'requires an idle session' if descriptor.busy_gate else 'runs alongside a turn'}",
        f"  shortcut: {descriptor.default_shortcut or '(none)'}",
        f"  input form: {'yes' if descriptor.has_input else 'no'}",
        f"  arguments: {arguments}",
    )


def _help_group(descriptor: CommandDescriptor) -> str:
    owner = descriptor.owner.strip()
    if owner == "core":
        return "Core"
    return owner.replace("_", " ") or "Other"


def _visible_entry(descriptor: CommandDescriptor) -> CommandHelpEntry:
    parts = public_command_parts(descriptor)
    if parts is None:
        entry = descriptor.entry
        path = entry.label if isinstance(entry, PrefixEntry) else descriptor.description
        root, depth = path, 1
    else:
        path = " ".join(parts)
        root, depth = parts[0], len(parts)
    return CommandHelpEntry(
        name=descriptor.name,
        group=_help_group(descriptor),
        path=path,
        usage=command_usage(descriptor),
        description=descriptor.description,
        root=root,
        depth=depth,
    )


def _derived_namespace_entries(entries: list[CommandHelpEntry]) -> list[CommandHelpEntry]:
    """Add headings for slash roots that have children but no executable root."""
    slash_entries = [entry for entry in entries if entry.usage.startswith("/")]
    executable = {(entry.group, entry.path) for entry in slash_entries if entry.depth == 1}
    by_root: dict[tuple[str, str], list[CommandHelpEntry]] = {}
    for entry in slash_entries:
        by_root.setdefault((entry.group, entry.root), []).append(entry)

    derived: list[CommandHelpEntry] = []
    for (group, root), members in by_root.items():
        if (group, root) in executable:
            continue
        children = sorted({entry.path.split()[1] for entry in members if entry.depth > 1})
        if not children:
            continue
        derived.append(
            CommandHelpEntry(
                name=root,
                group=group,
                path=root,
                usage=f"/{root}",
                description=f"Subcommands: {', '.join(children)}",
                root=root,
                depth=1,
                derived=True,
            )
        )
    return derived


def help_entries(descriptors: Sequence[CommandDescriptor]) -> tuple[CommandHelpEntry, ...]:
    """Visible command entries grouped by owner and ordered by public path."""
    entries = [_visible_entry(descriptor) for descriptor in descriptors if descriptor.entry is not None]
    entries.extend(_derived_namespace_entries(entries))
    return tuple(
        sorted(
            entries,
            key=lambda entry: (entry.group != "Core", entry.group.casefold(), entry.root.casefold(), entry.depth, entry.path.casefold()),
        )
    )


def grouped_help_entries(descriptors: Sequence[CommandDescriptor]) -> tuple[tuple[str, tuple[CommandHelpEntry, ...]], ...]:
    """``help_entries`` folded into consecutive ``(group, entries)`` pairs."""
    groups: list[tuple[str, list[CommandHelpEntry]]] = []
    for entry in help_entries(descriptors):
        if groups and groups[-1][0] == entry.group:
            groups[-1][1].append(entry)
        else:
            groups.append((entry.group, [entry]))
    return tuple((group, tuple(entries)) for group, entries in groups)
