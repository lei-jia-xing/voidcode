"""Session/lineage storage domain.

Session rows, delegated-child creation, and approval policies. Session read projections and
the session list live in `session_queries`; event-stream reads live in `event_stream`;
atomic event/checkpoint commits live in `commits`.

"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from uuid import uuid4

from ...sdk.json_values import own_json_object
from ..events import EventType
from ._database import _ConnectionStore
from ._rows import _decode_session
from ._values import (
    MAX_CHILD_LABEL_BYTES,
    ApprovalPolicyRecord,
    CheckpointKind,
    EventDraft,
    FencedSubtree,
    ForkChildSpec,
    ForkPreparedStateSpec,
    SessionRecord,
    SessionStatus,
    StagedStateUpdate,
    StoreConflict,
    StoredValueError,
    canonical_json,
)
from .writes import apply_state_updates_locked, insert_session_event_locked, read_session, record_event_indexes, set_window_projection_locked


def _decode_approval_policy_grant(payload: dict[str, object], *, sequence: int) -> ApprovalPolicyRecord:
    """Strictly decode one grant payload; anything malformed is a stored-value error."""

    def _required_str(field: str) -> str:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            raise StoredValueError(f"approval policy grant at sequence {sequence} has invalid {field}", field=field, value=value)
        return value

    def _optional_str(field: str) -> str | None:
        value = payload.get(field)
        if value is None:
            return None
        if not isinstance(value, str):
            raise StoredValueError(f"approval policy grant at sequence {sequence} has invalid {field}", field=field, value=value)
        return value

    created_raw = payload.get("created_at", sequence)
    if type(created_raw) is not int:
        raise StoredValueError(f"approval policy grant at sequence {sequence} has invalid created_at", field="created_at", value=created_raw)
    pattern = _optional_str("pattern")
    if pattern is not None and not pattern:
        raise StoredValueError(f"approval policy grant at sequence {sequence} has invalid pattern", field="pattern", value=pattern)
    return ApprovalPolicyRecord(
        rule_id=_required_str("rule_id"),
        tool_name=_required_str("tool_name"),
        pattern=pattern,
        definition_digest=_optional_str("definition_digest"),
        target_id=_optional_str("target_id"),
        created_at=created_raw,
    )


class _SessionsMixin(_ConnectionStore):
    """Session rows, lineage, and approval policies."""

    def create_session(self, session_id: str, workspace: str, revision_id: str) -> SessionRecord:
        """Create a new session pinned to the workspace's recorded revision.

        The insert takes the revision from the workspace pointer in the SAME statement and
        requires it to still be the caller's expected revision, so a session created while a
        capability activation commits can never be pinned to the generation that just moved.
        """
        now = int(time.time() * 1000)
        with self._lock:
            self._check_open()
            cursor = self._connection.execute(
                """
                INSERT INTO sessions (
                    session_id, workspace, status, active_revision_id, run_id, turn, created_at, updated_at, last_event_sequence,
                    parent_session_id, root_session_id, depth, tool_allowlist_json
                )
                SELECT ?, ?, 'idle', w.active_revision_id, NULL, 0, ?, ?, 0, NULL, ?, 0, NULL
                FROM workspace_state w
                WHERE w.workspace = ? AND w.active_revision_id = ?
                """,
                (session_id, workspace, now, now, session_id, workspace, revision_id),
            )
            if cursor.rowcount == 0:
                raise StoreConflict(f"workspace revision moved away from {revision_id!r}; retry against the current revision")
            return SessionRecord(
                session_id=session_id,
                workspace=workspace,
                status=SessionStatus.IDLE,
                active_revision_id=revision_id,
                run_id=None,
                turn=0,
                last_event_sequence=0,
                root_session_id=session_id,
            )

    def create_child_session(
        self,
        session_id: str,
        workspace: str,
        revision_id: str,
        *,
        parent_session_id: str,
        root_session_id: str,
        depth: int,
        tool_allowlist: tuple[str, ...] | None = None,
        max_root_children: int | None = None,
        birth: Mapping[str, object] | None = None,
        caller_chain: frozenset[str] | None = None,
        admission_guard: Callable[[], bool] | None = None,
    ) -> SessionRecord:
        """Create a delegated child with its immutable action identity in the birth event."""
        if not isinstance(birth, Mapping):
            raise ValueError("child reservation requires an atomic birth record")
        root_id = birth.get("root_id")
        if not isinstance(root_id, str) or not root_id:
            raise ValueError("child birth record requires a captured root action identity")
        birth_label = birth.get("label")
        if birth_label is not None and (not isinstance(birth_label, str) or len(birth_label.encode("utf-8")) > MAX_CHILD_LABEL_BYTES):
            raise ValueError(f"child birth label must be UTF-8 text within {MAX_CHILD_LABEL_BYTES // 1024} KiB")
        now = int(time.time() * 1000)
        allowlist_json = None if tool_allowlist is None else json.dumps(list(tool_allowlist))
        with self._lock:
            self._check_open()
            in_transaction = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                in_transaction = True
                parent = read_session(self._connection, parent_session_id)
                parent.require_unarchived()
                guard = self._cancel_fence_guard
                if guard is not None and caller_chain is not None:
                    fenced = guard(caller_chain, None)
                    if fenced is not None:
                        raise FencedSubtree(fenced, parent_session_id)
                if admission_guard is not None and not admission_guard():
                    raise PermissionError("calling invocation is no longer active")
                if max_root_children is not None:
                    row = self._connection.execute(
                        "SELECT COUNT(*) FROM sessions WHERE root_session_id = ? AND parent_session_id IS NOT NULL",
                        (root_session_id,),
                    ).fetchone()
                    if row is not None:
                        (spawned,) = row
                        if spawned >= max_root_children:
                            raise ValueError("delegation spawn budget exhausted for this chain")
                cursor = self._connection.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workspace, status, active_revision_id, run_id, turn, created_at, updated_at, last_event_sequence,
                        parent_session_id, root_session_id, depth, tool_allowlist_json
                    )
                    SELECT ?, ?, 'idle', w.active_revision_id, NULL, 0, ?, ?, 0, ?, ?, ?, ?
                    FROM workspace_state w
                    WHERE w.workspace = ? AND w.active_revision_id = ?
                    """,
                    (session_id, workspace, now, now, parent_session_id, root_session_id, depth, allowlist_json, workspace, revision_id),
                )
                if cursor.rowcount == 0:
                    raise StoreConflict(f"workspace revision moved away from {revision_id!r}; retry against the current revision")
                if birth is not None:
                    birth_payload = dict(own_json_object(birth))
                    birth_payload["eligible_owners"] = []
                    insert_session_event_locked(
                        self._connection,
                        session_id,
                        1,
                        run_id="",
                        revision_id=revision_id,
                        draft=EventDraft(EventType.CHILD_RESERVED, "core", "plugin", birth_payload),
                        now=now,
                    )
                    self._connection.execute(
                        "UPDATE sessions SET last_event_sequence = 1, updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                    if birth_payload.get("readonly") is True:
                        # The birth stance lands in the same transaction as the row: no window
                        # exists where a read-only child runs without its core overlay.
                        self._connection.execute(
                            """
                            INSERT INTO session_overlays (session_id, owner, tier, created_at, updated_at)
                            VALUES (?, 'core', 'read-only', ?, ?)
                            ON CONFLICT (session_id, owner) DO NOTHING
                            """,
                            (session_id, now, now),
                        )
                if in_transaction:
                    self._connection.execute("COMMIT")
                    in_transaction = False
            except Exception:
                if in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
            return SessionRecord(
                session_id=session_id,
                workspace=workspace,
                status=SessionStatus.IDLE,
                active_revision_id=revision_id,
                run_id=None,
                turn=0,
                last_event_sequence=1 if birth is not None else 0,
                root_session_id=root_session_id,
                parent_session_id=parent_session_id,
                depth=depth,
                tool_allowlist=tool_allowlist,
            )

    def session(self, session_id: str) -> SessionRecord:
        """Fetch session metadata by session ID."""
        with self._lock:
            self._check_open()
            return read_session(self._connection, session_id)

    def set_session_archived(self, session_id: str, *, workspace: str, archived: bool) -> SessionRecord:
        """Atomically update a branch and record the change on its root stream."""
        with self._lock:
            self._check_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                session = read_session(self._connection, session_id)
                if session.workspace != workspace:
                    raise ValueError("session belongs to another workspace")
                if session.parent_session_id is not None:
                    raise ValueError(f"archive this branch at its root session {session.root_session_id!r}")
                if (session.archived_at is not None) == archived:
                    self._connection.execute("COMMIT")
                    return session
                if archived:
                    busy = self._connection.execute(
                        """
                        SELECT s.session_id FROM sessions s
                        WHERE s.root_session_id = ? AND (
                            s.status IN ('running', 'waiting')
                            OR EXISTS (SELECT 1 FROM continuations c WHERE c.session_id = s.session_id AND c.status = 'claimed')
                            OR EXISTS (SELECT 1 FROM wakeups w WHERE w.session_id = s.session_id AND w.status = 'claimed')
                            OR EXISTS (SELECT 1 FROM background_actions b WHERE b.session_id = s.session_id AND b.status = 'claimed')
                        ) LIMIT 1
                        """,
                        (session_id,),
                    ).fetchone()
                    if busy is not None:
                        raise StoreConflict(f"session {busy[0]!r} has active work; settle it before archiving")
                now = int(time.time() * 1000)
                archived_at = now if archived else None
                sequence = session.last_event_sequence + 1
                if not archived:
                    self._connection.execute("UPDATE sessions SET archived_at = NULL WHERE root_session_id = ?", (session_id,))
                insert_session_event_locked(
                    self._connection,
                    session_id,
                    sequence,
                    run_id=session.run_id or "",
                    revision_id=session.active_revision_id,
                    draft=EventDraft(
                        EventType.SESSION_ARCHIVED if archived else EventType.SESSION_UNARCHIVED,
                        "core",
                        "user",
                        {"session_id": session_id, "changed_at": now},
                    ),
                    now=now,
                )
                if archived:
                    self._connection.execute("UPDATE sessions SET archived_at = ? WHERE root_session_id = ?", (archived_at, session_id))
                self._connection.execute(
                    "UPDATE sessions SET last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
                    (sequence, now, session_id),
                )
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            return replace(session, archived_at=archived_at, last_event_sequence=sequence)

    def descendant_sessions(self, session_id: str) -> tuple[SessionRecord, ...]:
        """Every transitive descendant of one session, in stable creation order."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            cursor = self._connection.execute(
                """
                WITH RECURSIVE subtree(session_id) AS (
                    SELECT session_id FROM sessions WHERE parent_session_id = ?
                    UNION
                    SELECT s.session_id FROM sessions s JOIN subtree t ON s.parent_session_id = t.session_id
                )
                SELECT s.session_id, s.workspace, s.status, s.active_revision_id, s.run_id, s.turn,
                       s.last_event_sequence, s.parent_session_id, s.root_session_id, s.depth, s.tool_allowlist_json, s.archived_at
                FROM sessions s JOIN subtree t ON s.session_id = t.session_id
                ORDER BY s.insertion_order ASC
                """,
                (session_id,),
            )
            return tuple(_decode_session(row) for row in cursor.fetchall())

    def descendant_timestamps(self, session_id: str) -> dict[str, tuple[int, int]]:
        """Return `(created_at, updated_at)` millisecond timestamps for transitive descendants."""
        with self._lock:
            self._check_open()
            self.session(session_id)
            cursor = self._connection.execute(
                """
                WITH RECURSIVE subtree(session_id) AS (
                    SELECT session_id FROM sessions WHERE parent_session_id = ?
                    UNION
                    SELECT s.session_id FROM sessions s JOIN subtree t ON s.parent_session_id = t.session_id
                )
                SELECT s.session_id, s.created_at, s.updated_at
                FROM sessions s JOIN subtree t ON s.session_id = t.session_id
                """,
                (session_id,),
            )
            return {str(row[0]): (int(row[1]), int(row[2])) for row in cursor.fetchall()}

    def approval_policies(self, session_id: str) -> list[ApprovalPolicyRecord]:
        """Active approval policies, folded strictly from the grant/revoke event stream.

        Malformed policy events are stored-value errors, never silent skips: a
        malformed revoke that vanished would leave a granted policy active forever.
        """
        with self._lock:
            self._check_open()
            self.session(session_id)
            cursor = self._connection.execute(
                """
                SELECT event_type, payload_json, sequence
                FROM session_events
                WHERE session_id = ? AND event_type IN (?, ?)
                ORDER BY sequence ASC
                """,
                (session_id, EventType.APPROVAL_POLICY_GRANTED, EventType.APPROVAL_POLICY_REVOKED),
            )
            active: dict[str, ApprovalPolicyRecord] = {}
            for event_type, payload_json, sequence in cursor.fetchall():
                try:
                    payload = json.loads(payload_json)
                except (TypeError, ValueError) as exc:
                    raise StoredValueError(
                        f"approval policy event at sequence {sequence} has malformed JSON", field="payload", value=payload_json
                    ) from exc
                if not isinstance(payload, dict):
                    raise StoredValueError(f"approval policy event at sequence {sequence} is not an object", field="payload", value=payload)
                if event_type == EventType.APPROVAL_POLICY_GRANTED:
                    record = _decode_approval_policy_grant(payload, sequence=sequence)
                    active[record.rule_id] = record
                else:
                    rule_id = payload.get("rule_id")
                    if not isinstance(rule_id, str) or not rule_id:
                        raise StoredValueError(f"approval policy revoke at sequence {sequence} has no valid rule_id", field="rule_id", value=rule_id)
                    active.pop(rule_id, None)
            return list(active.values())

    def revoke_approval_policy(self, session_id: str, rule_id: str, *, revision_id: str) -> bool:
        """Revoke an active approval policy by committing an APPROVAL_POLICY_REVOKED event."""
        with self._lock:
            self._check_open()
            policies = self.approval_policies(session_id)
            if not any(p.rule_id == rule_id for p in policies):
                return False
            session = self.session(session_id)
            self.commit_staged(
                session_id,
                expected_sequence=session.last_event_sequence,
                expected_run_id=session.run_id,
                run_id=session.run_id or uuid4().hex,
                revision_id=revision_id,
                events=(
                    EventDraft(
                        EventType.APPROVAL_POLICY_REVOKED,
                        "client",
                        "user",
                        {"rule_id": rule_id},
                    ),
                ),
                status=session.status,
            )
            return True

    def _fork_single_session_locked(
        self,
        *,
        source_session_id: str,
        new_session_id: str,
        workspace: str,
        revision_id: str,
        through_sequence: int,
        rewound_user_sequence: int | None,
        turn_count: int,
        expected_last_event_sequence: int,
        parent_session_id: str | None,
        root_session_id: str,
        depth: int,
        status: SessionStatus,
        run_id: str | None,
        prepared_states: Sequence[ForkPreparedStateSpec],
        now: int,
    ) -> SessionRecord:
        """Validate and copy one session prefix plus prepared states inside an open transaction."""
        source_row = read_session(self._connection, source_session_id)
        if source_row.workspace != workspace:
            raise ValueError("session belongs to another workspace")
        source_row.require_unarchived()
        if source_row.status is SessionStatus.RUNNING:
            raise ValueError("cannot rewind a running session; cancel the active run first")
        if parent_session_id is not None and source_row.status is SessionStatus.WAITING:
            raise ValueError(f"cannot rewind waiting child session {source_session_id!r}; cancel active work first")
        if source_row.last_event_sequence != expected_last_event_sequence:
            raise StoreConflict("session advanced while preparing rewind; retry")
        if through_sequence > source_row.last_event_sequence:
            raise ValueError(f"rewind sequence {through_sequence} exceeds session tip {source_row.last_event_sequence}")

        rows = (
            self._connection.execute(
                """
                SELECT sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes
                FROM session_events
                WHERE session_id = ? AND sequence <= ?
                ORDER BY sequence ASC
                """,
                (source_session_id, through_sequence),
            ).fetchall()
            if through_sequence > 0
            else []
        )
        if len(rows) != through_sequence:
            raise StoreConflict(f"source session {source_session_id!r} has missing events before sequence {through_sequence}")
        allowlist_json = None if source_row.tool_allowlist is None else json.dumps(list(source_row.tool_allowlist))
        try:
            self._connection.execute(
                """
                INSERT INTO sessions (
                    session_id, workspace, status, active_revision_id, run_id, turn, created_at, updated_at, last_event_sequence,
                    parent_session_id, root_session_id, depth, tool_allowlist_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_session_id,
                    workspace,
                    status.value,
                    revision_id,
                    run_id,
                    turn_count,
                    now,
                    now,
                    through_sequence + 1,
                    parent_session_id,
                    root_session_id,
                    depth,
                    allowlist_json,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"session {new_session_id!r} already exists") from exc

        birth_root_id: str | None = None
        for expected_seq, row in enumerate(rows, start=1):
            seq, ev_run_id, ev_type, src, actor, ev_rev_id, payload_json, payload_bytes = row
            if int(seq) != expected_seq:
                raise StoreConflict(f"source session {source_session_id!r} has non-contiguous sequence {seq}")
            self._connection.execute(
                """
                INSERT INTO session_events (
                    session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (new_session_id, expected_seq, ev_run_id, ev_type, src, actor, ev_rev_id, payload_json, payload_bytes),
            )
            if ev_type == EventType.CHILD_RESERVED and seq == 1:
                decoded_birth = json.loads(payload_json)
                if isinstance(decoded_birth, Mapping) and isinstance(decoded_birth.get("root_id"), str):
                    birth_root_id = str(decoded_birth["root_id"])
            if ev_type in (EventType.ASK_ANSWERED, EventType.CONTINUATION_STARTED):
                decoded = json.loads(payload_json)
                if isinstance(decoded, Mapping):
                    record_event_indexes(self._connection, new_session_id, ev_type, decoded, now)
        if through_sequence > 0:
            self._connection.execute(
                """
                INSERT INTO observer_receipts (session_id, event_sequence, owner, created_at)
                SELECT ?, event_sequence, owner, created_at
                FROM observer_receipts
                WHERE session_id = ? AND event_sequence <= ?
                """,
                (new_session_id, source_session_id, through_sequence),
            )
        insert_session_event_locked(
            self._connection,
            new_session_id,
            through_sequence + 1,
            run_id="",
            revision_id=revision_id,
            draft=EventDraft(
                EventType.SESSION_REWOUND,
                "core",
                "user" if parent_session_id is None else "plugin",
                {
                    "source_session_id": source_session_id,
                    "through_sequence": through_sequence,
                    "rewound_user_sequence": rewound_user_sequence,
                },
            ),
            now=now,
        )
        proj = self._connection.execute(
            """
            SELECT owner, covered_from_sequence, covered_to_sequence, replacement, covered_bytes, dropped_bytes
            FROM window_projections
            WHERE session_id = ?
            """,
            (source_session_id,),
        ).fetchone()
        if proj is not None and int(proj[2]) <= through_sequence:
            set_window_projection_locked(
                self._connection,
                new_session_id,
                str(proj[0]),
                covered_from_sequence=int(proj[1]),
                covered_to_sequence=int(proj[2]),
                replacement=str(proj[3]),
                covered_bytes=int(proj[4]),
                dropped_bytes=int(proj[5]),
            )
        if parent_session_id is not None:
            core_overlay = self._connection.execute(
                """
                SELECT tier, model_override, reasoning_effort_override
                FROM session_overlays
                WHERE session_id = ? AND owner = 'core'
                """,
                (source_session_id,),
            ).fetchone()
            if core_overlay is not None:
                self._connection.execute(
                    """
                    INSERT INTO session_overlays (
                        session_id, owner, tier, model_override, reasoning_effort_override, created_at, updated_at
                    ) VALUES (?, 'core', ?, ?, ?, ?, ?)
                    """,
                    (new_session_id, core_overlay[0], core_overlay[1], core_overlay[2], now, now),
                )
            if run_id and status in (SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.INTERRUPTED):
                cp_payload: dict[str, object] = {"run_id": run_id}
                if birth_root_id is not None:
                    cp_payload["root_id"] = birth_root_id
                self._connection.execute(
                    """
                    INSERT INTO checkpoints (
                        session_id, kind, revision_id, run_id, last_event_sequence, payload_json,
                        root_id, approval_sequence, ask_sequence, ask_request_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                    """,
                    (
                        new_session_id,
                        CheckpointKind.TERMINAL.value,
                        revision_id,
                        run_id,
                        through_sequence + 1,
                        canonical_json(cp_payload),
                        birth_root_id,
                        now,
                    ),
                )
        if prepared_states:
            state_updates = [
                StagedStateUpdate(
                    owner=spec.owner,
                    scope="session",
                    scope_key=new_session_id,
                    payload=spec.payload,
                    expected_version=0,
                    schema_version=spec.schema_version,
                    revision_id=spec.revision_id,
                )
                for spec in prepared_states
            ]
            apply_state_updates_locked(
                self._connection,
                state_updates,
                default_revision_id=revision_id,
                now=now,
                session_sequences={new_session_id: through_sequence},
            )
        return SessionRecord(
            session_id=new_session_id,
            workspace=workspace,
            status=status,
            active_revision_id=revision_id,
            run_id=run_id,
            turn=turn_count,
            last_event_sequence=through_sequence + 1,
            parent_session_id=parent_session_id,
            root_session_id=root_session_id,
            depth=depth,
            tool_allowlist=source_row.tool_allowlist,
        )

    def fork_session_tree(
        self,
        *,
        source_session_id: str,
        new_session_id: str,
        workspace: str,
        revision_id: str,
        through_sequence: int,
        rewound_user_sequence: int | None,
        turn_count: int,
        expected_last_event_sequence: int,
        root_prepared_states: Sequence[ForkPreparedStateSpec] = (),
        children: Sequence[ForkChildSpec] = (),
    ) -> SessionRecord:
        """Atomically fork a root session prefix together with all surviving child prefixes and states."""
        if not new_session_id or new_session_id == source_session_id:
            raise ValueError("forked session id must be non-empty and distinct from source_session_id")
        if type(through_sequence) is not int or through_sequence < 0:
            raise ValueError("through_sequence must be a non-negative integer")
        if type(turn_count) is not int or turn_count < 0:
            raise ValueError("turn_count must be a non-negative integer")
        now = int(time.time() * 1000)
        with self._lock:
            self._check_open()
            in_transaction = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                in_transaction = True
                source_root = read_session(self._connection, source_session_id)
                if source_root.parent_session_id is not None:
                    raise ValueError("delegated child sessions cannot be rewound directly")
                rev_row = self._connection.execute(
                    "SELECT 1 FROM workspace_state WHERE workspace = ? AND active_revision_id = ?",
                    (workspace, revision_id),
                ).fetchone()
                if rev_row is None:
                    raise StoreConflict(f"workspace revision moved away from {revision_id!r}; retry against the current revision")
                root_record = self._fork_single_session_locked(
                    source_session_id=source_session_id,
                    new_session_id=new_session_id,
                    workspace=workspace,
                    revision_id=revision_id,
                    through_sequence=through_sequence,
                    rewound_user_sequence=rewound_user_sequence,
                    turn_count=turn_count,
                    expected_last_event_sequence=expected_last_event_sequence,
                    parent_session_id=None,
                    root_session_id=new_session_id,
                    depth=0,
                    status=SessionStatus.IDLE,
                    run_id=None,
                    prepared_states=root_prepared_states,
                    now=now,
                )
                for child_spec in children:
                    self._fork_single_session_locked(
                        source_session_id=child_spec.source_child_id,
                        new_session_id=child_spec.physical_child_id,
                        workspace=workspace,
                        revision_id=revision_id,
                        through_sequence=child_spec.through_sequence,
                        rewound_user_sequence=None,
                        turn_count=child_spec.turn_count,
                        expected_last_event_sequence=child_spec.expected_last_event_sequence,
                        parent_session_id=child_spec.parent_session_id,
                        root_session_id=child_spec.root_session_id,
                        depth=child_spec.depth,
                        status=child_spec.status,
                        run_id=child_spec.last_run_id,
                        prepared_states=child_spec.prepared_states,
                        now=now,
                    )
                    self._connection.execute(
                        """
                        INSERT INTO session_child_bindings (
                            parent_session_id, logical_child_id, physical_child_id, source_child_id, through_sequence, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            child_spec.parent_session_id,
                            child_spec.logical_child_id,
                            child_spec.physical_child_id,
                            child_spec.source_child_id,
                            child_spec.through_sequence,
                            now,
                        ),
                    )
                self._connection.execute("COMMIT")
                in_transaction = False
                return root_record
            except Exception:
                if in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    def fork_session_prefix(
        self,
        *,
        source_session_id: str,
        new_session_id: str,
        workspace: str,
        revision_id: str,
        through_sequence: int,
        rewound_user_sequence: int | None,
        turn_count: int,
        expected_last_event_sequence: int,
    ) -> SessionRecord:
        """Atomically fork a non-running top-level session prefix into a new idle session."""
        return self.fork_session_tree(
            source_session_id=source_session_id,
            new_session_id=new_session_id,
            workspace=workspace,
            revision_id=revision_id,
            through_sequence=through_sequence,
            rewound_user_sequence=rewound_user_sequence,
            turn_count=turn_count,
            expected_last_event_sequence=expected_last_event_sequence,
        )
