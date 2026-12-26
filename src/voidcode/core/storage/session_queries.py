"""Session read projections and list queries."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..events import EventType
from ._database import _ConnectionStore, inspect_database
from ._rows import _decode_event, _decode_fork_origin, _decode_session, _decode_session_info
from ._values import SessionArchived, SessionRecord, StoredEvent

if TYPE_CHECKING:
    from ...sdk._session_row import SessionRow, SessionSearchHit
    from ...sdk.services import ChildWaitingKind, SessionInfo

_SESSION_COLUMNS = """
    session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
    parent_session_id, root_session_id, depth, tool_allowlist_json, archived_at
"""

# The (session_id, event_type, sequence) index serves both ends of each stream.
_FORK_ORIGIN = """
    (SELECT payload_json FROM session_events e
     WHERE e.session_id = s.session_id AND e.event_type = ? ORDER BY sequence DESC LIMIT 1)
"""
_SESSION_ROWS = f"""
    SELECT {_SESSION_COLUMNS}, created_at, updated_at,
           (SELECT payload_json FROM session_events e
            WHERE e.session_id = s.session_id AND e.event_type = ? ORDER BY sequence ASC LIMIT 1),
           {_FORK_ORIGIN}
    FROM sessions s
"""
_ROW_EVENTS = (EventType.USER_MESSAGE, EventType.SESSION_REWOUND)
_RECENT_SESSION_ORDER = " ORDER BY updated_at DESC, rowid DESC"


def read_session(connection: sqlite3.Connection, session_id: str) -> SessionRecord:
    row = connection.execute(f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown session: {session_id}")
    return _decode_session(row)


def child_ownership_error(
    connection: sqlite3.Connection,
    parent_session_id: str,
    child: SessionRecord,
) -> PermissionError:
    """Build a clear ownership error distinguishing pre-rewind branch children from unrelated sessions."""
    if child.parent_session_id is not None and _is_rewind_ancestor_locked(connection, parent_session_id, child.root_session_id):
        return PermissionError(
            f"child session {child.session_id!r} belongs to a pre-rewind branch ({child.root_session_id!r}) "
            "and is read-only; spawn a new child task in this session instead"
        )
    return PermissionError("child session does not belong to this parent session")


def _is_rewind_ancestor_locked(
    connection: sqlite3.Connection,
    session_id: str,
    candidate_ancestor_id: str,
) -> bool:
    current = session_id
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        row = connection.execute(
            "SELECT payload_json FROM session_events WHERE session_id = ? AND event_type = ? ORDER BY sequence DESC LIMIT 1",
            (current, EventType.SESSION_REWOUND),
        ).fetchone()
        if row is None or not isinstance(row[0], str):
            return False
        origin = _decode_fork_origin(row[0])
        if origin is None:
            return False
        if origin.source_session_id == candidate_ancestor_id:
            return True
        current = origin.source_session_id
    return False


def _extract_summary(raw_payload_json: object) -> str | None:
    if not isinstance(raw_payload_json, str):
        return None
    try:
        payload = json.loads(raw_payload_json)
    except json.JSONDecodeError, TypeError, ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    if isinstance(content, str) and content.strip():
        first_line = content.strip().splitlines()[0].strip()
        return (first_line[:77] + "...") if len(first_line) > 80 else first_line
    return None


def _decode_session_row(row: Sequence[object]) -> SessionRow:
    from ...sdk._session_row import SessionRow

    record = _decode_session(row[:12])
    created_at, updated_at, message, rewind = row[12:]
    if type(created_at) is not int or type(updated_at) is not int or not isinstance(rewind, str | None):
        raise ValueError("invalid session metadata")
    origin = _decode_fork_origin(rewind)
    return SessionRow(
        session_id=record.session_id,
        workspace=record.workspace,
        status=record.status.value,
        active_revision_id=record.active_revision_id,
        run_id=record.run_id,
        turn=record.turn,
        last_event_sequence=record.last_event_sequence,
        archived_at=record.archived_at,
        parent_session_id=record.parent_session_id,
        created_at=created_at,
        updated_at=updated_at,
        summary=_extract_summary(message),
        forked_from_session_id=origin.source_session_id if origin is not None else None,
        forked_through_sequence=origin.through_sequence if origin is not None else None,
    )


def _validate_limit(limit: int) -> int:
    if type(limit) is not int or limit <= 0:
        raise ValueError("limit must be a positive integer")
    return limit


def _sessions(connection: sqlite3.Connection, workspace: str | None, limit: int | None, *, include_archived: bool) -> tuple[SessionRecord, ...]:
    sql = f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE 1 = 1"
    params: tuple[object, ...] = ()
    if workspace is not None:
        sql += " AND workspace = ?"
        params = (workspace,)
    if not include_archived:
        sql += " AND archived_at IS NULL"
    sql += _RECENT_SESSION_ORDER
    if limit is not None:
        sql += " LIMIT ?"
        params = (*params, _validate_limit(limit))
    cursor = connection.execute(sql, params)
    return tuple(_decode_session(row) for row in cursor.fetchall())


def _session_rows(connection: sqlite3.Connection, workspace: str, *, limit: int, include_archived: bool) -> tuple[SessionRow, ...]:
    _validate_limit(limit)
    sql = _SESSION_ROWS + " WHERE workspace = ?"
    if not include_archived:
        sql += " AND archived_at IS NULL"
    sql += _RECENT_SESSION_ORDER + " LIMIT ?"
    return tuple(_decode_session_row(row) for row in connection.execute(sql, (*_ROW_EVENTS, workspace, limit)))


def _build_fts5_query(raw: str) -> str | None:
    """Escape arbitrary user text into a safe SQLite FTS5 prefix-AND query."""
    tokens = [tok.replace('"', "") for tok in raw.strip().split()]
    cleaned = [tok for tok in tokens if tok]
    if not cleaned:
        return None
    return " ".join(f'"{tok}"*' for tok in cleaned)


def _search_sessions(
    connection: sqlite3.Connection,
    workspace: str,
    query: str,
    *,
    limit: int,
    include_archived: bool,
) -> tuple[SessionSearchHit, ...]:
    from ...sdk._session_row import SessionSearchHit

    _validate_limit(limit)
    fts_query = _build_fts5_query(query)
    if fts_query is None:
        return ()
    capped_limit = min(limit, 200)
    # FTS5 rank is BM25 by default. Limit distinct, eligible sessions,
    # not raw matching events: one busy/archived session must never hide
    # other conversations. The second MATCH supplies snippets only for
    # the bounded winning rowids (snippet is not legal in a window query).
    raw_hits = connection.execute(
        """
        WITH ranked AS (
            SELECT session_search_fts.rowid AS fts_id,
                   session_search_fts.session_id AS session_id,
                   session_search_fts.sequence AS sequence,
                   rank AS score,
                   ROW_NUMBER() OVER (
                       PARTITION BY session_search_fts.session_id
                       ORDER BY rank, session_search_fts.sequence DESC
                   ) AS position
            FROM session_search_fts
            JOIN sessions ON sessions.session_id = session_search_fts.session_id
            WHERE session_search_fts MATCH ?
              AND sessions.workspace = ?
              AND (? OR sessions.archived_at IS NULL)
        ),
        best AS (
            SELECT fts_id, session_id, sequence, score FROM ranked
            WHERE position = 1
            ORDER BY score, sequence DESC, session_id
            LIMIT ?
        )
        SELECT best.session_id, best.sequence, session_search_fts.role,
               snippet(session_search_fts, 3, '[', ']', '...', 20)
        FROM best
        JOIN session_search_fts ON session_search_fts.rowid = best.fts_id
        WHERE session_search_fts MATCH ?
        ORDER BY best.score, best.sequence DESC, best.session_id
        """,
        (fts_query, workspace, include_archived, capped_limit, fts_query),
    ).fetchall()
    if not raw_hits:
        return ()

    ordered_ids = [str(row[0]) for row in raw_hits]
    placeholders = ",".join("?" for _ in ordered_ids)
    sql = _SESSION_ROWS + f" WHERE workspace = ? AND session_id IN ({placeholders})"
    if not include_archived:
        sql += " AND archived_at IS NULL"
    rows_by_id = {row.session_id: row for row in (_decode_session_row(r) for r in connection.execute(sql, (*_ROW_EVENTS, workspace, *ordered_ids)))}
    return tuple(
        SessionSearchHit(
            session=session_row,
            match_sequence=int(raw_seq),
            match_role=str(raw_role),
            snippet=" ".join(str(raw_snippet or "").split()),
        )
        for raw_sid, raw_seq, raw_role, raw_snippet in raw_hits
        if (session_row := rows_by_id.get(str(raw_sid))) is not None
    )


def inspect_session_list(database: Path, workspace: str, *, limit: int, include_archived: bool = False) -> tuple[SessionRow, ...]:
    """Read the workspace list and its metadata from one committed SQLite snapshot."""
    _validate_limit(limit)
    try:
        database.lstat()
    except FileNotFoundError:
        return ()
    with inspect_database(database) as connection:
        return _session_rows(connection, workspace, limit=limit, include_archived=include_archived)


def inspect_session_search(
    database: Path,
    workspace: str,
    query: str,
    *,
    limit: int = 20,
    include_archived: bool = False,
) -> tuple[SessionSearchHit, ...]:
    """Run an offline FTS5 full-text search across committed workspace sessions."""
    _validate_limit(limit)
    try:
        database.lstat()
    except FileNotFoundError:
        return ()
    with inspect_database(database) as connection:
        return _search_sessions(connection, workspace, query, limit=limit, include_archived=include_archived)


def _resolve_session_reference(
    connection: sqlite3.Connection | None, workspace: str, reference: str, *, include_archived: bool, require_existing: bool = False
) -> str:
    """Resolve exact IDs, unique prefixes, and the latest root conversation within one workspace."""
    cleaned = reference.strip()
    if not cleaned:
        raise ValueError("session identifier must not be empty")
    if connection is None:
        if cleaned == "latest":
            raise ValueError(
                "no session found in this workspace (root conversations only)"
                if include_archived
                else "no active session found in this workspace (root conversations only)"
            )
        if require_existing:
            raise ValueError(f"unknown session: {cleaned!r}")
        return cleaned
    if cleaned == "latest":
        # Delegated children cannot start independent root actions. Explicit IDs
        # and prefixes remain addressable for inspection and monitor navigation.
        sql = "SELECT session_id FROM sessions WHERE workspace = ? AND parent_session_id IS NULL"
        if not include_archived:
            sql += " AND archived_at IS NULL"
        sql += _RECENT_SESSION_ORDER + " LIMIT 1"
        row = connection.execute(sql, (workspace,)).fetchone()
        if row is None:
            raise ValueError(
                "no session found in this workspace (root conversations only)"
                if include_archived
                else "no active session found in this workspace (root conversations only)"
            )
        return str(row[0])

    # A literal full ID takes precedence over prefixes, even when it is foreign or archived.
    # Never turn an explicitly named foreign session into a local longer-ID mutation.
    exact = connection.execute("SELECT workspace, archived_at, root_session_id FROM sessions WHERE session_id = ?", (cleaned,)).fetchone()
    if exact is not None:
        if exact[0] != workspace:
            raise ValueError("session belongs to another workspace")
        if require_existing and not include_archived and exact[1] is not None:
            raise SessionArchived(str(exact[2]))
        return cleaned

    escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    sql = "SELECT session_id FROM sessions WHERE workspace = ? AND session_id LIKE ? ESCAPE '\\'"
    if not include_archived:
        sql += " AND archived_at IS NULL"
    sql += _RECENT_SESSION_ORDER + " LIMIT 6"
    matches = [str(row[0]) for row in connection.execute(sql, (workspace, f"{escaped}%")).fetchall()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        preview = ", ".join(matches[:5])
        suffix = ", …" if len(matches) > 5 else ""
        raise ValueError(f"ambiguous session prefix {cleaned!r}: matches {preview}{suffix}")
    if require_existing:
        raise ValueError(f"unknown session: {cleaned!r}")
    return cleaned


def inspect_session_reference(
    database: Path, workspace: str, reference: str, *, include_archived: bool = True, require_existing: bool = False
) -> str:
    if not database.is_file():
        return _resolve_session_reference(None, workspace, reference, include_archived=include_archived, require_existing=require_existing)
    with inspect_database(database) as connection:
        return _resolve_session_reference(connection, workspace, reference, include_archived=include_archived, require_existing=require_existing)


class _SessionQueriesMixin(_ConnectionStore):
    """Session summaries, event projections, and joined reads."""

    def resolve_session_reference(self, workspace: str, reference: str, *, include_archived: bool = True) -> str:
        with self._lock:
            self._check_open()
            return _resolve_session_reference(self._connection, workspace, reference, include_archived=include_archived)

    def session_rows(self, workspace: str, *, limit: int, include_archived: bool = False) -> tuple[SessionRow, ...]:
        with self._lock:
            self._check_open()
            return _session_rows(self._connection, workspace, limit=limit, include_archived=include_archived)

    def search_sessions(
        self,
        workspace: str,
        query: str,
        *,
        limit: int = 20,
        include_archived: bool = False,
    ) -> tuple[SessionSearchHit, ...]:
        """Full-text search across this workspace's session history via SQLite FTS5."""
        with self._lock:
            self._check_open()
            return _search_sessions(self._connection, workspace, query, limit=limit, include_archived=include_archived)

    def session_row(self, session_id: str) -> SessionRow:
        with self._lock:
            self._check_open()
            row = self._connection.execute(_SESSION_ROWS + " WHERE session_id = ?", (*_ROW_EVENTS, session_id)).fetchone()
            if row is None:
                raise KeyError(f"unknown session: {session_id}")
            return _decode_session_row(row)

    def latest_stop_payload(self, session_id: str, run_id: str | None) -> Mapping[str, object] | None:
        """Return the exact latest committed interruption payload for one run."""
        event = self.latest_stop_event(session_id, run_id)
        return None if event is None else event.payload

    def latest_stop_event(self, session_id: str, run_id: str | None) -> StoredEvent | None:
        """Return the exact latest committed interruption event for one run."""
        with self._lock:
            self._check_open()
            if not run_id:
                return None
            row = self._connection.execute(
                """
                SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                FROM session_events
                WHERE session_id = ? AND run_id = ? AND event_type = ?
                ORDER BY sequence DESC LIMIT 1
                """,
                (session_id, run_id, EventType.RUN_INTERRUPTED),
            ).fetchone()
            if row is None:
                return None
            return _decode_event(row)

    def latest_stop_cause(self, session_id: str, run_id: str | None) -> str | None:
        """The committed stop cause of one run, or None when no terminal fact names one."""
        payload = self.latest_stop_payload(session_id, run_id)
        cause = None if payload is None else payload.get("stop_cause")
        return cause if isinstance(cause, str) and cause else None

    def latest_tool_fact(self, session_id: str) -> tuple[str, str] | None:
        """The newest committed tool identity/outcome pair, or None when no tool finished."""
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                """
                SELECT event_type, payload_json FROM session_events
                WHERE session_id = ? AND event_type IN (?, ?)
                ORDER BY sequence DESC LIMIT 1
                """,
                (session_id, EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED),
            ).fetchone()
            if row is None:
                return None
            (event_type, payload_json) = row
            try:
                payload = json.loads(payload_json)
            except ValueError, OSError:
                return None
            if not isinstance(payload, Mapping):
                return None
            call = payload.get("call")
            result = payload.get("result")
            if not isinstance(call, Mapping) or not isinstance(result, Mapping):
                return None
            name = call.get("tool_name")
            if not isinstance(name, str) or not name:
                return None
            outcome = result.get("status")
            if outcome not in ("ok", "error"):
                return None
            if event_type == EventType.TOOL_INTERRUPTED:
                outcome = "cancelled"
            return name, str(outcome)

    def session_info(self, session_id: str, owner: str) -> SessionInfo:
        """Read session, parked approval and budgets in one consistent row."""
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                f"""
                SELECT s.session_id, s.workspace, s.status, s.active_revision_id, s.run_id,
                       s.turn, s.last_event_sequence, s.parent_session_id, s.root_session_id,
                       s.depth, s.tool_allowlist_json, s.archived_at, a.payload_json, r.budget, r.reserved,
                       b.owner, b.since_sequence, b.max_input_tokens, b.max_output_tokens,
                       b.max_total_tokens, b.max_cost_usd, b.max_elapsed_seconds, {_FORK_ORIGIN}
                FROM sessions s
                LEFT JOIN checkpoints c ON c.session_id = s.session_id AND c.run_id = s.run_id
                LEFT JOIN session_events a ON a.session_id = s.session_id
                    AND a.sequence = c.approval_sequence
                    AND c.kind = 'approval_wait' AND a.event_type = ?
                LEFT JOIN root_budgets r ON r.root_id = c.root_id
                LEFT JOIN session_budgets b ON b.session_id = s.session_id AND b.owner = ?
                WHERE s.session_id = ?
                """,
                (EventType.SESSION_REWOUND, EventType.APPROVAL_REQUESTED, owner, session_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown session: {session_id}")
            return _decode_session_info(row)

    def waiting_gate_summary(self, session_id: str, run_id: str | None) -> tuple[ChildWaitingKind, str | None, str | None] | None:
        """Identify whether a waiting session is parked on an ask or tool approval gate."""
        if not run_id:
            return None
        with self._lock:
            self._check_open()
            row = self._connection.execute(
                """
                SELECT c.kind, c.ask_sequence, c.ask_request_id, c.approval_sequence,
                       ask_ev.payload_json, app_ev.payload_json
                FROM checkpoints c
                LEFT JOIN session_events ask_ev
                  ON ask_ev.session_id = c.session_id
                 AND ask_ev.sequence = c.ask_sequence
                 AND ask_ev.event_type = ?
                LEFT JOIN session_events app_ev
                  ON app_ev.session_id = c.session_id
                 AND app_ev.sequence = c.approval_sequence
                 AND app_ev.event_type = ?
                WHERE c.session_id = ? AND c.run_id = ? AND c.kind <> 'terminal'
                """,
                (EventType.ASK_REQUESTED, EventType.APPROVAL_REQUESTED, session_id, run_id),
            ).fetchone()
            if row is None:
                return None
            kind, ask_seq, ask_req_id, approval_seq, ask_json, app_json = row
            if ask_seq is not None or ask_req_id is not None:
                req_id = ask_req_id if isinstance(ask_req_id, str) and ask_req_id else None
                title: str | None = None
                if isinstance(ask_json, str):
                    try:
                        payload = json.loads(ask_json)
                    except ValueError, OSError:
                        payload = None
                    if isinstance(payload, Mapping):
                        req = payload.get("request")
                        if isinstance(req, Mapping):
                            if req_id is None and isinstance(req.get("request_id"), str):
                                req_id = req["request_id"]
                            raw_title = req.get("title")
                            if isinstance(raw_title, str) and raw_title.strip():
                                title = raw_title.strip()
                return ("ask", req_id, title)
            if kind == "approval_wait" and approval_seq is not None:
                req_id = None
                title = None
                if isinstance(app_json, str):
                    try:
                        payload = json.loads(app_json)
                    except ValueError, OSError:
                        payload = None
                    if isinstance(payload, Mapping):
                        raw_id = payload.get("request_id")
                        if isinstance(raw_id, str) and raw_id:
                            req_id = raw_id
                        call = payload.get("call")
                        if isinstance(call, Mapping):
                            tool_name = call.get("tool_name")
                            if isinstance(tool_name, str) and tool_name.strip():
                                title = tool_name.strip()
                return ("approval", req_id, title)
            return None

    def sessions(self, workspace: str | None = None, limit: int | None = 100, *, include_archived: bool = True) -> tuple[SessionRecord, ...]:
        """Fetch sessions, optionally filtered by workspace, ordered by updated_at descending.

        ``limit=None`` is the explicit complete-scan form used by startup publication recovery;
        ordinary callers keep the bounded default.
        """
        with self._lock:
            self._check_open()
            return _sessions(self._connection, workspace, limit, include_archived=include_archived)

    def iter_sessions(self, workspace: str) -> Iterator[SessionRecord]:
        """Scan the workspace in bounded session-id pages."""
        after: str | None = None
        while page := self.sessions_page(workspace, after, 128):
            yield from page
            after = page[-1].session_id

    def sessions_page(self, workspace: str, after_session_id: str | None, limit: int) -> tuple[SessionRecord, ...]:
        """Fetch one bounded, keyset-ordered page for exhaustive workspace recovery."""
        if not isinstance(workspace, str) or not workspace:
            raise ValueError("sessions_page workspace must be non-empty text")
        if after_session_id is not None and (not isinstance(after_session_id, str) or not after_session_id):
            raise ValueError("sessions_page after_session_id must be non-empty text or None")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise ValueError("sessions_page limit must be between 1 and 256")
        with self._lock:
            self._check_open()
            if after_session_id is None:
                cursor = self._connection.execute(
                    """
                    SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
                           parent_session_id, root_session_id, depth, tool_allowlist_json, archived_at
                    FROM sessions
                    WHERE workspace = ?
                    ORDER BY session_id ASC
                    LIMIT ?
                    """,
                    (workspace, limit),
                )
            else:
                cursor = self._connection.execute(
                    """
                    SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
                           parent_session_id, root_session_id, depth, tool_allowlist_json, archived_at
                    FROM sessions
                    WHERE workspace = ? AND session_id > ?
                    ORDER BY session_id ASC
                    LIMIT ?
                    """,
                    (workspace, after_session_id, limit),
                )
            return tuple(_decode_session(row) for row in cursor.fetchall())

    def child_ownership_error(self, parent_session_id: str, child: SessionRecord) -> PermissionError:
        """Return a clear ownership error distinguishing pre-rewind children from unrelated ones."""
        with self._lock:
            self._check_open()
            return child_ownership_error(self._connection, parent_session_id, child)
