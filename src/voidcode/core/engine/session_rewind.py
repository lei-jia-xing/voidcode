"""Root-session rewind points, plans, and prefix fork execution."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ...sdk._client_common import validated_session_id
from ...sdk._client_rewind_models import RewindPlanReceipt, RewindPoint, RewindReceipt
from ..execution import bound_session_events
from ..local_store import LOCAL_DIRECTORY, copy_session_local_dir
from ..plugins import PluginRuntime
from ..storage.store import SessionRecord, SessionStatus, SqliteStore
from ._rewind import list_rewind_points
from ._rewind_plan import build_rewind_plan


class SessionRewindHost(Protocol):
    """Core capabilities required by root-session rewind orchestration."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def state_dir(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...

    def notify_commit(self) -> None: ...


class SessionRewindManager:
    """Rewind points, read-only plan inspection, and root-session prefix forking."""

    def __init__(self, host: SessionRewindHost) -> None:
        self._host = host

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        """List committed user prompts where ``session_id`` may fork backward."""
        self._host.ensure_open()
        session = self._host.session(session_id)
        if session.parent_session_id is not None:
            raise ValueError("delegated child sessions cannot be rewound directly")
        events = bound_session_events(self._host.store, session)
        return list_rewind_points(events)

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        """Read-only plan for rewinding ``session_id`` without mutating sessions or processes."""
        validated_session_id(session_id)
        with self._host.session_lock(session_id):
            self._host.ensure_open()
            source = self._host.session(session_id)
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            plan = build_rewind_plan(
                self._host.store,
                self._host.plugin_runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                workspace=self._host.workspace,
            )
            return plan.to_plan_receipt()

    def rewind_session(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        """Fork a root session prefix into a new idle session without mutating the source branch."""
        validated_session_id(session_id)
        fork_id = uuid4().hex if new_session_id is None else validated_session_id(new_session_id)
        if fork_id == session_id:
            raise ValueError("new_session_id must differ from session_id")
        with self._host.session_lock(session_id):
            self._host.ensure_open()
            source = self._host.session(session_id)
            source.require_unarchived()
            if source.parent_session_id is not None:
                raise ValueError("delegated child sessions cannot be rewound directly")
            if source.status is SessionStatus.RUNNING:
                raise ValueError("cannot rewind a running session; cancel the active run first")
            plan = build_rewind_plan(
                self._host.store,
                self._host.plugin_runtime,
                source,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                fork_id=fork_id,
                workspace=self._host.workspace,
            )

            effective_branch_summary: str | None = None
            if branch_summary is not None:
                trimmed = branch_summary.strip()
                if not trimmed:
                    raise ValueError("branch_summary must be non-empty text when provided")
                if len(trimmed.encode("utf-8")) > 4096:
                    raise ValueError("branch_summary exceeds 4096-byte bound")
                effective_branch_summary = trimmed

            recorded = self._host.store.workspace_current(str(self._host.workspace)) or self._host.revision_id
            created = self._host.store.fork_session_prefix(
                source_session_id=session_id,
                new_session_id=fork_id,
                workspace=str(self._host.workspace),
                revision_id=recorded,
                through_sequence=plan.through_sequence,
                rewound_user_sequence=plan.rewound_user_sequence,
                turn_count=plan.turn_count,
                expected_last_event_sequence=plan.expected_last_event_sequence,
                prepared_states=plan.root_prepared_states,
                branch_summary=effective_branch_summary,
            )
            local_root = self._host.state_dir / LOCAL_DIRECTORY
            copy_session_local_dir(local_root, session_id, created.session_id)
            session = self._host.store.session_row(created.session_id)
            self._host.notify_commit()
            return RewindReceipt(
                session=session,
                source_session_id=session_id,
                through_sequence=plan.through_sequence,
                rewound_user_sequence=plan.rewound_user_sequence,
                restored_prompt=plan.restored_prompt,
                restored_images=plan.restored_images,
                effects=plan.to_effect_summary(),
                branch_summary=effective_branch_summary,
            )
