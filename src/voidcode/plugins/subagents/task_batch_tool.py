"""The parallel batch delegation ``task_batch`` tool."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from voidcode.capabilities.agent_queries import AgentDefinition
from voidcode.capabilities.prompts import load_prompt
from voidcode.capabilities.worktrees import WorktreeRecord
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import ChildOutcome, ChildSpawnIncomplete, ChildWaitCycleError, PluginServices
from voidcode.sdk.tools import (
    PydanticTool,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from .args import BatchArgsModel, _BatchItem, _merge_batch_prompt, _model_args
from .bodies import BatchBody, _batch_body, _BatchChild, _failure, _stopped_failure
from .child import _is_reportable_current, _parent_stopped, _spawn_child
from .constants import _BATCH_OPERATIONS, MAX_BATCH_SIZE
from .notices import _acknowledge, stage_batch_spawned
from .output import _resource_caller
from .profiles.resolution import _load_registry, _resolve_subagent
from .rendering import _batch_text, _group_text, _pending_entries, _render_outcomes
from .state import ChildRecord, DelegationState, _store, _with_children
from .worktrees import (
    _bind_or_cleanup,
    _cleanup_failed_worktree,
    _create_isolated_worktree,
    _settle_child_worktree,
    _worktree_changes,
)

TASK_BATCH_DESCRIPTION = load_prompt(__package__, "prompts/task_batch_tool.md")


class TaskBatchTool(PydanticTool[BatchArgsModel]):
    args_model = BatchArgsModel

    def __init__(self, agent_dirs: tuple[Path, ...] = ()) -> None:
        self._agent_dirs = agent_dirs

    def argument_schema(self) -> dict[str, object]:
        return json_wire_object(self.definition.input_schema)

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="task_batch",
        icon=Icon(glyph="⧉"),
        description=TASK_BATCH_DESCRIPTION,
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_SIZE,
                    "description": "Independent child requests; all children start in the background under one fresh group.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "prompt": {"type": "string", "minLength": 1, "description": "Full delegated task prompt for this child session."},
                            "label": {"type": "string", "description": "Optional short delegation label."},
                            "subagent_type": {
                                "type": "string",
                                "minLength": 1,
                                "description": (
                                    "Optional child profile id (builtin or workspace custom); this child runs that "
                                    "profile's prompt text, tools, and read-only stance. Unknown ids fail that item."
                                ),
                            },
                            "tool_allowlist": {
                                "type": "array",
                                "minItems": 1,
                                "items": {"type": "string", "minLength": 1},
                                "description": "Optional tool names this child may use; never wider than your own scope.",
                            },
                            "max_steps": {
                                "type": "integer",
                                "minimum": 1,
                                "description": ("Optional provider-turn cap for this item's initial run; it is not a child-session lifetime cap."),
                            },
                            "result_schema": {
                                "type": "object",
                                "description": (
                                    "Optional JSON Schema (one JSON object) this child's final result must match; "
                                    "reads report validated data or a parse_error — never a guess."
                                ),
                            },
                            "isolate": {
                                "type": "boolean",
                                "default": False,
                                "description": (
                                    "true runs this child in an isolated temporary git worktree outside the workspace "
                                    "and merges clean changes back on completion."
                                ),
                            },
                        },
                        "required": ["prompt"],
                    },
                },
                "operation": {
                    "type": "string",
                    "enum": list(_BATCH_OPERATIONS),
                    "description": "output reads a group this session started instead of spawning one.",
                },
                "parallel_group_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Group id returned by an earlier task_batch call.",
                },
                "context": {
                    "type": "string",
                    "description": (
                        "Optional shared background for a spawn, merged into every item prompt under "
                        "fixed labels; absent or blank leaves item prompts unchanged."
                    ),
                },
            },
            "required": [],
        },
        effects=frozenset({ToolEffect.READ, ToolEffect.SPAWN, ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke(self, call: ToolCall, *, context: ToolContext, services: PluginServices) -> ToolResult:
        context.require_session_id()
        try:
            args = _model_args(BatchArgsModel, call.arguments)
            state, version = _store(services).load()
        except ValueError as exc:
            return _failure(self.definition.name, str(exc))
        if args.operation is not None:
            return self._group_output(args.parallel_group_id or "", state, context, services)
        return self._spawn_group(args.tasks, state, version, context, services, shared_context=args.context)

    def invoke_args(self, args: BatchArgsModel, *, context: ToolContext, services: PluginServices) -> ToolResult:
        return self.invoke(
            ToolCall(tool_name=self.definition.name, arguments=args.model_dump(by_alias=True, exclude_unset=True)),
            context=context,
            services=services,
        )

    def _spawn_group(
        self,
        items: Sequence[_BatchItem],
        state: DelegationState,
        version: int,
        context: ToolContext,
        services: PluginServices,
        *,
        shared_context: str | None = None,
    ) -> ToolResult:
        group_id = uuid4().hex
        created: list[_BatchChild] = []
        failed: list[tuple[int, str]] = []
        if _parent_stopped(context):
            failed = [(index, "not started: the parent task was cancelled") for index in range(len(items))]
            message = f"task_batch did not start: the parent task was cancelled before spawning in group {group_id}."
            return _stopped_failure(self.definition.name, message, body=_batch_body(group_id, created, failed))
        resolved: tuple[AgentDefinition | None, ...]
        if any(item.subagent_type is not None for item in items):
            try:
                registry = _load_registry(context, self._agent_dirs)
                resolved = tuple(
                    _resolve_subagent(registry, item.subagent_type, where=f"task_batch item {index}") if item.subagent_type is not None else None
                    for index, item in enumerate(items)
                )
            except ValueError as exc:
                return _failure(self.definition.name, str(exc))
        else:
            resolved = (None,) * len(items)
        stopped_early = False
        for index, (item, profile) in enumerate(zip(items, resolved, strict=True)):
            if _parent_stopped(context):
                stopped_early = True
                failed.extend((rest, "not started: the parent task was cancelled") for rest in range(index, len(items)))
                break
            effective_prompt = _merge_batch_prompt(shared_context, item.prompt)
            worktree: WorktreeRecord | None = None
            if item.isolate:
                try:
                    worktree = _create_isolated_worktree(
                        context,
                        services,
                        profile=profile,
                        where=f"task_batch item {index}",
                    )
                except (ValueError, PermissionError, RuntimeError) as exc:
                    failed.append((index, str(exc)))
                    continue
            try:
                child_id = _spawn_child(
                    services,
                    prompt=effective_prompt,
                    label=item.label,
                    max_steps=item.max_steps,
                    profile=profile,
                    tool_allowlist=item.tool_allowlist,
                    notify_on_completion=True,
                    origin_readonly=context.origin_readonly,
                    result_schema=item.result_schema,
                    workspace_override=None if worktree is None else str(worktree.worktree_path),
                )
            except ChildSpawnIncomplete as exc:
                if worktree is not None:
                    _bind_or_cleanup(worktree, exc.child_id)
                created.append(_BatchChild(index=index, task_id=exc.child_id, subagent_type=item.subagent_type))
                failed.append((index, str(exc)))
                continue
            except (ValueError, PermissionError, RuntimeError) as exc:
                if worktree is not None:
                    _cleanup_failed_worktree(worktree)
                failed.append((index, str(exc)))
                continue
            if worktree is not None:
                _bind_or_cleanup(worktree, child_id)
            created.append(_BatchChild(index=index, task_id=child_id, subagent_type=item.subagent_type))
        if not created:
            if _parent_stopped(context):
                message = "task_batch created no child session: the parent task was cancelled during the group spawn."
                return _stopped_failure(self.definition.name, message, body=_batch_body(group_id, created, failed))
            return _failure(self.definition.name, f"task_batch created no child session: {failed[0][1]}")
        try:
            _store(services).save(
                _with_children(
                    state,
                    tuple(
                        (
                            entry.task_id,
                            ChildRecord(
                                label=items[entry.index].label,
                                group_id=group_id,
                                subagent_type=entry.subagent_type,
                                result_schema=items[entry.index].result_schema,
                            ),
                        )
                        for entry in created
                    ),
                    group_id=group_id,
                ),
                version,
            )
        except Exception as exc:
            message = (
                f"task_batch created {len(created)} child session(s) in group {group_id}, "
                f"but the group mapping could not be saved: {type(exc).__name__}: {exc}"
            )
            body = _batch_body(group_id, created, failed)
            if _parent_stopped(context):
                return _stopped_failure(self.definition.name, message, body=body)
            return ToolFailure(tool_name=self.definition.name, error=message, output=TextOutput(text=message), body=body)
        try:
            stage_batch_spawned(services, group_id=group_id, task_ids=[entry.task_id for entry in created])
        except Exception as exc:
            message = (
                f"task_batch created {len(created)} child session(s) in group {group_id} and saved the group mapping, "
                f"but its roster event could not be staged: {type(exc).__name__}: {exc}"
            )
            body = _batch_body(group_id, created, failed)
            if _parent_stopped(context):
                return _stopped_failure(self.definition.name, message, body=body)
            return ToolFailure(tool_name=self.definition.name, error=message, output=TextOutput(text=message), body=body)
        partial = bool(failed) or stopped_early
        if _parent_stopped(context):
            message = f"task_batch started {len(created)} child session(s) in group {group_id}, then the parent task was cancelled."
            return _stopped_failure(self.definition.name, message, body=_batch_body(group_id, created, failed, partial=partial))
        return ToolSuccess(
            self.definition.name,
            TextOutput(_batch_text(group_id, created, failed)),
            body=_batch_body(group_id, created, failed, partial=partial),
        )

    def _group_output(
        self,
        group_id: str,
        state: DelegationState,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        members = state.groups.get(group_id)
        if members is None:
            return _failure(self.definition.name, f"unknown task group: {group_id}")
        current: list[ChildOutcome] = []
        for child_id in members:
            try:
                outcome = services.join_child(child_id, timeout_seconds=0)
            except (ValueError, PermissionError, RuntimeError) as exc:
                return _failure(self.definition.name, str(exc))
            if _is_reportable_current(outcome):
                current.append(outcome)

        fresh_delivery = not current
        try:
            outcomes = tuple(current) if current else services.wait_children(members)
        except ChildWaitCycleError as exc:
            return _failure(self.definition.name, str(exc))
        if not fresh_delivery:
            for outcome in outcomes:
                _acknowledge(outcome, services)
        worktrees = {
            outcome.child_session_id: _settle_child_worktree(
                context,
                services,
                task_id=outcome.child_session_id,
                status=outcome.status,
            )
            for outcome in outcomes
        }
        children, rendered = _render_outcomes(outcomes, state, services, _resource_caller(context), worktrees=worktrees)
        descendants = services.list_descendants()
        pending = _pending_entries(state, descendants, set(members))
        lines = [_group_text(group_id, children, pending)]
        lines.extend(rendered)
        return ToolSuccess(
            self.definition.name,
            TextOutput("\n\n".join(lines)),
            body=BatchBody(
                operation="output",
                parallel_group_id=group_id,
                children=children,
                pending=pending,
            ),
            changes=_worktree_changes(tuple(worktrees.values())),
        )
