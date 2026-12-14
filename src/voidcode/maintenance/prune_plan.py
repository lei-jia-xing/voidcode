"""Inspect the durable blockers to pruning one archived session branch."""

from __future__ import annotations

import re
from contextlib import closing
from typing import TYPE_CHECKING

from ..core.events import EventType
from ..core.storage._database import atomic_transaction, open_read_only
from ..core.storage.session_queries import read_session
from ..sdk.maintenance import PruneBlocker, PruneBlockerKind, PrunePlan
from ._file_references import file_matches
from ._references import DOCUMENTS
from .state_gc import retained_state_files

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path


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

_SURVIVING_TEXT = f"""
    WITH members AS MATERIALIZED (
        SELECT session_id FROM sessions WHERE root_session_id = ?
    )
    SELECT documents.session_id, term.key, term.atom
    FROM ({DOCUMENTS}) AS documents, json_tree(documents.document) AS term
    WHERE (documents.session_id IS NULL OR documents.session_id NOT IN (SELECT session_id FROM members))
      AND (typeof(term.key) = 'text' OR term.type = 'text')
"""


def _persisted_blockers(connection: sqlite3.Connection, root: str, known: tuple[PruneBlocker, ...], members: set[str]) -> tuple[PruneBlocker, ...]:
    ids = "|".join(re.escape(session) for session in sorted(members, key=lambda value: (-len(value), value)))
    resource = re.compile(rf"://({ids})")
    covered = {(blocker.session_id, blocker.reference_id) for blocker in known}
    found: set[tuple[str | None, str]] = set()
    for session, key, atom in connection.execute(_SURVIVING_TEXT, (root,)):
        for value in (key, atom):
            if isinstance(value, str):
                if value in members:
                    found.add((session, value))
                found.update((session, match[1]) for match in resource.finditer(value))
    return tuple(
        PruneBlocker(PruneBlockerKind.PERSISTED_REFERENCE, session, target)
        for session, target in sorted(found - covered, key=lambda pair: (pair[0] or "", pair[1]))
    )


def _state_file_blockers(connection: sqlite3.Connection, directory: Path, root: str, members: set[str]) -> tuple[PruneBlocker, ...]:
    encoded = {member.encode("utf-8"): member for member in members}
    ids = b"|".join(re.escape(key) for key in sorted(encoded, key=lambda value: (-len(value), value)))
    resource = re.compile(rb"://(" + ids + rb")")
    overlap = max(map(len, encoded)) + 2
    blockers: list[PruneBlocker] = []
    for path in retained_state_files(directory, connection, excluded_branch=root):
        try:
            found = set(file_matches(path, resource, overlap=overlap))
        except FileNotFoundError:
            if path.parent == directory / "artifacts":
                raise
            continue
        blockers.extend(
            PruneBlocker(PruneBlockerKind.STATE_FILE_REFERENCE, None, encoded[ref], str(path.relative_to(directory))) for ref in sorted(found)
        )
    return tuple(blockers)


def read_prune_plan(connection: sqlite3.Connection, *, directory: Path, workspace: str, session_id: str) -> PrunePlan:
    """Build a plan in the caller's snapshot or prune transaction."""
    root = read_session(connection, session_id)
    if root.workspace != workspace:
        raise ValueError("session belongs to another workspace")
    if root.parent_session_id is not None or root.root_session_id != session_id:
        raise ValueError(f"inspect this branch at its root session {root.root_session_id!r}")
    if root.archived_at is None:
        raise ValueError(f"session branch {session_id!r} must be archived before planning a prune")
    members = {member for (member,) in connection.execute("SELECT session_id FROM sessions WHERE root_session_id = ?", (session_id,))}
    event_count, event_payload_bytes = connection.execute(
        """
        SELECT count(*), coalesce(sum(e.payload_bytes), 0)
        FROM sessions s JOIN session_events e USING (session_id)
        WHERE s.root_session_id = ?
        """,
        (session_id,),
    ).fetchone()
    rows = connection.execute(_BLOCKERS, {"root": session_id, "workspace": workspace, "rewound": EventType.SESSION_REWOUND})
    blockers = tuple(PruneBlocker(PruneBlockerKind(kind), session, reference) for kind, session, reference in rows)
    blockers += _persisted_blockers(connection, session_id, blockers, members)
    blockers += _state_file_blockers(connection, directory, session_id, members)
    return PrunePlan(session_id, root.archived_at, len(members), event_count, event_payload_bytes, blockers)


def inspect_prune_plan(database: Path, *, workspace: str, session_id: str) -> PrunePlan:
    """Inspect committed branch data and known blockers in one read-only snapshot."""
    with closing(open_read_only(database)) as connection, atomic_transaction(connection, immediate=False):
        return read_prune_plan(connection, directory=database.parent, workspace=workspace, session_id=session_id)
