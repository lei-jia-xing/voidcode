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
from .operations import TodoOp, parse_args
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


TODO_DESCRIPTION = "Manage the runtime todo list (init, start, done, drop, block, unblock, append, edit, rm, view)."
TODO_MANUAL = (
    "- Operations: init, start, done, drop, block, unblock, append, edit, rm, view.\n"
    "- init creates the plan with list=[{phase, items}] or items (+ optional phase), never both.\n"
    "- Use exact task content (or task_id if shown) and exact phase names for targeting.\n"
    "- start requires task; done, drop, block, unblock, edit, and rm require task or phase (there is no implicit all-task op).\n"
    "- edit requires non-empty content to rewrite a task's text or rename a phase.\n"
    "- Only one task can be in_progress at once; start before implementing and mark done right after.\n"
    "- block accepts optional reason; view reads without mutating state."
)


class _TodoToolArgs(Arguments):
    op: Any = None
    list_: Any = Field(default=None, alias="list")
    task: Any = None
    phase: Any = None
    items: Any = None
    reason: Any = None
    content: Any = None


class TodoTool(PydanticTool[_TodoToolArgs]):
    args_model = _TodoToolArgs

    def argument_schema(self) -> dict[str, Any]:
        return json_wire_object(self.definition.input_schema)

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="todo",
        icon=Icon(glyph="☑"),
        description=TODO_DESCRIPTION,
        manual=TODO_MANUAL,
        input_schema={
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": [op.value for op in TodoOp]},
                "list": {
                    "anyOf": [
                        {
                            "type": "array",
                            "maxItems": limits.MAX_TODO_PHASES,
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
                        {"type": "null"},
                    ],
                    "description": "init phases ([{phase, items}]); null for other ops.",
                },
                "task": {
                    "anyOf": [
                        {"type": "string", "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES},
                        {"type": "null"},
                    ],
                    "description": "Exact task content target (required for op='start'; valid target for done/drop/block/unblock/rm).",
                },
                "phase": {
                    "anyOf": [
                        {"type": "string", "maxLength": limits.MAX_TODO_PHASE_NAME_BYTES},
                        {"type": "null"},
                    ],
                    "description": "Exact phase name for init/append or whole-phase done/drop/block/unblock/rm (not valid for start).",
                },
                "items": {
                    "anyOf": [
                        {
                            "type": "array",
                            "maxItems": limits.MAX_TODO_TASKS_PER_PHASE,
                            "items": {"type": "string", "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES},
                        },
                        {"type": "null"},
                    ],
                    "description": "Task strings for init or append; null for other ops.",
                },
                "reason": {
                    "anyOf": [
                        {"type": "string", "maxLength": limits.MAX_TODO_BLOCKER_BYTES},
                        {"type": "null"},
                    ],
                    "description": "Optional reason for op='block'; null otherwise.",
                },
                "content": {
                    "anyOf": [
                        {"type": "string", "maxLength": limits.MAX_TODO_TASK_CONTENT_BYTES},
                        {"type": "null"},
                    ],
                    "description": "Replacement task content or phase name for op='edit'; null otherwise.",
                },
            },
            "required": ["op"],
            "additionalProperties": False,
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
