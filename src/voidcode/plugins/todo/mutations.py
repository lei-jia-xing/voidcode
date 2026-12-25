"""The single read-modify-write path shared by tools and commands."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum

from voidcode.sdk.services import PluginServices, StateConflict

from .models import TodoPhase
from .operations import RESETTING_OPS, TodoOp, _TodoArgs, apply
from .state import TodoState, _store, todo_event_payload


@dataclass(frozen=True, slots=True)
class TodoChange:
    state: TodoState
    original: list[TodoPhase]
    mutated: bool


class TodoMutationConflictReason(Enum):
    STALE_REVISION = "stale_revision"
    CAS_EXHAUSTED = "cas_exhausted"


_CONFLICT_MESSAGES = {
    TodoMutationConflictReason.STALE_REVISION: "Todo list changed while this editor was open; reopen /todo before updating",
    TodoMutationConflictReason.CAS_EXHAUSTED: "Todo state changed concurrently; retry the operation",
}


@dataclass(frozen=True, slots=True)
class TodoMutationConflict:
    reason: TodoMutationConflictReason

    @property
    def message(self) -> str:
        return _CONFLICT_MESSAGES[self.reason]


type TodoMutationResult = TodoChange | TodoMutationConflict


def _commit_state(
    services: PluginServices,
    mutate: Callable[[TodoState], TodoState],
    *,
    expected_revision: int | None,
) -> TodoMutationResult:
    def change(state: TodoState) -> tuple[TodoState, TodoMutationResult]:
        if expected_revision is not None and state.revision != expected_revision:
            return state, TodoMutationConflict(TodoMutationConflictReason.STALE_REVISION)
        updated = mutate(state)
        return updated, TodoChange(state=updated, original=list(state.phases), mutated=updated is not state)

    try:
        return _store(services).update(change)
    except StateConflict:
        return TodoMutationConflict(TodoMutationConflictReason.CAS_EXHAUSTED)


def apply_and_store(
    args: _TodoArgs, services: PluginServices, *, expected_revision: int | None = None, edited_task_text: str | None = None
) -> TodoMutationResult:
    """One mutation path for model tools and interactive user commands."""

    def mutate(state: TodoState) -> TodoState:
        phases = deepcopy(list(state.phases))
        if edited_task_text is not None and args.op not in (TodoOp.EDIT, TodoOp.RM):
            apply(_TodoArgs(op=TodoOp.EDIT, task_id=args.task_id, content=edited_task_text), phases)
        apply(args, phases)
        updated = tuple(phases)
        return state if updated == state.phases else replace(state, revision=state.revision + 1, phases=updated)

    change = _commit_state(services, mutate, expected_revision=expected_revision)
    if isinstance(change, TodoMutationConflict):
        return change
    if change.mutated:
        services.stage_event("todo_updated", todo_event_payload(phases=change.state.phases, revision=change.state.revision))
    if args.op in RESETTING_OPS:
        services.cancel_continuations()
    return change


def clear_and_store(services: PluginServices) -> TodoMutationResult:
    """Clear through the same CAS path while preserving explicit idempotence."""

    def mutate(state: TodoState) -> TodoState:
        return TodoState(revision=state.revision + 1) if state.phases else state

    return _commit_state(services, mutate, expected_revision=None)
