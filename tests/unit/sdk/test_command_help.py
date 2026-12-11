"""Public command entry projections and strict catalog DTO decoding."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from voidcode.sdk.command_help import (
    command_argument_hints,
    command_detail_lines,
    command_label,
    command_usage,
    grouped_help_entries,
    help_entries,
    public_command_parts,
)
from voidcode.sdk.commands import CommandCatalog, CommandDefinition, CommandDescriptor, PrefixEntry, SlashEntry
from voidcode.sdk.tools import ToolEffect

_DEFAULT_ARGUMENT_SCHEMA: Mapping[str, object] = {}
_DEFAULT_ENTRY: SlashEntry | PrefixEntry | None = SlashEntry()


def _descriptor(
    name: str,
    owner: str,
    description: str = "Description",
    *,
    argument_schema: Mapping[str, object] = _DEFAULT_ARGUMENT_SCHEMA,
    entry: SlashEntry | PrefixEntry | None = _DEFAULT_ENTRY,
) -> CommandDescriptor:
    return CommandDescriptor(
        name=name,
        owner=owner,
        description=description,
        argument_schema=argument_schema,
        entry=entry,
    )


def test_public_path_and_usage_derive_from_entry_fields() -> None:
    descriptor = _descriptor(
        "goal.set",
        "goal",
        "Set a goal.",
        argument_schema={
            "type": "object",
            "properties": {"objective": {"type": "string"}, "token_budget": {"type": "integer"}},
            "required": ["objective"],
        },
    )
    assert public_command_parts(descriptor) == ("goal", "set")
    assert command_label(descriptor) == "/goal set"
    assert command_argument_hints(descriptor) == ("<objective>", "[token_budget]")
    assert command_usage(descriptor) == "/goal set <objective> [token_budget]"

    explicit = _descriptor("friendly", "goal", "Set a goal.", entry=SlashEntry(path=("goal", "set")))
    assert public_command_parts(explicit) == ("goal", "set")
    assert command_label(explicit) == "/goal set"


def test_text_bindings_respect_schema_requiredness_and_entry_hints() -> None:
    optional = _descriptor(
        "providers.models",
        "providers",
        "List models.",
        argument_schema={"type": "object", "properties": {"provider": {"type": "string"}}},
        entry=SlashEntry(path=("providers", "models"), argument="provider"),
    )
    assert command_argument_hints(optional) == ("[provider]",)
    assert command_usage(optional) == "/providers models [provider]"

    required = _descriptor(
        "run",
        "core",
        "Run a prompt.",
        argument_schema={"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ("prompt",)},
        entry=SlashEntry(argument="prompt"),
    )
    assert command_usage(required) == "/run <prompt>"
    hinted = _descriptor("review", "review", "Review.", entry=SlashEntry(hint="<target> [focus]"))
    hidden = _descriptor("status", "core", "Status.", entry=SlashEntry(hint=""))
    assert command_usage(hinted) == "/review <target> [focus]"
    assert command_usage(hidden) == "/status"

    prefixed = _descriptor(
        "shell",
        "user_shell",
        "Run a shell command.",
        entry=PrefixEntry(prefix="!", argument="command", label="Shell command", dialect="posix"),
    )
    assert public_command_parts(prefixed) is None
    assert command_label(prefixed) == "Shell command"
    assert command_usage(prefixed) == "!<command>"

    internal = _descriptor("internal", "plugin", "Internal helper.", entry=None)
    assert public_command_parts(internal) is None
    assert command_label(internal) == "Internal helper."
    assert command_usage(internal) == "Internal helper."


def test_help_entries_filter_hidden_routes_and_group_by_owner() -> None:
    descriptors = (
        _descriptor("zeta", "plugin", "Z"),
        _descriptor("internal", "plugin", "Hidden", entry=None),
        _descriptor("core.a", "core", "A"),
        _descriptor("beta", "core", "B"),
        _descriptor("shell", "user_shell", "Shell", entry=PrefixEntry("!", "command", "Shell command")),
    )
    entries = help_entries(descriptors)
    assert [entry.name for entry in entries] == ["beta", "core", "core.a", "zeta", "shell"]
    assert [(entry.path, entry.depth, entry.derived) for entry in entries[:4]] == [
        ("beta", 1, False),
        ("core", 1, True),
        ("core a", 2, False),
        ("zeta", 1, False),
    ]
    assert entries[-1].usage == "!<command>"
    assert [group for group, _entries in grouped_help_entries(descriptors)] == ["Core", "plugin", "user shell"]


def test_help_roots_prefix_their_subcommands_and_derive_missing_namespaces() -> None:
    descriptors = (
        _descriptor("goal", "goal", "Show the goal."),
        _descriptor("goal.set", "goal", "Set the goal."),
        _descriptor("workflow-command", "workflows", "Run a workflow.", entry=SlashEntry(path=("workflow", "run"))),
        _descriptor("core.reload", "core", "Reload."),
    )
    entries = help_entries(descriptors)
    assert [(entry.path, entry.depth, entry.derived) for entry in entries] == [
        ("core", 1, True),
        ("core reload", 2, False),
        ("goal", 1, False),
        ("goal set", 2, False),
        ("workflow", 1, True),
        ("workflow run", 2, False),
    ]
    assert entries[0].description == "Subcommands: reload"
    assert entries[4].description == "Subcommands: run"


def test_entry_dto_round_trip_rejects_obsolete_and_malformed_wire_fields() -> None:
    descriptor = _descriptor(
        "shell",
        "user_shell",
        "Run a shell command.",
        argument_schema={"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        entry=PrefixEntry(prefix="!", argument="command", label="Shell command", dialect="posix"),
    )
    assert CommandDescriptor.from_payload(descriptor.as_payload()) == descriptor
    catalog = CommandCatalog(revision_id="rev-1", commands=(descriptor,))
    assert CommandCatalog.from_payload(catalog.as_payload()) == catalog

    obsolete = descriptor.as_payload()
    obsolete["client_syntax"] = "!"
    with pytest.raises(ValueError):
        CommandDescriptor.from_payload(obsolete)

    malformed = descriptor.as_payload()
    malformed["entry"] = {"kind": "slash", "path": ["bad\npath"], "argument": None, "hint": None}
    with pytest.raises(ValueError):
        CommandDescriptor.from_payload(malformed)

    missing_kind = descriptor.as_payload()
    missing_kind["entry"] = {"prefix": "!", "argument": "command", "label": "Shell command"}
    with pytest.raises(ValueError, match="requires a kind"):
        CommandDescriptor.from_payload(missing_kind)

    missing_entry = descriptor.as_payload()
    del missing_entry["entry"]
    with pytest.raises(ValueError, match="requires entry"):
        CommandDescriptor.from_payload(missing_entry)
    with pytest.raises(ValueError, match="requires entry"):
        CommandCatalog.from_payload({"revision_id": "rev-1", "commands": [missing_entry]})


@pytest.mark.parametrize(
    "make_entry",
    (
        lambda: PrefixEntry(prefix=" ", argument="command", label="Shell command"),
        lambda: PrefixEntry(prefix="/", argument="command", label="Shell command"),
        lambda: PrefixEntry(prefix="@", argument="command", label="Shell command"),
        lambda: PrefixEntry(prefix="a", argument="command", label="Shell command"),
        lambda: PrefixEntry(prefix="!", argument=None, label="Shell command"),  # ty: ignore[invalid-argument-type]
        lambda: PrefixEntry(prefix="!", argument="command", label="Shell\ncommand"),
        lambda: SlashEntry(path=("bad\npath",)),
        lambda: SlashEntry(path=("bad path",)),
        lambda: SlashEntry(argument="bad name"),
        lambda: SlashEntry(hint="bad\nhint"),
    ),
)
def test_entry_declarations_reject_malformed_text(make_entry) -> None:
    with pytest.raises(ValueError):
        make_entry()


def test_command_definition_uses_entry_instead_of_help_metadata() -> None:
    entry = PrefixEntry(prefix="!", argument="command", label="Shell command")
    definition = CommandDefinition(name="shell", description="Run a shell command.", entry=entry)
    assert definition.entry == entry


def test_command_detail_lines_project_descriptor_facts() -> None:
    descriptor = _descriptor(
        "goal.set",
        "goal",
        "Set a goal.",
        argument_schema={
            "type": "object",
            "properties": {"objective": {"type": "string"}, "token_budget": {"type": "integer"}},
            "required": ["objective"],
        },
    )
    lines = command_detail_lines(descriptor)
    assert lines[0] == "goal.set"
    assert "  owner: goal" in lines
    assert "  invocation: /goal set <objective> [token_budget]" in lines
    assert "  arguments: <objective> [token_budget]" in lines
    assert "  busy gate: runs alongside a turn" in lines

    bare = CommandDescriptor(
        name="help",
        owner="core",
        description="Show commands.",
        entry=None,
        effects=(ToolEffect.READ,),
        busy_gate=True,
        default_shortcut="ctrl+o",
    )
    bare_lines = command_detail_lines(bare)
    assert "  invocation: canonical id `help` only (no slash entry)" in bare_lines
    assert "  effects: read" in bare_lines
    assert "  busy gate: requires an idle session" in bare_lines
    assert "  shortcut: ctrl+o" in bare_lines
    assert "  arguments: (none)" in bare_lines
