"""Session read projections and list queries."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from ...sdk.services import SessionInfo
from ..events import EventType
from ._database import _ConnectionStore
from ._rows import _decode_event, _decode_session, _decode_session_info
from ._values import SessionRecord, StoredEvent

_META_BATCH_SIZE = 500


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


class _SessionQueriesMixin(_ConnectionStore):
    """Session summaries, event projections, and joined reads."""

    def session_metas(self, session_ids: Sequence[str]) -> dict[str, tuple[str | None, int | None, int | None]]:
        """Batch-project (summary, created_at, updated_at) for many sessions via index seek."""
        ordered_unique = list(dict.fromkeys(session_ids))
        if not ordered_unique:
            return {}
        results: dict[str, tuple[str | None, int | None, int | None]] = {}
        with self._lock:
            self._check_open()
            for start in range(0, len(ordered_unique), _META_BATCH_SIZE):
                chunk = ordered_unique[start : start + _META_BATCH_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                rows = self._connection.execute(
                    f"""
                    SELECT s.session_id,
                           s.created_at,
                           s.updated_at,
                           (
                               SELECT e.payload_json
                               FROM session_events e
                               WHERE e.session_id = s.session_id AND e.event_type = ?
                               ORDER BY e.sequence ASC
                               LIMIT 1
                           ) AS first_user_payload
                    FROM sessions s
                    WHERE s.session_id IN ({placeholders})
                    """,
                    (EventType.USER_MESSAGE, *chunk),
                ).fetchall()
                for row in rows:
                    sid, created_at, updated_at, raw_payload = row
                    results[str(sid)] = (_extract_summary(raw_payload), int(created_at), int(updated_at))
        return results

    def session_meta(self, session_id: str) -> tuple[str | None, int | None, int | None]:
        """Project summary (first user message), created_at, and updated_at for one session."""
        return self.session_metas((session_id,)).get(session_id, (None, None, None))

    def session_fork_origins(self, session_ids: Sequence[str]) -> dict[str, tuple[str, int]]:
        """Batch-project ``(source_session_id, through_sequence)`` for rewound sessions."""
        ordered_unique = list(dict.fromkeys(session_ids))
        if not ordered_unique:
            return {}
        results: dict[str, tuple[str, int]] = {}
        with self._lock:
            self._check_open()
            for start in range(0, len(ordered_unique), _META_BATCH_SIZE):
                chunk = ordered_unique[start : start + _META_BATCH_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                rows = self._connection.execute(
                    f"""
                    SELECT session_id, payload_json
                    FROM session_events
                    WHERE session_id IN ({placeholders})
                      AND event_type = ?
                    ORDER BY session_id ASC, sequence ASC
                    """,
                    (*chunk, EventType.SESSION_REWOUND),
                ).fetchall()
                for row in rows:
                    sid, raw_payload = row
                    sid_str = str(sid)
                    if sid_str in results:
                        continue
                    try:
                        payload = json.loads(raw_payload)
                    except ValueError, OSError:
                        continue
                    if not isinstance(payload, Mapping):
                        continue
                    source_id = payload.get("source_session_id")
                    through_seq = payload.get("through_sequence")
                    if isinstance(source_id, str) and source_id and type(through_seq) is int and through_seq >= 0:
                        results[sid_str] = (source_id, through_seq)
        return results

    def session_fork_origin(self, session_id: str) -> tuple[str, int] | None:
        """Project ``(source_session_id, through_sequence)`` for one rewound session, if forked."""
        return self.session_fork_origins((session_id,)).get(session_id)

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
                """
                SELECT s.session_id, s.workspace, s.status, s.active_revision_id, s.run_id,
                       s.turn, s.last_event_sequence, s.parent_session_id, s.root_session_id,
                       s.depth, s.tool_allowlist_json, a.payload_json, r.budget, r.reserved,
                       b.owner, b.since_sequence, b.max_input_tokens, b.max_output_tokens,
                       b.max_total_tokens, b.max_cost_usd, b.max_elapsed_seconds
                FROM sessions s
                LEFT JOIN checkpoints c ON c.session_id = s.session_id AND c.run_id = s.run_id
                LEFT JOIN session_events a ON a.session_id = s.session_id
                    AND a.sequence = c.approval_sequence
                    AND c.kind = 'approval_wait' AND a.event_type = ?
                LEFT JOIN root_budgets r ON r.root_id = c.root_id
                LEFT JOIN session_budgets b ON b.session_id = s.session_id AND b.owner = ?
                WHERE s.session_id = ?
                """,
                (EventType.APPROVAL_REQUESTED, owner, session_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown session: {session_id}")
            return _decode_session_info(row)

    def sessions(self, workspace: str | None = None, limit: int | None = 100) -> tuple[SessionRecord, ...]:
        """Fetch sessions, optionally filtered by workspace, ordered by updated_at descending.

        ``limit=None`` is the explicit complete-scan form used by startup publication recovery;
        ordinary callers keep the bounded default.
        """
        with self._lock:
            self._check_open()
            capped_limit = None if limit is None else max(1, limit)
            if workspace is not None:
                sql = """
                    SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
                           parent_session_id, root_session_id, depth, tool_allowlist_json
                    FROM sessions
                    WHERE workspace = ?
                    ORDER BY updated_at DESC
                """
                params: tuple[object, ...] = (workspace,)
            else:
                sql = """
                    SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence,
                           parent_session_id, root_session_id, depth, tool_allowlist_json
                    FROM sessions
                    ORDER BY updated_at DESC
                """
                params = ()
            if capped_limit is not None:
                sql += " LIMIT ?"
                params = (*params, capped_limit)
            cursor = self._connection.execute(sql, params)
            return tuple(_decode_session(row) for row in cursor.fetchall())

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
                           parent_session_id, root_session_id, depth, tool_allowlist_json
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
                           parent_session_id, root_session_id, depth, tool_allowlist_json
                    FROM sessions
                    WHERE workspace = ? AND session_id > ?
                    ORDER BY session_id ASC
                    LIMIT ?
                    """,
                    (workspace, after_session_id, limit),
                )
            return tuple(_decode_session(row) for row in cursor.fetchall())
