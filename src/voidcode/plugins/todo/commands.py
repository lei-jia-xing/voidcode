"""Todo slash commands and their interactive inputs."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import ConfigDict, Field

from voidcode.sdk.arguments import Arguments, NoArguments
from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandPresentation, CommandResult, PydanticCommand
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect

from . import limits, text
from .identity import TASK_ID_PATTERN
from .mutations import TodoMutationConflict, apply_and_store, clear_and_store
from .operations import TodoOp, _target_tasks, _TodoArgs
from .presentation import (
    duplicate_contents,
    paged_phase_payload,
    picker_label,
    task_from_id,
    task_operations,
    todo_presentation,
)
from .rendering import render_phases
from .state import _store, todo_event_payload


class _TodoStatusArgs(Arguments):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=10)


class TodoStatusCommand(PydanticCommand[_TodoStatusArgs]):
    args_model = _TodoStatusArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="todo",
        description="Show the current todo list.",
        effects=frozenset({ToolEffect.READ}),
        busy_gate=False,
    )

    def invoke_args(self, args: _TodoStatusArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        offset, limit = args.offset, args.limit
        state, _ = _store(services).load()
        if offset > state.summary["total"]:
            return CommandResult(status="error", error="Todo offset is beyond the end of the list")
        return CommandResult(
            status="ok",
            output=text.bounded_command_output(render_phases(state.phases, format="table")),
            data={
                "phases": paged_phase_payload(state, offset=offset, limit=limit),
                "summary": dict(state.summary),
                "revision": state.revision,
            },
            presentation=todo_presentation(state, offset=offset, limit=limit),
        )


class _TodoEditArgs(Arguments):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        json_schema_extra={"oneOf": [{"required": ["task"]}, {"required": ["task_id"]}]},
    )

    task: str | None = Field(default=None, min_length=1, max_length=limits.MAX_TODO_TASK_CONTENT_BYTES)
    task_id: str | None = Field(default=None, pattern=TASK_ID_PATTERN.pattern)


class TodoEditCommand(PydanticCommand[_TodoEditArgs]):
    args_model = _TodoEditArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="todo.edit",
        description="Choose a task operation without changing the todo list.",
        entry=None,
        effects=frozenset({ToolEffect.READ}),
    )

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = invocation
        state, _ = _store(services).load()
        tasks = [task for phase in state.phases for task in phase["tasks"]]
        if not tasks:
            return todo_presentation(state)
        duplicates = duplicate_contents(state)
        options = [{"id": task["id"], "label": picker_label(task, duplicates)} for task in tasks[:100]]
        return CommandPresentation(
            title="Choose todo task",
            view_type="form",
            data={
                "action": self.definition.name,
                "fields": [
                    {
                        "name": "task_id",
                        "label": f"Task ({min(len(tasks), 100)} of {len(tasks)})",
                        "options": options,
                    }
                ],
            },
        )

    def invoke_args(self, args: _TodoEditArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        try:
            state, _ = _store(services).load()
            if "task_id" in args.model_fields_set:
                task = task_from_id(state, args.task_id)
            else:
                raw = args.task
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError("todo.edit requires a task name")
                task = _target_tasks(list(state.phases), task=raw.strip(), phase=None)[0]
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        return CommandResult(
            status="ok",
            output=text.bounded_command_output(f"{task['content']} [{task['status']}]"),
            presentation=CommandPresentation(
                title=f"Edit task: {text.display_text(task['content'], 120)} [{task['status']}]",
                view_type="form",
                data={
                    "action": "todo.update",
                    "arguments": {"task_id": task["id"], "expected_revision": state.revision},
                    "initial_values": {"content": task["content"], "op": TodoOp.EDIT.value},
                    "fields": [
                        {"name": "content", "label": "Task text", "field_type": "multiline"},
                        {"name": "op", "label": "Operation", "options": task_operations(task)},
                        {"name": "reason", "label": "Block reason (optional)", "field_type": "multiline", "required": False},
                    ],
                },
            ),
        )


class _TodoUpdateArgs(Arguments):
    task_id: str = Field(pattern=TASK_ID_PATTERN.pattern)
    op: Literal["edit", "start", "done", "drop", "block", "unblock", "rm"]
    content: str | None = Field(default=None, max_length=limits.MAX_TODO_TASK_CONTENT_BYTES)
    reason: str | None = Field(default=None, max_length=limits.MAX_TODO_BLOCKER_BYTES)
    expected_revision: int = Field(ge=0)


class _TodoAddArgs(Arguments):
    phase: str = Field(min_length=1, max_length=limits.MAX_TODO_PHASE_NAME_BYTES)
    items: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)


class TodoUpdateCommand(PydanticCommand[_TodoUpdateArgs]):
    args_model = _TodoUpdateArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="todo.update",
        entry=None,
        description="Apply a selected todo operation under its displayed list revision.",
        effects=frozenset({ToolEffect.SESSION}),
    )

    def invoke_args(self, args: _TodoUpdateArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        parsed = _TodoArgs(op=TodoOp(args.op), task_id=args.task_id, content=args.content, reason=args.reason)
        try:
            change = apply_and_store(parsed, services, expected_revision=args.expected_revision, edited_task_text=args.content)
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        if isinstance(change, TodoMutationConflict):
            return CommandResult(status="error", error=change.message)
        return CommandResult(
            status="ok",
            output=text.bounded_command_output(render_phases(list(change.state.phases), parsed.op, original=change.original, format="tool")),
            data={"revision": change.state.revision, "mutated": change.mutated},
            presentation=todo_presentation(change.state),
        )


class TodoAddCommand(PydanticCommand[_TodoAddArgs]):
    args_model = _TodoAddArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="todo.add",
        description="Add tasks to a phase, one task per line.",
        entry=None,
        effects=frozenset({ToolEffect.SESSION}),
    )

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = invocation
        state, _ = _store(services).load()
        return CommandPresentation(
            title="Add todo tasks",
            view_type="form",
            data={
                "action": self.definition.name,
                "arguments": {"expected_revision": state.revision},
                "initial_values": {"phase": state.phases[-1]["name"] if state.phases else "Tasks"},
                "fields": [{"name": "phase", "label": "Phase"}, {"name": "items", "label": "Tasks (one per line)", "field_type": "multiline"}],
            },
        )

    def invoke_args(self, args: _TodoAddArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        phase, items, revision = args.phase, args.items, args.expected_revision
        try:
            change = apply_and_store(
                _TodoArgs(op=TodoOp.APPEND, phase=phase, items=tuple(line for line in items.splitlines() if line.strip())),
                services,
                expected_revision=revision,
            )
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        if isinstance(change, TodoMutationConflict):
            return CommandResult(status="error", error=change.message)
        return CommandResult(
            status="ok",
            output=text.bounded_command_output(
                render_phases(list(change.state.phases), TodoOp.APPEND.value, original=change.original, format="tool")
            ),
            data={"revision": change.state.revision, "mutated": change.mutated},
            presentation=todo_presentation(change.state),
        )


class TodoClearCommand(PydanticCommand[NoArguments]):
    args_model = NoArguments

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="todo.clear",
        description="Clear the todo list.",
        entry=None,
        effects=frozenset({ToolEffect.SESSION}),
        # Deliberate: clear is an explicit user reset and must remain available while
        # a run is busy. The list CAS is retried and owner-scoped queue cancellation
        # makes it safe against observer bookkeeping churn.
        busy_gate=False,
    )

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = (args, invocation)
        try:
            change = clear_and_store(services)
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        if isinstance(change, TodoMutationConflict):
            return CommandResult(status="error", error=change.message)
        if not change.mutated:
            services.cancel_continuations()
            return CommandResult(status="ok", output="No todo list to clear.", data={"cleared": False}, presentation=todo_presentation(change.state))
        services.cancel_continuations()
        services.stage_event("todo_cleared", todo_event_payload(phases=(), revision=change.state.revision))
        return CommandResult(status="ok", output="Todo list cleared.", data={"cleared": True}, presentation=todo_presentation(change.state))
