"""Append-only event stream and checkpoint readers.

Bounded/typed reads over `session_events` and `checkpoints`, plus the live ask-park scan
the expiry sweep consumes. Appends and checkpoint writes belong to `commits`, `writes`,
and the domain transactions that own their atomic boundaries.

"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..events import EventType
from ._database import _ConnectionStore, atomic_transaction
from ._rows import _decode_checkpoint, _decode_event, _decode_event_views, _decode_usage_event, _decode_waiting_ask
from ._values import Checkpoint, ProviderUsageEventRow, SessionRecord, StoredEvent, WaitingAskPark
from .session_queries import read_session

if TYPE_CHECKING:
    from ...sdk.services import EventView


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    session: SessionRecord
    checkpoint: Checkpoint | None
    events: tuple[StoredEvent, ...] | None


def read_session_snapshot(connection: sqlite3.Connection, session_id: str, *, workspace: str, events: bool) -> SessionSnapshot:
    """Read the session, checkpoint and optional history from the same committed state."""
    with atomic_transaction(connection, immediate=False):
        session = read_session(connection, session_id)
        if session.workspace != workspace:
            raise ValueError("session belongs to another workspace")
        return SessionSnapshot(session, read_checkpoint(connection, session_id), _read_events(connection, session_id) if events else None)


def read_checkpoint(connection: sqlite3.Connection, session_id: str) -> Checkpoint | None:
    row = connection.execute(
        "SELECT kind, revision_id, run_id, last_event_sequence, payload_json FROM checkpoints WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return None if row is None else _decode_checkpoint(row)


def _read_events(
    connection: sqlite3.Connection, session_id: str, after_sequence: int = 0, limit: int | None = None, until_sequence: int | None = None
) -> tuple[StoredEvent, ...]:
    if until_sequence is not None and until_sequence <= after_sequence:
        return ()
    sql = """
        SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
        FROM session_events
        WHERE session_id = ? AND sequence > ?
    """
    params: list[object] = [session_id, after_sequence]
    if until_sequence is not None:
        sql += " AND sequence <= ?"
        params.append(until_sequence)
    sql += " ORDER BY sequence ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, limit))
    cursor = connection.execute(sql, tuple(params))
    return tuple(_decode_event(row) for row in cursor)


_EVENT_CACHE_MAX_SESSIONS = 16
_EVENT_CACHE_MAX_EVENTS = 8192


class _EventStreamMixin(_ConnectionStore):
    """Event-stream and checkpoint reads over the store's immutable append log."""

    def _sync_event_cache_version(self) -> None:
        if self._is_memory:
            return
        version = int(self._connection.execute("PRAGMA data_version").fetchone()[0])
        if version != self._event_cache_data_version:
            self._event_cache.clear()
            self._event_cache_events = 0
            self._event_cache_data_version = version

    def _extend_event_cache(self, session_id: str, cached: list[StoredEvent] | None, rows: tuple[StoredEvent, ...]) -> None:
        expected = 1 if cached is None else len(cached) + 1
        count = 0
        for event in rows:
            if event.sequence != expected + count:
                break
            count += 1
        if count == 0:
            return
        if cached is None:
            take = min(count, _EVENT_CACHE_MAX_EVENTS)
            self._event_cache[session_id] = list(rows[:take])
            self._event_cache_events += take
        else:
            take = min(count, _EVENT_CACHE_MAX_EVENTS - len(cached))
            if take <= 0:
                return
            cached.extend(rows[:take])
            self._event_cache.move_to_end(session_id)
            self._event_cache_events += take
        while len(self._event_cache) > _EVENT_CACHE_MAX_SESSIONS or self._event_cache_events > _EVENT_CACHE_MAX_EVENTS:
            oldest_id, oldest_events = next(iter(self._event_cache.items()))
            if oldest_id == session_id:
                break
            self._event_cache.popitem(last=False)
            self._event_cache_events -= len(oldest_events)

    def events(
        self,
        session_id: str,
        after_sequence: int = 0,
        limit: int | None = None,
        *,
        until_sequence: int | None = None,
    ) -> tuple[StoredEvent, ...]:
        """Fetch stored events for a session in `(after_sequence, until_sequence]`, optionally limited."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            if until_sequence is not None and until_sequence <= after_sequence:
                return ()
            if after_sequence < 0:
                return _read_events(self._connection, session_id, after_sequence, limit, until_sequence)
            self._sync_event_cache_version()
            effective_limit = None if limit is None else max(1, limit)
            cached = self._event_cache.get(session_id)
            if cached is None:
                rows = _read_events(self._connection, session_id, after_sequence, limit, until_sequence)
                if after_sequence == 0 and rows:
                    self._extend_event_cache(session_id, None, rows)
                return rows
            self._event_cache.move_to_end(session_id)
            cached_len = len(cached)
            if after_sequence > cached_len:
                return _read_events(self._connection, session_id, after_sequence, limit, until_sequence)
            if after_sequence == cached_len:
                extra = _read_events(self._connection, session_id, cached_len, limit, until_sequence)
                if extra:
                    self._extend_event_cache(session_id, cached, extra)
                return extra
            hi = cached_len if until_sequence is None else min(cached_len, until_sequence)
            if effective_limit is not None:
                hi = min(hi, after_sequence + effective_limit)
            if (until_sequence is not None and until_sequence <= cached_len) or (
                effective_limit is not None and after_sequence + effective_limit <= cached_len
            ):
                return tuple(cached[after_sequence:hi])
            prefix = cached[after_sequence:hi]
            remaining = None if effective_limit is None else effective_limit - len(prefix)
            extra = _read_events(self._connection, session_id, cached_len, remaining, until_sequence)
            if extra:
                self._extend_event_cache(session_id, cached, extra)
            return (*prefix, *extra)

    def latest_run_outcome(self, session_id: str, run_id: str, *, after_sequence: int) -> StoredEvent | None:
        """Read the latest terminal/resumed fact, not projected intervening history."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            row = self._connection.execute(
                """
                SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                FROM session_events
                WHERE session_id = ? AND run_id = ? AND sequence > ?
                  AND event_type IN (?, ?, ?, ?)
                ORDER BY sequence DESC LIMIT 1
                """,
                (session_id, run_id, after_sequence, EventType.RUN_COMPLETED, EventType.RUN_FAILED, EventType.RUN_INTERRUPTED, EventType.RUN_RESUMED),
            ).fetchone()
            return None if row is None else _decode_event(row)

    def event_views(self, session_id: str, *, after_sequence: int, limit: int, payload_budget: int | None) -> tuple[EventView, ...]:
        """Read a bounded page. Omit bodies that cannot fit even on an empty page."""
        payload = "NULL" if payload_budget is None else "CASE WHEN payload_bytes <= :budget THEN payload_json END"
        with self._lock:
            self._check_open()
            self.session(session_id)
            rows = self._connection.execute(
                f"""
                SELECT sequence, event_type, run_id, revision_id, source, actor, payload_bytes, {payload}
                FROM session_events
                WHERE session_id = :session AND sequence > :after
                ORDER BY sequence LIMIT :limit
                """,
                {"session": session_id, "after": after_sequence, "limit": limit, "budget": payload_budget},
            )
            return _decode_event_views(rows, payload_budget=payload_budget)

    def tail_window(self, session_id: str, *, after_sequence: int = 0, tail_limit: int, through_sequence: int | None = None) -> tuple[int, int]:
        """Return the newest durable window, optionally bounded to an already captured tip."""
        if type(tail_limit) is not int or tail_limit < 1:
            raise ValueError("tail_limit must be a positive integer")
        progress_type = EventType.PROVIDER_PROGRESS.value
        with self._lock:
            self._check_open()
            row = self.session(session_id)
            tip = row.last_event_sequence if through_sequence is None else through_sequence
            rows = self._connection.execute(
                """
                SELECT sequence
                FROM session_events
                WHERE session_id = ? AND sequence > ? AND sequence <= ? AND event_type != ?
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (session_id, after_sequence, tip, progress_type, tail_limit),
            ).fetchall()
            if len(rows) < tail_limit:
                return after_sequence, 0
            cutoff_sequence = int(rows[-1][0])
            count_row = self._connection.execute(
                """
                SELECT COUNT(*)
                FROM session_events
                WHERE session_id = ? AND sequence > ? AND sequence < ? AND event_type != ?
                """,
                (session_id, after_sequence, cutoff_sequence, progress_type),
            ).fetchone()
            skipped = int(count_row[0]) if count_row is not None else 0
            return (cutoff_sequence - 1 if skipped > 0 else after_sequence), skipped

    def recent_user_prompts(self, session_id: str, *, until_sequence: int, limit: int = 100) -> tuple[str, ...]:
        """Return recent submitted and cancelled-but-unsent prompts in chronological order."""
        if until_sequence <= 0 or limit < 1:
            return ()
        with self._lock:
            self._check_open()
            self.session(session_id)
            rows = self._connection.execute(
                """
                SELECT CASE event_type WHEN ? THEN json_extract(payload_json, '$.prompt')
                       ELSE json_extract(payload_json, '$.content') END
                FROM session_events
                WHERE session_id = ? AND event_type IN (?, ?) AND sequence <= ?
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (EventType.FOLLOWUP_CANCELLED, session_id, EventType.USER_MESSAGE, EventType.FOLLOWUP_CANCELLED, until_sequence, limit),
            ).fetchall()
            return tuple(str(row[0]).strip() for row in reversed(rows) if isinstance(row[0], str) and row[0].strip())

    def latest_model_turn_before(self, session_id: str, *, until_sequence: int) -> StoredEvent | None:
        """Return the newest committed ``MODEL_TURN`` event at or before ``until_sequence``."""
        if until_sequence <= 0:
            return None
        with self._lock:
            self._check_open()
            self.session(session_id)
            row = self._connection.execute(
                """
                SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                FROM session_events
                WHERE session_id = ? AND event_type = ? AND sequence <= ?
                ORDER BY sequence DESC
                LIMIT 1
                """,
                (session_id, EventType.MODEL_TURN, until_sequence),
            ).fetchone()
            return None if row is None else _decode_event(row)

    def latest_event(self, session_id: str, event_type: str, run_id: str | None = None) -> StoredEvent | None:
        """Newest event of one type (optionally one run), or None when absent."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            if run_id is None:
                row = self._connection.execute(
                    """
                    SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                    FROM session_events
                    WHERE session_id = ? AND event_type = ?
                    ORDER BY sequence DESC
                    LIMIT 1
                    """,
                    (session_id, event_type),
                ).fetchone()
            else:
                row = self._connection.execute(
                    """
                    SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                    FROM session_events
                    WHERE session_id = ? AND event_type = ? AND run_id = ?
                    ORDER BY sequence DESC
                    LIMIT 1
                    """,
                    (session_id, event_type, run_id),
                ).fetchone()
            if row is None:
                return None
            return _decode_event(row)

    def events_by_types(
        self,
        session_id: str,
        types: Sequence[str],
        after_sequence: int = 0,
        limit: int | None = None,
        *,
        until_sequence: int | None = None,
    ) -> tuple[StoredEvent, ...]:
        """Events of the given types in ascending sequence order, optionally ranged."""
        if not types:
            return ()
        with self._lock:
            self._check_open()
            self.session(session_id)
            if until_sequence is not None and until_sequence <= after_sequence:
                return ()
            placeholders = ", ".join("?" for _ in types)
            sql = f"""
                SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                FROM session_events
                WHERE session_id = ? AND event_type IN ({placeholders}) AND sequence > ?
                """
            params: list[object] = [session_id, *types, after_sequence]
            if until_sequence is not None:
                sql += " AND sequence <= ?"
                params.append(until_sequence)
            sql += " ORDER BY sequence ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(1, limit))
            cursor = self._connection.execute(sql, tuple(params))
            return tuple(_decode_event(row) for row in cursor.fetchall())

    def deferred_tool_events(
        self,
        session_id: str,
        *,
        until_sequence: int | None = None,
    ) -> tuple[StoredEvent, ...]:
        """Read only events relevant to deferred tool reconciliation and pending checks."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            if until_sequence is not None and until_sequence <= 0:
                return ()
            first_sql = "SELECT sequence FROM session_events WHERE session_id = ? AND event_type = ?"
            first_params: list[object] = [session_id, EventType.TOOL_DEFERRED.value]
            if until_sequence is not None:
                first_sql += " AND sequence <= ?"
                first_params.append(until_sequence)
            first_sql += " ORDER BY sequence ASC LIMIT 1"
            first_row = self._connection.execute(first_sql, tuple(first_params)).fetchone()
            if first_row is None:
                return ()
            min_seq = int(first_row[0])
            sql = """
                SELECT session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json
                FROM session_events
                WHERE session_id = ?
                  AND event_type IN (?, ?, ?, ?, ?)
                  AND sequence >= ?
                  AND (
                      event_type IN (?, ?)
                      OR (event_type IN (?, ?) AND json_type(payload_json, '$.deferred') = 'true')
                      OR (event_type = ? AND json_type(payload_json, '$.deferred_request_id') = 'text')
                  )
            """
            params: list[object] = [
                session_id,
                EventType.TOOL_DEFERRED.value,
                EventType.TOOL_DEFERRED_CANCELLED.value,
                EventType.TOOL_COMPLETED.value,
                EventType.TOOL_INTERRUPTED.value,
                EventType.RUN_INTERRUPTED.value,
                min_seq,
                EventType.TOOL_DEFERRED.value,
                EventType.TOOL_DEFERRED_CANCELLED.value,
                EventType.TOOL_COMPLETED.value,
                EventType.TOOL_INTERRUPTED.value,
                EventType.RUN_INTERRUPTED.value,
            ]
            if until_sequence is not None:
                sql += " AND sequence <= ?"
                params.append(until_sequence)
            rows = self._connection.execute(sql, tuple(params)).fetchall()
            decoded = [_decode_event(row) for row in rows]
            decoded.sort(key=lambda event: event.sequence)
            return tuple(decoded)

    def provider_usage_rows(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        until_sequence: int | None = None,
    ) -> tuple[ProviderUsageEventRow, ...]:
        """Project only token/cost/timing metadata from provider and model-query events."""
        event_types = (
            EventType.PROVIDER_INTENT,
            EventType.MODEL_TURN,
            EventType.PROVIDER_INTERRUPTED,
            EventType.MODEL_QUERY,
        )
        with self._lock:
            self._check_open()
            self.session(session_id)
            if until_sequence is not None and until_sequence <= after_sequence:
                return ()
            placeholders = ", ".join("?" for _ in event_types)
            sql = f"""
                SELECT sequence,
                       event_type,
                       json_extract(payload_json, '$.dispatch_sequence'),
                       json_extract(payload_json, '$.elapsed_ms'),
                       json_extract(payload_json, '$.cost_usd'),
                       CASE
                           WHEN event_type = ? THEN json_type(payload_json, '$.result.usage')
                           WHEN event_type = ? THEN json_type(payload_json, '$.usage')
                           ELSE NULL
                       END AS usage_type,
                       CASE
                           WHEN event_type = ? THEN json_extract(payload_json, '$.result.usage')
                           WHEN event_type = ? THEN json_extract(payload_json, '$.usage')
                           ELSE NULL
                       END AS usage_json,
                       CASE
                           WHEN event_type = ? THEN json_type(payload_json, '$.result')
                           ELSE NULL
                       END AS result_type
                FROM session_events
                WHERE session_id = ? AND event_type IN ({placeholders}) AND sequence > ?
            """
            params: list[object] = [
                EventType.MODEL_TURN,
                EventType.MODEL_QUERY,
                EventType.MODEL_TURN,
                EventType.MODEL_QUERY,
                EventType.MODEL_TURN,
                session_id,
                *event_types,
                after_sequence,
            ]
            if until_sequence is not None:
                sql += " AND sequence <= ?"
                params.append(until_sequence)
            sql += " ORDER BY sequence ASC"
            cursor = self._connection.execute(sql, tuple(params))
            return tuple(_decode_usage_event(row) for row in cursor.fetchall())

    def event_payload_bytes(self, session_id: str, after_sequence: int = 0, limit: int | None = None) -> dict[int, int]:
        """Stored canonical payload bytes by sequence for a range; no payload decode."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            if limit is not None:
                cursor = self._connection.execute(
                    """
                    SELECT sequence, payload_bytes
                    FROM session_events
                    WHERE session_id = ? AND sequence > ?
                    ORDER BY sequence ASC
                    LIMIT ?
                    """,
                    (session_id, after_sequence, max(1, limit)),
                )
            else:
                cursor = self._connection.execute(
                    """
                    SELECT sequence, payload_bytes
                    FROM session_events
                    WHERE session_id = ? AND sequence > ?
                    ORDER BY sequence ASC
                    """,
                    (session_id, after_sequence),
                )
            return {sequence: payload_bytes for (sequence, payload_bytes) in cursor.fetchall()}

    def event_type_counts(self, session_id: str) -> dict[str, int]:
        """Count committed events by type with one SQL aggregate, no payload reads."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            cursor = self._connection.execute(
                """
                SELECT event_type, COUNT(*)
                FROM session_events
                WHERE session_id = ?
                GROUP BY event_type
                """,
                (session_id,),
            )
            return {event_type: count for (event_type, count) in cursor.fetchall()}

    def checkpoint(self, session_id: str) -> Checkpoint | None:
        """Fetch the current checkpoint of a session, or None if none has been committed."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            return read_checkpoint(self._connection, session_id)

    def session_snapshot(self, session_id: str, *, workspace: str, events: bool) -> SessionSnapshot:
        with self._lock:
            self._check_open()
            return read_session_snapshot(self._connection, session_id, workspace=workspace, events=events)

    def waiting_ask_parks(self) -> tuple[WaitingAskPark, ...]:
        """Waiting sessions holding a live ask binding, from checkpoint columns only.

        Candidates for the ask-expiry sweep: no event scan, no answer resolution.
        The caller revalidates each candidate (session, binding, request, answer
        absence) under that session's lock before settling anything.
        """
        with self._lock:
            self._check_open()
            rows = self._connection.execute(
                """
                SELECT s.session_id, c.run_id, c.revision_id,
                       c.ask_sequence,
                       c.ask_request_id,
                       c.last_event_sequence
                FROM sessions s JOIN checkpoints c ON c.session_id = s.session_id
                WHERE s.status = 'waiting' AND c.run_id = s.run_id
                  AND c.kind <> 'terminal'
                  AND c.ask_request_id IS NOT NULL
                ORDER BY s.session_id ASC
                """
            ).fetchall()
            return tuple(_decode_waiting_ask(row) for row in rows)
