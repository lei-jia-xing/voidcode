"""Session reads: records, transcript, usage, trace, and history projections."""

from __future__ import annotations

from collections.abc import Mapping

from ...sdk.client import (
    validated_session_id,
)
from ...sdk.json_values import json_wire_object
from ...sdk.maintenance import PrunePlan, StateGcPlan
from ...sdk.services import SessionUsageReport
from ...sdk.trace import SessionTraceReport, compute_output_tps
from ...sdk.transcript import ContextHistory, TranscriptPage
from ..state_gc import collect_state_garbage
from ..storage.prune_plan import inspect_prune_plan
from ..storage.store import SessionRecord, StoreConflict, StoredEvent
from ._lifecycle import CoreLifecycle


class CoreSessionReads(CoreLifecycle):
    """Session record reads and transcript/usage/trace projections."""

    def session(self, session_id: str) -> SessionRecord:
        """Fetch session metadata by ID, verifying workspace."""
        self.ensure_open()
        s = self.store.session(session_id)
        if s.workspace != str(self.workspace):
            raise ValueError("session belongs to another workspace")
        return s

    def sessions(self, *, limit: int = 100, include_archived: bool = False) -> tuple[SessionRecord, ...]:
        """Fetch sessions for this workspace, ordered by updated_at descending, up to limit."""
        self.ensure_open()
        return self.store.sessions(workspace=str(self.workspace), limit=limit, include_archived=include_archived)

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRecord:
        """Archive or restore a root session and its delegated descendants."""
        validated_session_id(session_id)
        with self._session_lock(session_id, blocking=False), self._calls_lock:
            self.ensure_open()
            root = self.session(session_id)
            if root.parent_session_id is not None:
                raise ValueError(f"archive this branch at its root session {root.root_session_id!r}")
            if (root.archived_at is not None) == archived:
                return root
            if self._activating_thread is not None:
                raise StoreConflict("capability activation is in progress; retry the archive change after it settles")
            if archived:
                if any(call.branch_id == session_id for call in self._active_calls.values()):
                    raise StoreConflict(f"session branch {session_id!r} has active work; settle it before archiving")
                processes = self.plugin_runtime.processes
                for member in (root, *self.store.descendant_sessions(session_id)):
                    if self.has_abort(member.session_id) or processes.running_session_processes(member.session_id):
                        raise StoreConflict(f"session {member.session_id!r} has active work; settle it before archiving")
            record = self.store.set_session_archived(session_id, workspace=str(self.workspace), archived=archived)
        self.notify_commit()
        if not archived:
            self._background.notify()
        return record

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        """Inspect a committed branch without pausing the live Core."""
        self.ensure_open()
        return inspect_prune_plan(self.store.path, workspace=str(self.workspace), session_id=validated_session_id(session_id))

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        """Preview reclaimable state files without taking the directory offline."""
        self.ensure_open()
        return collect_state_garbage(self._state_dir, spool_age_days=spool_age_days)

    def plugin_query(self, session_id: str, name: str, arguments: Mapping[str, object]) -> Mapping[str, object] | None:
        """Answer one named read-only plugin query in this workspace's runtime.

        The session lookup verifies the caller's session belongs to this core;
        the answering plugin is selected by the current capability generation,
        so disabling it makes the query unavailable instead of falling back to
        a core-owned file listing.
        """
        self.ensure_open()
        self.session(session_id)
        return self.plugin_runtime.execute_query(name, arguments, session_id=session_id, workspace=self.workspace)

    def show(self, session_id: str, *, events: bool = False) -> dict[str, object]:
        """Return session metadata, active checkpoint, and optional events as JSON-serializable dict."""
        self.ensure_open()
        s = self.session(session_id)
        checkpoint = self.store.checkpoint(session_id)
        payload: dict[str, object] = {
            "session_id": s.session_id,
            "status": s.status.value,
            "run_id": s.run_id,
            "revision_id": s.active_revision_id,
            "turn": s.turn,
            "last_event_sequence": s.last_event_sequence,
            "checkpoint": None if checkpoint is None else {"kind": checkpoint.kind.value, "payload": json_wire_object(checkpoint.payload)},
        }
        if s.archived_at is not None:
            payload["archived_at"] = s.archived_at
        if events:
            payload["events"] = [
                {
                    "sequence": event.sequence,
                    "type": event.event_type,
                    "run_id": event.run_id,
                    "revision_id": event.revision_id,
                    "source": event.source,
                    "actor": event.actor,
                    "payload": json_wire_object(event.payload),
                }
                for event in self.store.events(session_id)
            ]
        return payload

    def events_after(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> tuple[StoredEvent, ...]:
        """Bounded tail read of stored events for continuous SSE streaming."""
        self.ensure_open()
        self.session(session_id)
        return self.store.events_after(session_id, after_sequence=after_sequence, limit=limit)

    def tail_window(self, session_id: str, *, after_sequence: int = 0, tail_limit: int) -> tuple[int, int]:
        """Return ``(start_after_sequence, skipped_events)`` covering at most ``tail_limit`` newest events."""
        self.ensure_open()
        self.session(session_id)
        return self.store.tail_window(session_id, after_sequence=after_sequence, tail_limit=tail_limit)

    def recent_user_prompts(self, session_id: str, *, until_sequence: int, limit: int = 100) -> tuple[str, ...]:
        """Return recent non-empty user prompts at or before ``until_sequence``."""
        self.ensure_open()
        self.session(session_id)
        return self.store.recent_user_prompts(session_id, until_sequence=until_sequence, limit=limit)

    def latest_model_turn_metrics(self, session_id: str, *, until_sequence: int) -> tuple[int | None, float | None]:
        """Return ``(input_tokens, output_tps)`` for the newest ``MODEL_TURN`` at or before ``until_sequence``."""
        self.ensure_open()
        self.session(session_id)
        row = self.store.latest_model_turn_before(session_id, until_sequence=until_sequence)
        if row is None:
            return None, None
        raw_result = row.payload.get("result")
        usage = raw_result.get("usage") if isinstance(raw_result, Mapping) else None
        raw_in = usage.get("input_tokens") if isinstance(usage, Mapping) else None
        raw_out = usage.get("output_tokens") if isinstance(usage, Mapping) else None
        input_tokens = raw_in if type(raw_in) is int and raw_in >= 0 else None
        output_tokens = raw_out if type(raw_out) is int and raw_out >= 0 else None
        raw_elapsed = row.payload.get("elapsed_ms")
        raw_ttft = row.payload.get("ttft_ms")
        elapsed_ms = raw_elapsed if type(raw_elapsed) is int and raw_elapsed >= 0 else None
        ttft_ms = raw_ttft if type(raw_ttft) is int and raw_ttft >= 0 else None
        return input_tokens, compute_output_tps(output_tokens, elapsed_ms=elapsed_ms, ttft_ms=ttft_ms)

    def transcript_page(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        """One bounded transcript page; advance to next_sequence while has_more, even when empty."""
        self.ensure_open()
        self.session(session_id)
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self.plugin_runtime.transcript_page(session_id, after_sequence, limit)

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        """One bounded context prefix from the session's first record."""
        self.ensure_open()
        self.session(session_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer in 1..1000")
        return self.plugin_runtime.context_history(session_id, limit)

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        """Calculate truthful token usage metrics strictly from immutable core facts."""
        self.ensure_open()
        s = self.session(session_id)
        return self._get_session_usage(session_id, since_sequence, until_sequence, session=s)

    def _get_session_usage(
        self,
        session_id: str,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        *,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        resolved = self.session(session_id) if session is None else session
        return self._usage.report(resolved, since_sequence=since_sequence, until_sequence=until_sequence)

    def prefix_usage(self, session_id: str, *, through_sequence: int) -> SessionUsageReport:
        """Compute cumulative usage for completion/query events at or before ``through_sequence``."""
        self.ensure_open()
        session = self.session(session_id)
        return self._usage.committed_prefix_report(session, through_sequence=through_sequence)

    def get_session_usage(
        self,
        session_id: str,
        *,
        since_sequence: int | None = None,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        seq = 0 if since_sequence is None else since_sequence
        return self._get_session_usage(session_id, since_sequence=seq, session=session)

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        """Project immutable session events into a hierarchical Span tree and truncation metrics."""
        self.ensure_open()
        session = self.session(session_id)
        return self._trace.report(
            session,
            since_sequence=since_sequence,
            until_sequence=until_sequence,
            include_children=include_children,
        )
