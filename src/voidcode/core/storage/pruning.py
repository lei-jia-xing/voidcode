"""Atomic offline removal of one unreferenced archived branch."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...sdk.maintenance import PrunePlan
from ..local_store import LOCAL_DIRECTORY, delete_session_local_dir
from ._database import atomic_transaction
from ._values import StoreConflict
from .prune_plan import read_prune_plan

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path


class PruneBlocked(StoreConflict):
    """The branch still has retained references or unfinished work."""

    def __init__(self, plan: PrunePlan) -> None:
        super().__init__(f"session branch {plan.session_id!r} has {len(plan.known_blockers)} prune blocker(s)")
        self.plan = plan


@dataclass(frozen=True, slots=True)
class PruneReceipt:
    session_id: str
    archived_at: int
    pruned_at: int
    session_count: int
    event_count: int
    event_payload_bytes: int


_SESSION_OWNED = (
    "ask_answers",
    "continuation_starts",
    "checkpoints",
    "action_confirmations",
    "continuations",
    "background_actions",
    "wakeups",
    "session_budgets",
    "session_overlays",
    "window_projections",
    "observer_receipts",
    "session_state_history",
    "session_search_fts",
    "session_events",
)
_MEMBERS = "SELECT session_id FROM sessions WHERE root_session_id = ?"


def prune_branch(connection: sqlite3.Connection, *, directory: Path, workspace: str, session_id: str) -> PruneReceipt:
    """Recheck the plan and remove its branch in one write transaction."""
    member_ids: tuple[str, ...] = ()
    with atomic_transaction(connection):
        previous = connection.execute(
            """
            SELECT workspace, session_id, archived_at, pruned_at, session_count, event_count, event_payload_bytes
            FROM pruned_branches WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if previous is not None:
            owner, *receipt = previous
            if owner != workspace:
                raise ValueError("session belongs to another workspace")
            result = PruneReceipt(*receipt)
        else:
            plan = read_prune_plan(connection, directory=directory, workspace=workspace, session_id=session_id)
            if plan.known_blockers:
                raise PruneBlocked(plan)
            member_ids = tuple(str(row[0]) for row in connection.execute(_MEMBERS, (plan.session_id,)).fetchall())
            result = _remove_branch(connection, workspace, plan)
    if member_ids:
        local_root = directory / LOCAL_DIRECTORY
        for member_id in member_ids:
            delete_session_local_dir(local_root, member_id)
    return result


def _remove_branch(connection: sqlite3.Connection, workspace: str, plan: PrunePlan) -> PruneReceipt:
    receipt = PruneReceipt(
        plan.session_id,
        plan.archived_at,
        time.time_ns() // 1_000_000,
        plan.session_count,
        plan.event_count,
        plan.event_payload_bytes,
    )
    connection.execute(
        """
        INSERT INTO pruned_branches (session_id, workspace, archived_at, pruned_at, session_count, event_count, event_payload_bytes)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            receipt.session_id,
            workspace,
            receipt.archived_at,
            receipt.pruned_at,
            receipt.session_count,
            receipt.event_count,
            receipt.event_payload_bytes,
        ),
    )
    args = (plan.session_id,)
    connection.execute(
        "INSERT INTO pruned_sessions (session_id, root_session_id) SELECT session_id, root_session_id FROM sessions WHERE root_session_id = ?",
        args,
    )
    connection.execute(f"DELETE FROM session_child_bindings WHERE parent_session_id IN ({_MEMBERS})", args)
    connection.execute(f"DELETE FROM plugin_state WHERE scope = 'session' AND scope_key IN ({_MEMBERS})", args)
    for name in _SESSION_OWNED:
        connection.execute(f"DELETE FROM {name} WHERE session_id IN ({_MEMBERS})", args)
    connection.execute("DELETE FROM sessions WHERE root_session_id = ?", args)
    return receipt
