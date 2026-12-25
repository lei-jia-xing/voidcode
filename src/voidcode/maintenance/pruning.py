"""Atomic offline removal of an unreferenced archived branch and database compaction."""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..core.local_store import LOCAL_DIRECTORY, prepare_session_local_cleanup
from ..core.state_lock import state_directory_lease
from ..core.storage import DATABASE_FILENAME
from ..core.storage._database import atomic_transaction
from ..core.storage._values import StoreConflict
from ..core.storage.store import SqliteStore
from ..sdk.maintenance import PrunePlan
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
    scratch_cleanup_warning: str | None = None


@dataclass(frozen=True, slots=True)
class DatabaseCompaction:
    sqlite_bytes_before: int
    sqlite_bytes_after: int
    wal_checkpointed: bool


_SESSION_OWNED = (
    "ask_answers",
    "continuation_starts",
    "checkpoints",
    "action_confirmations",
    "continuations",
    "background_actions",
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
    """Recheck the plan, prune history atomically, then clean only its pinned scratch."""
    local_root = directory / LOCAL_DIRECTORY
    with ExitStack() as resources:
        prepared = None
        member_ids: set[str] = set()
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
                member_ids = {
                    str(row[0]) for row in connection.execute("SELECT session_id FROM pruned_sessions WHERE root_session_id = ?", (session_id,))
                }
            else:
                plan = read_prune_plan(connection, directory=directory, workspace=workspace, session_id=session_id)
                if plan.known_blockers:
                    raise PruneBlocked(plan)
                member_ids = {str(row[0]) for row in connection.execute(_MEMBERS, (plan.session_id,))}
                # Hold the original directory identities through the durable
                # history transaction. A replacement after commit is not the
                # branch's previously selected scratch directory.
                prepared = resources.enter_context(prepare_session_local_cleanup(local_root, member_ids))
                result = _remove_branch(connection, workspace, plan)
        try:
            if prepared is not None:
                prepared.collect(apply=True)
            elif member_ids:
                # A retry reports residue; it must not silently clear a new
                # object occupying an already pruned session ID.
                with prepare_session_local_cleanup(local_root, member_ids) as remaining:
                    if remaining.candidates:
                        return replace(result, scratch_cleanup_warning="Local scratch remains. Preview `voidcode state gc` before cleanup.")
        except (OSError, ValueError) as exc:
            return replace(
                result,
                scratch_cleanup_warning=f"Local scratch cleanup incomplete: {str(exc)!r}. Inspect the scratch paths and preview `voidcode state gc`.",
            )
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
    connection.execute(f"DELETE FROM plugin_state WHERE scope = 'session' AND scope_key IN ({_MEMBERS})", args)
    for name in _SESSION_OWNED:
        connection.execute(f"DELETE FROM {name} WHERE session_id IN ({_MEMBERS})", args)
    connection.execute("DELETE FROM sessions WHERE root_session_id = ?", args)
    return receipt


def compact_state_database(directory: Path) -> DatabaseCompaction:
    """Reclaim SQLite pages while the state directory is offline."""
    directory = directory.resolve()
    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(directory, exclusive=True), SqliteStore(database, create=False) as store:
        return DatabaseCompaction(*store.compact_pages())


def prune_state_branch(directory: Path, *, workspace: str, session_id: str) -> PruneReceipt:
    """Remove a single archived branch while the state directory is offline."""
    directory = directory.resolve()
    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(directory, exclusive=True), SqliteStore(database, create=False) as store:
        return prune_branch(store._connection, directory=directory, workspace=workspace, session_id=session_id)
