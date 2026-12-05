"""The model-facing todo tool."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import Field

from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import PydanticTool, TextOutput, ToolDefinition, ToolEffect, ToolFailure, ToolResult, ToolSuccess

from . import limits
from .models import TodoPhase, TodoSummary, todo_summary
from .mutations import TodoMutationConflict, apply_and_store
from .operations import TARGET_OPS, TodoOp, parse_args
from .rendering import render_phases
from .state import phases_payload


@dataclass(frozen=True, slots=True)
class TodoResultBody:
    phases: tuple[TodoPhase, ...]
    summary: TodoSummary
    op: str
    mutated: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "phases", tuple(deepcopy(phase) for phase in self.phases))
        object.__setattr__(self, "summary", deepcopy(self.summary))

    def as_payload(self) -> dict[str, object]:
        return {
            "phases": phases_payload(self.phases),
            "summary": dict(self.summary),
            "op": self.op,
            "mutated": self.mutated,
        }


TODO_DESCRIPTION = (
    "Apply one operation to the runtime-owned todo list. The operation is one of "
    "init, start, done, drop, block, unblock, append, rm, or view. Use init with "
    "list=[{phase, items}] (or items plus optional phase) to create a plan. Use "
    "exact task content and phase names for targeting. start requires a task; "
    "done, drop, block, unblock, and rm require an explicit task or phase target "
    "(there is no implicit all-task operation). Start a task before starting "
    "implementation and mark it done immediately after finishing. Only one task can "
    "be in_progress; the runtime normalizes that invariant. block accepts an optional "
    "reason, and view never mutates state. This tool does not write workspace files."
)


class _TodoToolArgs(Arguments):
    op: Any = None
    list_: Any = Field(default=None, alias="list")
    task: Any = None
    phase: Any = None
    items: Any = None
    reason: Any = None


class TodoTool(PydanticTool[_TodoToolArgs]):
    args_model = _TodoToolArgs

    def argument_schema(self) -> dict[str, Any]:
        return json_wire_object(self.definition.input_schema)

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="todo",
        icon=Icon(glyph="☑"),
        description=TODO_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": [op.value for op in TodoOp]},
                "list": {
                    "type": "array",
                    "maxItems": limits.MAX_TODO_PHASES,
                    "description": "init phases, each with phase and non-empty items",
                    "items": {
                        "type": "object",
                        "properties": {
                            "phase": {"type": "string", "maxLength": limits.MAX_TODO_PHASE_NAME_BYTES},
                            "items": {
                                "type": "array",
                                "maxItems": limits.MAX_TODO_TASKS_PER_PHASE,
                                "items": {"type": "string", "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES},
                            },
                        },
                        "required": ["phase", "items"],
                        "additionalProperties": False,
                    },
                },
                "task": {
                    "type": "string",
                    "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES,
                    "description": "Exact task content target",
                },
                "phase": {
                    "type": "string",
                    "maxLength": limits.MAX_TODO_PHASE_NAME_BYTES,
                    "description": "Exact phase name target or append destination",
                },
                "items": {
                    "type": "array",
                    "maxItems": limits.MAX_TODO_TASKS_PER_PHASE,
                    "items": {"type": "string", "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES},
                    "description": "Task strings for init or append",
                },
                "reason": {"type": "string", "maxLength": limits.MAX_TODO_BLOCKER_BYTES, "description": "Optional reason for block"},
            },
            "required": ["op"],
            "additionalProperties": False,
            "allOf": [
                {
                    "if": {"properties": {"op": {"const": TodoOp.START.value}}, "required": ["op"]},
                    "then": {"required": ["task"]},
                },
                {
                    "if": {
                        "properties": {"op": {"enum": sorted(op.value for op in TARGET_OPS if op is not TodoOp.START)}},
                        "required": ["op"],
                    },
                    "then": {"anyOf": [{"required": ["task"]}, {"required": ["phase"]}]},
                },
            ],
        },
        effects=frozenset({ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(
        self,
        args: _TodoToolArgs,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        context.require_session_id()
        try:
            parsed = parse_args(args.model_dump(by_alias=True))
            change = apply_and_store(parsed, services)
        except ValueError as exc:
            message = str(exc)
            return ToolFailure(tool_name=self.definition.name, error=message, output=TextOutput(text=message))
        if isinstance(change, TodoMutationConflict):
            message = change.message
            return ToolFailure(tool_name=self.definition.name, error=message, output=TextOutput(text=message))

        phases = list(change.state.phases)
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(render_phases(phases, parsed.op, original=change.original, format="tool")),
            body=TodoResultBody(
                phases=tuple(phases),
                summary=todo_summary(phases),
                op=parsed.op,
                mutated=change.mutated,
            ),
        )
