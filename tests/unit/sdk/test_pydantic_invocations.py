from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import Field, JsonValue, TypeAdapter

from tests.fixtures.fake_services import FakeServices
from voidcode.core.plugins import EffectiveTool
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import CommandInvocation, CommandResult, command
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolResult, ToolSuccess, tool


class _CountArgs(Arguments):
    count: int = Field(ge=1, le=3)


def _context() -> ToolContext:
    return ToolContext(
        workspace=Path("/workspace"),
        session_id="session",
        run_id="run",
        invocation_id="invocation",
        revision_id="revision",
        actor="model",
    )


@tool(name="count", description="Count.", args=_CountArgs)
def count_tool(args: _CountArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
    return ToolSuccess(tool_name=count_tool.definition.name, output=TextOutput(str(args.count)))


@command(name="count", description="Count.", args=_CountArgs)
def count_command(args: _CountArgs, *, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
    return CommandResult(status="ok", output=str(args.count))


class _EvenArgs(Arguments):
    kind: Literal["even"]
    value: int


class _OddArgs(Arguments):
    kind: Literal["odd"]
    value: int


_UnionArgs = Annotated[_EvenArgs | _OddArgs, Field(discriminator="kind")]
_UNION_ADAPTER = TypeAdapter(_UnionArgs)


@tool(name="union", description="Union.", args=_UNION_ADAPTER)
def union_tool(args: _EvenArgs | _OddArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
    return ToolSuccess(tool_name=union_tool.definition.name, output=TextOutput(f"{args.kind}:{args.value}"))


def test_tool_model_drives_schema_parsing_and_typed_rejection() -> None:
    registered = count_tool
    success = registered.invoke(ToolCall("count", {"count": 2}), context=_context(), services=FakeServices())
    assert isinstance(success, ToolSuccess)
    output = success.output
    assert isinstance(output, TextOutput)
    assert output.text == "2"
    assert json_wire_object(registered.definition.input_schema) == _CountArgs.model_json_schema()

    failure = registered.invoke(ToolCall("count", {"count": True}), context=_context(), services=FakeServices())
    assert isinstance(failure, ToolFailure)
    assert failure.diagnostics is not None
    assert failure.diagnostics.kind == "tool_input_validation"
    assert failure.diagnostics.details["reason"] == "invalid_arguments"
    assert "count" in failure.error


def test_inferred_schema_is_reused_without_sharing_mutable_data() -> None:
    calls = 0

    def describe_count(schema: dict[str, JsonValue]) -> None:
        nonlocal calls
        calls += 1
        schema["description"] = "Number of items"

    class DescribedArgs(_CountArgs):
        count: int = Field(ge=1, le=3, json_schema_extra=describe_count)

    @tool(name="described", description="Count items.", args=DescribedArgs)
    def described(args: DescribedArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        return ToolSuccess("described", TextOutput(str(args.count)))

    schema = json_wire_object(described.definition.input_schema)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    count = properties["count"]
    assert isinstance(count, dict)
    count["description"] = "Changed by caller"
    EffectiveTool(described.definition, described, "fixture", "described")
    fresh_properties = json_wire_object(described.definition.input_schema)["properties"]
    assert isinstance(fresh_properties, dict)
    fresh_count = fresh_properties["count"]
    assert isinstance(fresh_count, dict)
    assert fresh_count["description"] == "Number of items"
    assert calls == 1


def test_registered_schema_cannot_diverge_from_the_argument_contract() -> None:
    wrong = replace(count_tool.definition, input_schema={"type": "object"})
    with pytest.raises(ValueError, match="must match its registered argument contract"):
        replace(count_tool, definition=wrong)
    with pytest.raises(ValueError, match="does not match its registered definition"):
        EffectiveTool(wrong, count_tool, "fixture", "inferred")
    with pytest.raises(FrozenInstanceError):
        count_tool.definition = wrong  # ty: ignore[invalid-assignment]

    wrong_command = replace(count_command.definition, argument_schema={"type": "object"})
    with pytest.raises(ValueError, match="must match its registered argument contract"):
        replace(count_command, definition=wrong_command)


def test_command_model_drives_schema_parsing_and_typed_rejection() -> None:
    registered = count_command
    invocation = CommandInvocation(context=_context(), name="count", arguments={"count": 2})
    success = registered.invoke(invocation, FakeServices())
    assert success.status == "ok"
    assert success.output == "2"
    assert json_wire_object(registered.definition.argument_schema) == _CountArgs.model_json_schema()

    rejected = registered.invoke(CommandInvocation(context=_context(), name="count", arguments={"count": 0}), FakeServices())
    assert rejected.status == "error"
    assert rejected.error is not None and "count" in rejected.error


def test_tool_type_adapter_supports_discriminated_unions() -> None:
    registered = union_tool
    success = registered.invoke(ToolCall("union", {"kind": "even", "value": 2}), context=_context(), services=FakeServices())
    assert isinstance(success, ToolSuccess)
    output = success.output
    assert isinstance(output, TextOutput)
    assert output.text == "even:2"
    assert json_wire_object(registered.definition.input_schema) == {"type": "object", **_UNION_ADAPTER.json_schema()}

    failure = registered.invoke(ToolCall("union", {"kind": "other", "value": 2}), context=_context(), services=FakeServices())
    assert isinstance(failure, ToolFailure)
    assert failure.diagnostics is not None and failure.diagnostics.kind == "tool_input_validation"
