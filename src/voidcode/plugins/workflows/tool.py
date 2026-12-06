"""The model-facing ``workflow_run`` tool and its stable receipt."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from pydantic import Field, field_validator

from voidcode.capabilities.prompts import load_prompt
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object, own_json_value
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import PydanticTool, TextOutput, ToolDefinition, ToolEffect, ToolFailure, ToolResult, ToolSuccess

from .constants import _NO_CONFIG, STATUS_NODE_LIMIT
from .source import snapshot_workflow_source
from .state import WorkflowRun, _clock_ms, _digest, _state_lock, _store


def _run_row(run: WorkflowRun) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "workflow": run.workflow,
        "status": run.status,
        "error": run.error,
        "action_id": run.action_id,
        "nodes": [
            {
                "key": node.key,
                "status": node.status,
                "agent": node.agent,
                "child_session_id": node.child_session_id,
                "error": node.error,
                "budget_exhaustion": None if node.budget_exhaustion is None else node.budget_exhaustion.as_payload(),
            }
            for node in run.nodes[:STATUS_NODE_LIMIT]
        ],
        "node_count": len(run.nodes),
        "updated_at": run.updated_at,
    }


_WORKFLOW_RUN_DESCRIPTION = load_prompt(__package__, "prompts/workflow_run.md")


class _WorkflowRunToolArgs(Arguments):
    workflow: str = Field(min_length=1)
    task: object = ""
    notify_on_completion: bool = True

    @field_validator("task", mode="before")
    @classmethod
    def _own_task(cls, value: object) -> object:
        try:
            return own_json_value(value)
        except ValueError:
            raise ValueError("workflow.run 'task' must be a JSON value") from None


class WorkflowRunTool(PydanticTool[_WorkflowRunToolArgs]):
    args_model = _WorkflowRunToolArgs

    def argument_schema(self) -> dict[str, object]:
        return json_wire_object(self.definition.input_schema)

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="workflow_run",
        icon=Icon(glyph="⤴"),
        description=_WORKFLOW_RUN_DESCRIPTION,
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "workflow": {"type": "string", "minLength": 1, "description": "Configured workflow name."},
                "task": {"description": "Fixed JSON task for this run; a plain string is passed through verbatim."},
                "notify_on_completion": {
                    "type": "boolean",
                    "default": True,
                    "description": "true delivers the terminal result as a follow-up turn; false leaves it to workflow.status.",
                },
            },
            "required": ["workflow"],
        },
        effects=frozenset({ToolEffect.EXECUTE, ToolEffect.SPAWN, ToolEffect.SESSION}),
        replay_policy="never",
    )

    def __init__(self, workflows: Mapping[str, str] = _NO_CONFIG) -> None:
        self._workflows = workflows

    def invoke_args(self, args: _WorkflowRunToolArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        context.require_session_id()
        try:
            started = _start_run(
                services,
                context.require_workspace(),
                context.session_id,
                args.workflow,
                args.task,
                self._workflows,
                notify_on_completion=args.notify_on_completion,
            )
        except (ValueError, RuntimeError, PermissionError) as exc:
            return ToolFailure(tool_name=self.definition.name, error=f"workflow run failed to start: {exc}")
        if context.emit_tool_progress is not None:
            context.emit_tool_progress(
                {
                    "stream": "stdout",
                    "text": f"workflow '{started.workflow}': started run {started.run_id}\n",
                    "run_id": started.run_id,
                    **({"invocation_id": context.invocation_id} if context.invocation_id else {}),
                }
            )
        text = f"workflow '{started.workflow}' started as run {started.run_id}"
        if args.notify_on_completion:
            text += "; its terminal result will arrive as a follow-up turn"
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(text=text),
            body=WorkflowRunBody(run_id=started.run_id, action_id=started.action_id, workflow=started.workflow, status="running"),
        )


@dataclass(frozen=True, slots=True)
class WorkflowRunBody:
    """One ``workflow_run`` receipt: the stable ids that reach the background run."""

    run_id: str
    action_id: str
    workflow: str
    status: str

    def as_payload(self) -> dict[str, object]:
        return {"run_id": self.run_id, "action_id": self.action_id, "workflow": self.workflow, "status": self.status}


@dataclass(frozen=True, slots=True)
class _StartedRun:
    run_id: str
    action_id: str
    workflow: str


def _start_run(
    services: PluginServices,
    workspace: Path,
    session_id: str,
    workflow: str,
    task: object,
    workflows: Mapping[str, str],
    *,
    notify_on_completion: bool,
) -> _StartedRun:
    """Snapshot one configured script, record the run, and enqueue its driver action."""
    relative, source, digest = snapshot_workflow_source(workflows, workspace, workflow)
    # The spill persists the recorded bytes; source_sha256 (the same digest) addresses them back.
    _reference = services.spill_artifact(source, media_type="text/x-python; charset=utf-8")
    run_id = uuid4().hex
    now = _clock_ms()
    run = WorkflowRun(
        run_id=run_id,
        session_id=session_id,
        workflow=workflow,
        source_path=relative,
        source_sha256=digest,
        task=task,
        input_sha256=_digest(task),
        notify_on_completion=notify_on_completion,
        created_at=now,
        updated_at=now,
    )
    with _state_lock(session_id):
        state, version = _store(services).load()
        action_id = services.enqueue_background_action(
            {"kind": "workflow", "run_id": run_id, "workflow": workflow}, idempotency_key=f"workflow:{run_id}"
        )
        run = replace(run, action_id=action_id)
        _store(services).save(state.with_run(run), version)
    return _StartedRun(run_id=run_id, action_id=action_id, workflow=workflow)
