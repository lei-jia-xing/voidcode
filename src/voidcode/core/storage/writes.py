"""Write helpers shared by more than one storage domain.

These operations run inside a caller-held transaction and connection lock. They take
the connection explicitly so the session/event domain and the activation/state domain
use one implementation instead of each growing a private copy.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Literal

from ...sdk.json_values import canonical_json
from ...sdk.services import StateConflict
from ..events import EventType
from ._rows import _checkpoint_index_values
from ._values import (
    MAX_COMMITTED_EVENT_BYTES,
    CheckpointKind,
    EventDraft,
    StagedStateUpdate,
    StoreConflict,
    StoredEvent,
)


class StateVersionConflict(StoreConflict, StateConflict):
    """The submitted owner state was stale and nothing was committed."""


def set_window_projection_locked(
    connection: sqlite3.Connection,
    session_id: str,
    owner: str,
    *,
    covered_from_sequence: int,
    covered_to_sequence: int,
    replacement: str,
    covered_bytes: int,
    dropped_bytes: int,
    now_ms: int,
) -> None:
    """Record one verified projection; the caller already verified the session and holds the transaction."""
    now = now_ms
    connection.execute(
        """
        INSERT INTO window_projections (
            session_id, owner, covered_from_sequence, covered_to_sequence,
            replacement, covered_bytes, dropped_bytes, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (session_id) DO UPDATE SET
            owner = excluded.owner,
            covered_from_sequence = excluded.covered_from_sequence,
            covered_to_sequence = excluded.covered_to_sequence,
            replacement = excluded.replacement,
            covered_bytes = excluded.covered_bytes,
            dropped_bytes = excluded.dropped_bytes,
            created_at = excluded.created_at
        """,
        (
            session_id,
            owner,
            covered_from_sequence,
            covered_to_sequence,
            replacement,
            covered_bytes,
            dropped_bytes,
            now,
        ),
    )


def apply_state_updates_locked(
    connection: sqlite3.Connection,
    state_updates: Sequence[StagedStateUpdate],
    *,
    default_revision_id: str,
    now: int,
    session_sequences: Mapping[str, int] | None = None,
) -> None:
    """Apply owner state copies with their optimistic-concurrency obligation, inside an open transaction."""
    seen: set[tuple[str, str, str]] = set()
    for st in state_updates:
        key = (st.scope, st.scope_key, st.owner)
        if key in seen:
            raise StoreConflict(f"duplicate state update for {st.owner!r} in {st.scope}:{st.scope_key} in one commit")
        seen.add(key)
        payload_json = canonical_json(st.payload)
        actual_rev_id = st.revision_id or default_revision_id
        if st.expected_version == 0:
            new_version = 1
            try:
                connection.execute(
                    """
                    INSERT INTO plugin_state (scope, scope_key, owner, version, schema_version, revision_id, payload_json, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                    """,
                    (st.scope, st.scope_key, st.owner, st.schema_version, actual_rev_id, payload_json, now),
                )
            except sqlite3.IntegrityError as exc:
                raise StateVersionConflict(f"state already exists for owner {st.owner!r} in {st.scope}:{st.scope_key}") from exc
        else:
            new_version = st.expected_version + 1
            c = connection.execute(
                """
                UPDATE plugin_state
                SET version = version + 1, schema_version = ?, revision_id = ?, payload_json = ?, updated_at = ?
                WHERE scope = ? AND scope_key = ? AND owner = ? AND version = ?
                """,
                (st.schema_version, actual_rev_id, payload_json, now, st.scope, st.scope_key, st.owner, st.expected_version),
            )
            if c.rowcount == 0:
                raise StateVersionConflict(
                    f"state CAS conflict for {st.owner!r} in {st.scope}:{st.scope_key}: expected version {st.expected_version}"
                )
        if st.scope == "session":
            if session_sequences is not None and st.scope_key in session_sequences:
                at_sequence = session_sequences[st.scope_key]
            else:
                seq_row = connection.execute(
                    "SELECT last_event_sequence FROM sessions WHERE session_id = ?",
                    (st.scope_key,),
                ).fetchone()
                at_sequence = 0 if seq_row is None else int(seq_row[0])
            connection.execute(
                """
                INSERT INTO session_state_history (
                    session_id, owner, at_sequence, version, schema_version, revision_id, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (st.scope_key, st.owner, at_sequence, new_version, st.schema_version, actual_rev_id, payload_json, now),
            )


_MAX_SEARCH_INDEX_BYTES = 16 * 1024
_MAX_TOOL_SEARCH_INDEX_BYTES = 2 * 1024


def _tool_output_text(output: object) -> str:
    if not isinstance(output, Mapping):
        return ""
    output_type = output.get("type")
    if output_type == "text":
        text = output.get("text")
        return text.strip() if isinstance(text, str) else ""
    if output_type == "composite":
        parts = output.get("parts")
        if isinstance(parts, list):
            chunks: list[str] = []
            for part in parts:
                if isinstance(part, Mapping) and part.get("kind") == "text":
                    text = part.get("text")
                    if isinstance(text, str) and text.strip():
                        chunks.append(text.strip())
            return "\n".join(chunks)
    return ""


def _extract_tool_search_text(payload: Mapping[str, object]) -> str | None:
    pieces: list[str] = []
    call = payload.get("call")
    if isinstance(call, Mapping):
        tool_name = call.get("tool_name")
        if isinstance(tool_name, str) and tool_name:
            pieces.append(tool_name)
        args = call.get("arguments")
        if isinstance(args, Mapping):
            for key in ("path", "pattern", "query", "command", "uri"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    pieces.append(val.strip())
    result = payload.get("result")
    if isinstance(result, Mapping):
        out = _tool_output_text(result.get("output"))
        if out:
            pieces.append(out)
        else:
            error = result.get("error")
            if isinstance(error, str) and error.strip():
                pieces.append(error.strip())
    joined = "\n".join(pieces).strip()
    return joined or None


def _extract_searchable_text(event_type: str, payload: Mapping[str, object]) -> tuple[str, str] | None:
    """Return ``(role, bounded_text)`` for high-signal conversation and tool events, else ``None``."""
    raw_text: str | None = None
    role = ""
    max_bytes = _MAX_SEARCH_INDEX_BYTES
    if event_type == EventType.USER_MESSAGE:
        content = payload.get("content")
        if isinstance(content, str) and content.strip():
            role, raw_text = "user", content.strip()
    elif event_type == EventType.MODEL_TURN:
        result = payload.get("result")
        if isinstance(result, Mapping):
            output = result.get("output")
            if isinstance(output, str) and output.strip():
                role, raw_text = "assistant", output.strip()
    elif event_type == EventType.TOOL_COMPLETED:
        extracted = _extract_tool_search_text(payload)
        if extracted is not None:
            role, raw_text, max_bytes = "tool", extracted, _MAX_TOOL_SEARCH_INDEX_BYTES
    elif event_type == EventType.SESSION_REWOUND:
        summary = payload.get("branch_summary")
        if isinstance(summary, str) and summary.strip():
            role, raw_text = "system", summary.strip()
    if raw_text is None:
        return None
    encoded = raw_text.encode("utf-8")
    if len(encoded) > max_bytes:
        raw_text = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return role, raw_text


def record_event_indexes(
    connection: sqlite3.Connection,
    session_id: str,
    event_type: str,
    payload: Mapping[str, object],
    now: int,
    *,
    sequence: int | None = None,
) -> None:
    """Mirror indexable event keys and FTS5 conversation text into side tables."""
    if event_type == EventType.ASK_ANSWERED:
        request_id = payload.get("request_id")
        if isinstance(request_id, str) and request_id:
            connection.execute(
                "INSERT OR IGNORE INTO ask_answers (session_id, request_id, created_at) VALUES (?, ?, ?)",
                (session_id, request_id, now),
            )
    elif event_type == EventType.CONTINUATION_STARTED:
        continuation_id = payload.get("continuation_id")
        if isinstance(continuation_id, str) and continuation_id:
            connection.execute(
                "INSERT OR IGNORE INTO continuation_starts (session_id, continuation_id, created_at) VALUES (?, ?, ?)",
                (session_id, continuation_id, now),
            )
    if sequence is not None:
        searchable = _extract_searchable_text(event_type, payload)
        if searchable is not None:
            role, body = searchable
            connection.execute(
                "INSERT INTO session_search_fts (session_id, sequence, role, body) VALUES (?, ?, ?, ?)",
                (session_id, sequence, role, body),
            )


def write_checkpoint_locked(
    connection: sqlite3.Connection,
    session_id: str,
    *,
    kind: CheckpointKind,
    revision_id: str,
    run_id: str,
    sequence: int,
    payload: Mapping[str, object],
    now: int,
) -> None:
    """Publish a cursor and its lookup columns together."""
    connection.execute(
        """
        INSERT INTO checkpoints (
            session_id, kind, revision_id, run_id, last_event_sequence, payload_json,
            root_id, approval_sequence, ask_sequence, ask_request_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (session_id) DO UPDATE SET
            kind = excluded.kind,
            revision_id = excluded.revision_id,
            run_id = excluded.run_id,
            last_event_sequence = excluded.last_event_sequence,
            payload_json = excluded.payload_json,
            root_id = excluded.root_id,
            approval_sequence = excluded.approval_sequence,
            ask_sequence = excluded.ask_sequence,
            ask_request_id = excluded.ask_request_id,
            updated_at = excluded.updated_at
        """,
        (session_id, kind.value, revision_id, run_id, sequence, canonical_json(payload), *_checkpoint_index_values(payload), now),
    )


def insert_session_event_locked(
    connection: sqlite3.Connection,
    session_id: str,
    sequence: int,
    *,
    run_id: str,
    revision_id: str,
    draft: EventDraft,
    now: int,
) -> StoredEvent:
    """Append one session event row and its side indexes inside an open transaction."""
    payload_json = canonical_json(draft.payload)
    payload_size = len(payload_json.encode("utf-8"))
    if payload_size > MAX_COMMITTED_EVENT_BYTES:
        raise StoreConflict(
            f"session event {draft.event_type!r} payload is {payload_size} bytes, "
            f"exceeding the {MAX_COMMITTED_EVENT_BYTES}-byte committed-event bound"
        )
    connection.execute(
        """
        INSERT INTO session_events (
            session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            sequence,
            run_id,
            draft.event_type,
            draft.source,
            draft.actor,
            revision_id,
            payload_json,
            payload_size,
        ),
    )
    record_event_indexes(connection, session_id, draft.event_type, draft.payload, now, sequence=sequence)
    return StoredEvent(
        session_id=session_id,
        sequence=sequence,
        run_id=run_id,
        event_type=draft.event_type,
        source=draft.source,
        actor=draft.actor,
        revision_id=revision_id,
        payload=draft.payload,
    )


def event_stop_cause_locked(connection: sqlite3.Connection, session_id: str, sequence: int) -> object:
    """Return the recorded stop_cause for one session event inside an open transaction."""
    row = connection.execute(
        "SELECT payload_json FROM session_events WHERE session_id = ? AND sequence = ?",
        (session_id, sequence),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0])
    except TypeError, ValueError:
        return None
    return payload.get("stop_cause") if isinstance(payload, Mapping) else None


def checkpoint_logical_turn_locked(connection: sqlite3.Connection, session_id: str) -> str:
    """Logical turn recorded in the session checkpoint (``""`` when no checkpoint).

    A malformed checkpoint payload is a store conflict, never a silent default:
    recovery drafts written from a guessed turn would misattribute the interruption.
    """
    row = connection.execute(
        "SELECT payload_json FROM checkpoints WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return ""
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise StoreConflict(f"checkpoint for session {session_id!r} is malformed") from exc
    if not isinstance(payload, Mapping):
        raise StoreConflict(f"checkpoint for session {session_id!r} is not an object")
    turn = payload.get("logical_turn")
    if turn is None:
        return ""
    if not isinstance(turn, str):
        raise StoreConflict(f"checkpoint for session {session_id!r} has a non-string logical_turn")
    return turn


def interrupted_terminal_status(stop_cause: object) -> Literal["cancelled", "failed"]:
    """Map an interruption stop_cause onto a durable terminal status."""
    return "cancelled" if stop_cause in ("user_stop", "owner_cancel") else "failed"
