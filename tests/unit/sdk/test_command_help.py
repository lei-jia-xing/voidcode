"""Shared command paths, usage metadata, and grouped help."""

from __future__ import annotations

from voidcode.sdk.command_help import (
    command_argument_hints,
    command_usage,
    grouped_help_entries,
    help_entries,
    public_command_parts,
    public_command_path,
)
from voidcode.sdk.commands import CommandDefinition, CommandDescriptor


def _descriptor(name: str, owner: str, description: str = "Description", **kwargs: object) -> CommandDescriptor:
    return CommandDescriptor(name=name, owner=owner, description=description, **kwargs)  # type: ignore[arg-type]


def test_public_path_and_usage_derive_from_descriptor_fields() -> None:
    descriptor = _descriptor(
        "goal.set",
        "goal",
        "Set a goal.",
        argument_schema={
            "type": "object",
            "properties": {"objective": {"type": "string"}, "token_budget": {"type": "integer"}},
            "required": ["objective"],
        },
        examples=("/goal set Ship it",),
        group="Goal",
    )
    assert public_command_path(descriptor) == "goal set"
    assert public_command_parts(descriptor) == ("goal", "set")
    assert command_argument_hints(descriptor) == ("<objective>", "[token_budget]")
    assert command_usage(descriptor) == "/goal set <objective> [token_budget]"

    spaced = _descriptor("goal.set", "goal", "Set a goal.", client_syntax="/goal   set")
    assert public_command_path(spaced) == "goal set"
    assert public_command_parts(spaced) == ("goal", "set")

    explicit = _descriptor("shell", "user_shell", usage="!<command>", client_syntax="!")
    assert public_command_parts(explicit) == ("shell",)
    assert command_usage(explicit) == "!<command>"


def test_help_entries_filter_sort_and_group() -> None:
    descriptors = (
        _descriptor("zeta", "plugin", "Z"),
        _descriptor("internal", "plugin", "Hidden", slash_visible=False),
        _descriptor("core.a", "core", "A"),
        _descriptor("beta", "core", "B"),
    )
    entries = help_entries(descriptors)
    assert [entry.name for entry in entries] == ["beta", "core", "core.a", "zeta"]
    assert [(entry.path, entry.depth, entry.derived) for entry in entries] == [
        ("beta", 1, False),
        ("core", 1, True),
        ("core a", 2, False),
        ("zeta", 1, False),
    ]
    assert [group for group, _entries in grouped_help_entries(descriptors)] == ["Core", "plugin"]


def test_help_roots_prefix_their_subcommands_and_derive_missing_namespaces() -> None:
    descriptors = (
        _descriptor("goal", "goal", "Show the goal."),
        _descriptor("goal.set", "goal", "Set the goal."),
        _descriptor("workflow.run", "workflows", "Run a workflow.", client_syntax="/workflow.run"),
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


def test_metadata_round_trips_through_the_catalog_payload() -> None:
    descriptor = _descriptor(
        "shell",
        "user_shell",
        usage="!<command>",
        examples=("!git status",),
        group="Shell",
        argument_schema={"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    )
    decoded = CommandDescriptor.from_payload(descriptor.as_payload())
    assert decoded == descriptor
    definition = CommandDefinition(
        name="shell",
        description="Run a shell command.",
        usage="!<command>",
        examples=("!true",),
        group="Shell",
    )
    assert definition.examples == ("!true",)
