"""Read-only evidence for pruning a single archived session branch."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from ..events import EventType
from ._database import open_read_only
from .writes import read_session

if TYPE_CHECKING:
    from pathlib import Path


class PruneBlockerKind(StrEnum):
    BRANCH_MEMBER = "branch_member"
    CHECKPOINT = "checkpoint"
    CONFIRMATION = "confirmation"
    CONTINUATION = "continuation"
    BACKGROUND_ACTION = "background_action"
    WAKEUP = "wakeup"
    REWIND_SOURCE = "rewind_source"
    CHILD_BINDING = "child_binding"
    CHILD_SESSION = "child_session"


@dataclass(frozen=True, slots=True)
class PruneBlocker:
    kind: PruneBlockerKind
    session_id: str
    reference_id: str | None


@dataclass(frozen=True, slots=True)
class PrunePlan:
    session_id: str
    archived_at: int
    session_count: int
    event_count: int
    event_payload_bytes: int
    known_blockers: tuple[PruneBlocker, ...]


# A plan removes one entire branch. References from any surviving branch
# count, even when that branch is itself archived or is in another workspace.
_BLOCKERS = """
    WITH members AS MATERIALIZED (
        SELECT session_id, workspace, archived_at FROM sessions WHERE root_session_id = :root
    ),
    external_bindings AS (
        SELECT parent_session_id, physical_child_id AS target FROM session_child_bindings
        UNION ALL SELECT parent_session_id, source_child_id FROM session_child_bindings
        UNION ALL SELECT parent_session_id, logical_child_id FROM session_child_bindings
    )
    SELECT 'branch_member' AS kind, session_id, NULL AS reference_id FROM members
        WHERE archived_at IS NULL OR workspace <> :workspace
    UNION
    SELECT 'checkpoint', session_id, run_id FROM checkpoints
        WHERE session_id IN (SELECT session_id FROM members) AND kind <> 'terminal'
    UNION
    SELECT 'confirmation', session_id, request_id FROM action_confirmations
        WHERE session_id IN (SELECT session_id FROM members) AND status = 'pending'
    UNION
    SELECT 'continuation', session_id, continuation_id FROM continuations
        WHERE session_id IN (SELECT session_id FROM members) AND status IN ('pending', 'claimed')
    UNION
    SELECT 'background_action', session_id, action_id FROM background_actions
        WHERE session_id IN (SELECT session_id FROM members) AND status IN ('pending', 'claimed')
    UNION
    SELECT 'wakeup', session_id, wakeup_id FROM wakeups
        WHERE session_id IN (SELECT session_id FROM members) AND status IN ('pending', 'claimed')
    UNION
    SELECT 'rewind_source', e.session_id, json_extract(e.payload_json, '$.source_session_id')
        FROM session_events e WHERE e.event_type = :rewound
        AND e.session_id NOT IN (SELECT session_id FROM members)
        AND json_extract(e.payload_json, '$.source_session_id') IN (SELECT session_id FROM members)
    UNION
    SELECT 'child_binding', parent_session_id, target FROM external_bindings
        WHERE parent_session_id NOT IN (SELECT session_id FROM members)
        AND target IN (SELECT session_id FROM members)
    UNION
    SELECT 'child_session', session_id, parent_session_id FROM sessions
        WHERE session_id NOT IN (SELECT session_id FROM members)
        AND parent_session_id IN (SELECT session_id FROM members)
    ORDER BY kind, session_id, reference_id
"""


def inspect_prune_plan(database: Path, *, workspace: str, session_id: str) -> PrunePlan:
    """Inspect committed branch data and the core's known blockers in one snapshot."""
    with closing(open_read_only(database)) as connection:
        connection.execute("BEGIN")
        root = read_session(connection, session_id)
        if root.workspace != workspace:
            raise ValueError("session belongs to another workspace")
        if root.parent_session_id is not None:
            raise ValueError(f"inspect this branch at its root session {root.root_session_id!r}")
        if root.archived_at is None:
            raise ValueError(f"session branch {session_id!r} must be archived before planning a prune")
        session_count = connection.execute("SELECT count(*) FROM sessions WHERE root_session_id = ?", (session_id,)).fetchone()[0]
        event_count, event_payload_bytes = connection.execute(
            """
            SELECT count(*), coalesce(sum(e.payload_bytes), 0)
            FROM sessions s JOIN session_events e USING (session_id)
            WHERE s.root_session_id = ?
            """,
            (session_id,),
        ).fetchone()
        rows = connection.execute(
            _BLOCKERS,
            {"root": session_id, "workspace": workspace, "rewound": EventType.SESSION_REWOUND},
        )
        blockers = tuple(PruneBlocker(PruneBlockerKind(kind), session, reference) for kind, session, reference in rows)
        return PrunePlan(session_id, root.archived_at, session_count, event_count, event_payload_bytes, blockers)
