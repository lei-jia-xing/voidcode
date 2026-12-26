"""The ``todo`` tool and commands: session plan list plus reminder nudges."""

from collections.abc import Mapping
from functools import partial

from voidcode.sdk.hooks import FactObserver
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.state import JsonState

from .commands import (
    todo_add_command,
    todo_clear_command,
    todo_edit_command,
    todo_status_command,
    todo_update_command,
)
from .context import (
    prepare_todo_deactivation,
    prepare_todo_fork,
    todo_context,
)
from .limits import (
    MAX_TODO_PHASES,
    MAX_TODO_TASKS_PER_PHASE,
)
from .models import TODO_STATUSES
from .observer import todo_observer
from .reminders import parse_todo_config
from .state import SCHEMA_VERSION
from .tool import todo_tool


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    reminders = parse_todo_config(config)
    return Plugin(
        tools=(todo_tool,),
        commands=(
            todo_status_command,
            todo_clear_command,
            todo_add_command,
            todo_edit_command,
            todo_update_command,
        ),
        context=todo_context,
        observer=FactObserver(
            partial(todo_observer, config=reminders),
            kinds=("run_requested", "invocation_finished", "run_finished"),
        ),
        state=JsonState(
            version=SCHEMA_VERSION,
            schema={
                "type": "object",
                "required": ["schema_version", "revision", "phases", "reminders"],
                "additionalProperties": False,
                "properties": {
                    "schema_version": {"type": "integer", "enum": [SCHEMA_VERSION]},
                    "revision": {"type": "integer", "minimum": 0},
                    "phases": {
                        "type": "array",
                        "maxItems": MAX_TODO_PHASES,
                        "items": {
                            "type": "object",
                            "required": ["name", "tasks"],
                            "additionalProperties": False,
                            "properties": {
                                "name": {"type": "string"},
                                "tasks": {
                                    "type": "array",
                                    "maxItems": MAX_TODO_TASKS_PER_PHASE,
                                    "items": {
                                        "type": "object",
                                        "required": ["id", "content", "status"],
                                        "additionalProperties": False,
                                        "properties": {
                                            "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                                            "content": {"type": "string"},
                                            "status": {"type": "string", "enum": list(TODO_STATUSES)},
                                            "blocker": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "reminders": {
                        "type": "object",
                        "required": ["todo", "todo_mid_run", "invocations", "cycle_run_id"],
                        "additionalProperties": False,
                        "properties": {
                            "todo": {
                                "type": "object",
                                "required": [
                                    "attempts",
                                    "awaiting_progress",
                                    "progress_watermark",
                                    "mutations",
                                    "mutation_baseline",
                                    "cycle_run_id",
                                ],
                                "additionalProperties": False,
                                "properties": {
                                    "attempts": {"type": "integer", "minimum": 0},
                                    "awaiting_progress": {"type": "boolean"},
                                    "progress_watermark": {"type": "integer", "minimum": 0},
                                    "mutations": {"type": "integer", "minimum": 0},
                                    "mutation_baseline": {"type": "integer", "minimum": 0},
                                    "cycle_run_id": {"type": ["string", "null"]},
                                },
                            },
                            "todo_mid_run": {
                                "type": "object",
                                "required": [
                                    "attempts",
                                    "awaiting_progress",
                                    "progress_watermark",
                                    "mutations",
                                    "mutation_baseline",
                                    "cycle_run_id",
                                ],
                                "additionalProperties": False,
                                "properties": {
                                    "attempts": {"type": "integer", "minimum": 0},
                                    "awaiting_progress": {"type": "boolean"},
                                    "progress_watermark": {"type": "integer", "minimum": 0},
                                    "mutations": {"type": "integer", "minimum": 0},
                                    "mutation_baseline": {"type": "integer", "minimum": 0},
                                    "cycle_run_id": {"type": ["string", "null"]},
                                },
                            },
                            "invocations": {"type": "integer", "minimum": 0},
                            "cycle_run_id": {"type": ["string", "null"]},
                        },
                    },
                },
            },
        ),
        prepare_deactivate=prepare_todo_deactivation,
        prepare_fork=prepare_todo_fork,
    )
