from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from tests.fixtures.fake_services import FakeServices
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult, PydanticCommand
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import PydanticTool, TextOutput, ToolCall, ToolDefinition, ToolFailure, ToolResult, ToolSuccess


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


class _CountTool(PydanticTool[_CountArgs]):
    args_model = _CountArgs
    definition = ToolDefinition(name="count", description="Count.", input_schema=_CountArgs.model_json_schema())

    def invoke_args(self, args: _CountArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        return ToolSuccess(tool_name=self.definition.name, output=TextOutput(str(args.count)))


class _CountCommand(PydanticCommand[_CountArgs]):
    args_model = _CountArgs
    definition = CommandDefinition(name="count", description="Count.")

    def invoke_args(self, args: _CountArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        return CommandResult(status="ok", output=str(args.count))


class _EvenArgs(Arguments):
    kind: Literal["even"]
    value: int


class _OddArgs(Arguments):
    kind: Literal["odd"]
    value: int


_UnionArgs = Annotated[_EvenArgs | _OddArgs, Field(discriminator="kind")]
_UNION_ADAPTER = TypeAdapter(_UnionArgs)


class _UnionTool(PydanticTool[_EvenArgs | _OddArgs]):
    args_adapter = _UNION_ADAPTER
    definition = ToolDefinition(name="union", description="Union.", input_schema={"type": "object", **_UNION_ADAPTER.json_schema()})

    def invoke_args(self, args: _EvenArgs | _OddArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        return ToolSuccess(tool_name=self.definition.name, output=TextOutput(f"{args.kind}:{args.value}"))


def test_tool_model_drives_schema_parsing_and_typed_rejection() -> None:
    tool = _CountTool()
    success = tool.invoke(ToolCall("count", {"count": 2}), context=_context(), services=FakeServices())
    assert isinstance(success, ToolSuccess)
    output = success.output
    assert isinstance(output, TextOutput)
    assert output.text == "2"
    assert json_wire_object(tool.definition.input_schema) == _CountArgs.model_json_schema()

    failure = tool.invoke(ToolCall("count", {"count": True}), context=_context(), services=FakeServices())
    assert isinstance(failure, ToolFailure)
    assert failure.diagnostics is not None
    assert failure.diagnostics.kind == "tool_input_validation"
    assert failure.diagnostics.details["reason"] == "invalid_arguments"
    assert "count" in failure.error


def test_command_model_drives_schema_parsing_and_typed_rejection() -> None:
    command = _CountCommand()
    invocation = CommandInvocation(context=_context(), name="count", arguments={"count": 2})
    success = command.invoke(invocation, FakeServices())
    assert success.status == "ok"
    assert success.output == "2"
    assert command.definition.argument_schema == {}
    assert command.argument_schema() == _CountArgs.model_json_schema()

    rejected = command.invoke(CommandInvocation(context=_context(), name="count", arguments={"count": 0}), FakeServices())
    assert rejected.status == "error"
    assert rejected.error is not None and "count" in rejected.error


def test_tool_type_adapter_supports_discriminated_unions() -> None:
    tool = _UnionTool()
    success = tool.invoke(ToolCall("union", {"kind": "even", "value": 2}), context=_context(), services=FakeServices())
    assert isinstance(success, ToolSuccess)
    output = success.output
    assert isinstance(output, TextOutput)
    assert output.text == "even:2"
    assert json_wire_object(tool.definition.input_schema) == tool.argument_schema()

    failure = tool.invoke(ToolCall("union", {"kind": "other", "value": 2}), context=_context(), services=FakeServices())
    assert isinstance(failure, ToolFailure)
    assert failure.diagnostics is not None and failure.diagnostics.kind == "tool_input_validation"
