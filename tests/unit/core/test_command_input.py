"""Prepared command inputs are read-only, bounded and revision-bound."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.sdk.commands import CommandInputSnapshot, SlashEntry
from voidcode.sdk.views import FormViewData, validate_form_submission

_SOURCE = """
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command, CommandPresentation, CommandResult, SlashEntry
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.state import JsonState

def prepare_pick(invocation, services):
    return CommandPresentation(title="Pick target", view_type="form", data={"action": "pick", "fields": [
        {"name": "target", "label": "Target", "options": [{"id": "workspace", "label": invocation.context.require_workspace().name}]}]})

def prepare_mutating(invocation, services):
    _, version = services.get_state()
    services.replace_state({"bad": True}, expected_version=version)
    raise AssertionError("read-only services permitted state mutation")

def prepare_malformed(invocation, services):
    return {"view_type": "form"}

def pick_handler(args, *, invocation, services):
    _, version = services.get_state()
    services.replace_state({"target": args["target"]}, expected_version=version)
    return CommandResult(status="ok", output=args["target"])

@command(name="plain", description="No preparation", args=JsonArguments({"type": "object"}))
def plain(args, *, invocation, services):
    return CommandResult(status="ok")

pick = command(
    name="pick", description="Pick target", entry=SlashEntry(argument="target"), prepare_input=prepare_pick,
    args=JsonArguments({"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"], "additionalProperties": False}),
)(pick_handler)
mutating = command(name="mutating", description="Invalid preparation", args=JsonArguments({"type": "object"}),
    prepare_input=prepare_mutating)(pick_handler)
wrong = command(name="wrong", description="Wrong target", args=JsonArguments({"type": "object"}),
    prepare_input=prepare_pick)(pick_handler)
malformed = command(name="malformed", description="Malformed data", args=JsonArguments({"type": "object"}),
    prepare_input=prepare_malformed)(pick_handler)

def create_plugin(config):
    return Plugin(commands=(pick, mutating, wrong, malformed, plain), state=JsonState(version=1))
"""


@pytest.fixture
def core(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "probe"
    source.mkdir()
    (source / "__init__.py").write_text(_SOURCE)
    plugins: dict[str, object] = {name: {"enabled": False} for name in bundled_sources()}
    plugins["probe"] = {"path": str(source)}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}))
    with open_core(workspace, state_dir=tmp_path / "state") as instance:
        instance.create_session("s")
        yield instance


def test_preparation_does_not_invoke_and_submission_uses_normal_command(core):
    catalog = core.command_catalog()
    descriptor = next(command for command in catalog.commands if command.name == "pick")
    assert descriptor.has_input and descriptor.entry == SlashEntry(argument="target")
    assert not next(command for command in catalog.commands if command.name == "plain").has_input
    before = core.events_after("s")
    snapshot = core.command_input("s", "pick", expected_revision=catalog.revision_id)
    assert CommandInputSnapshot.from_payload(snapshot.as_payload()) == snapshot
    assert core.events_after("s") == before
    assert core.store.plugin_state("probe", "session", "s")[0] is None
    form = FormViewData.from_payload(snapshot.presentation.data)
    options = form.fields[0].options
    assert options is not None
    assert options[0].label == "workspace"
    args = validate_form_submission(form, {"target": "workspace"})
    assert core.invoke_command("s", form.action, args, expected_revision=snapshot.revision_id).output == "workspace"
    assert core.store.plugin_state("probe", "session", "s")[0] == {"target": "workspace"}


@pytest.mark.parametrize(
    "name,match",
    [
        ("mutating", "read.only"),
        ("wrong", "different command"),
        ("malformed", "malformed"),
        ("plain", "no interactive"),
        ("missing", "no interactive"),
    ],
)
def test_invalid_preparations_fail_without_committing(core, name, match):
    before = core.events_after("s")
    with pytest.raises((ValueError, RuntimeError, PermissionError), match=match):
        core.command_input("s", name, expected_revision=core.revision_id)
    assert core.events_after("s") == before
    assert core.store.plugin_state("probe", "session", "s")[0] is None


def test_stale_preparation_is_refused_before_handler(core):
    with pytest.raises(ValueError, match="stale"):
        core.command_input("s", "pick", expected_revision="old-revision")


def test_admission_rejects_a_non_string_entry_argument(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "invalid-binding"
    source.mkdir()
    (source / "__init__.py").write_text(
        """
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command, CommandResult, SlashEntry
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.state import JsonState

@command(
    name="invalid_binding",
    description="Invalid text binding",
    args=JsonArguments({"type": "object", "properties": {"count": {"type": "integer"}}}),
    entry=SlashEntry(argument="count"),
)
def invalid_binding(args, *, invocation, services):
    return CommandResult(status="ok")


def create_plugin(config):
    return Plugin(commands=(invalid_binding,), state=JsonState(version=1))
""",
        encoding="utf-8",
    )
    plugins: dict[str, object] = {name: {"enabled": False} for name in bundled_sources()}
    plugins["invalid_binding"] = {"path": str(source)}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}))
    with pytest.raises(ValueError, match="entry argument"):
        with open_core(workspace, state_dir=tmp_path / "state"):
            raise AssertionError("invalid command binding was admitted")
