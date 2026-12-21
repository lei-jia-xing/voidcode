"""Reload admitted plugins at an idle command or a completed native batch."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import uuid4

from ...sdk.commands import CommandResult
from ..activation import Admission
from ..events import EventType
from ..execution import _Execution
from ..log_context import bind_log_context
from ..processes import Sandbox
from ..storage.store import EventDraft, Reload, SessionRecord, StagedStateUpdate, StoreConflict, StoredEvent
from .generation import CapabilityGeneration

if TYPE_CHECKING:
    from ._lifecycle import CoreLifecycle

logger = logging.getLogger(__name__)

type RevisionLoader = Callable[[str | None, bool], tuple[Admission, Sandbox | None]]
type RevisionPersister = Callable[[Admission], None]


def pending_reload(execution: _Execution) -> StoredEvent | None:
    """Find the last unanswered request from the batch that just completed."""
    for event in reversed(execution.events):
        if event.event_type in (EventType.MODEL_TURN, EventType.USER_MESSAGE):
            break
        if event.event_type in (EventType.ACTIVATION_COMMITTED, EventType.ACTIVATION_FAILED) and event.payload.get("source") == "model":
            break
        if event.event_type == EventType.ACTIVATION_REQUESTED:
            return event
    return None


class ReloadManager:
    def __init__(self, host: CoreLifecycle, load: RevisionLoader, *, persist: RevisionPersister | None = None) -> None:
        self._host = host
        self._load = load
        self._persist = persist

    def _implicit_default(self) -> bool:
        admission = self._host.snapshot.admission
        return bool(admission.revision_payload.get("implicit_default_config")) if admission is not None else False

    def pin(self) -> str:
        """Record the proposed configuration before asking for approval."""
        admission, _ = self._load(None, self._implicit_default())
        if self._persist is not None:
            self._persist(admission)
        return admission.revision_id

    def apply(self, session: SessionRecord, request: StoredEvent | None = None) -> CommandResult:
        host = self._host
        host.ensure_open()
        workspace = str(host.workspace)
        request_id = uuid4().hex if request is None else request.payload["request_id"]
        target = None if request is None else request.payload.get("target_revision_id")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("reload request requires an identity")
        if target is not None and (not isinstance(target, str) or not target):
            raise ValueError("invalid approved reload revision")
        source = "client" if request is None else "model"
        blockers = host.store.activation_blockers(workspace, session.session_id)
        try:
            if blockers:
                raise StoreConflict(f"activation blocked: {'; '.join(blockers)}")
            admission, backend = self._load(target, self._implicit_default())
            with host.activation_fence():
                previous = host.snapshot
                if session.active_revision_id != previous.revision_id:
                    raise StoreConflict("workspace revision changed before reload")
                host.background.park()
                candidate = CapabilityGeneration.build(
                    host,
                    revision_id=admission.revision_id,
                    config=admission.config,
                    admission=admission,
                    plugins=admission.plugins,
                    sandbox=backend,
                )
                try:
                    host.fact_delivery.replay_pending(require_complete=True, defer_to_candidate=admission.plugin_ids)
                    removed = tuple(sorted(set(previous.plugin_runtime.plugin_ids) - admission.plugin_ids))
                    updates: list[StagedStateUpdate] = []
                    for row, tip in host.store.workspace_plugin_states(workspace):
                        if row.owner in removed:
                            update = previous.plugin_runtime.prepare_deactivation(row, tip)
                            if update is not None:
                                updates.append(update)
                        else:
                            candidate.plugin_runtime.validate_stored_state(row)
                    # Persist only after candidate build and state validation pass; commit still requires the snapshot on disk.
                    if target is None and self._persist is not None:
                        self._persist(admission)
                    host.store.commit_revision(
                        Reload(session, request_id, source, tuple(updates)),
                        workspace=workspace,
                        expected_revision_id=previous.revision_id,
                        target_revision_id=admission.revision_id,
                        target_payload=admission.revision_payload,
                        deactivated_owners=removed,
                    )
                except BaseException:
                    candidate.plugin_runtime.close()
                    raise
                host.install_snapshot(candidate)
                self._retire(previous)
        except Exception as exc:
            error = str(exc) if isinstance(exc, StoreConflict) else f"{type(exc).__name__}: {exc}"
            self._record_refusal(session, request_id, source, error, blockers)
            return CommandResult(status="error", error=error)

        host.notify_commit()
        return CommandResult(
            status="ok",
            data={
                "activated": True,
                "request_id": request_id,
                "from_revision_id": previous.revision_id,
                "to_revision_id": admission.revision_id,
                "deactivated_owners": list(removed),
            },
        )

    def _retire(self, previous: CapabilityGeneration) -> None:
        """Post-commit cleanup must never unwind the published revision."""
        host = self._host
        with bind_log_context(revision_id=host.revision_id):
            host.background.notify()
            try:
                host.fact_delivery.replay_pending()
            except Exception:
                logger.exception("deferred fact replay failed after reload")
            try:
                previous.plugin_runtime.close()
            except Exception:
                logger.exception("old runtime close failed after reload")

    def _record_refusal(self, session: SessionRecord, request_id: str, source: str, error: str, blockers: tuple[str, ...]) -> None:
        store = self._host.store
        store.commit_staged(
            session.session_id,
            expected_sequence=session.last_event_sequence,
            expected_run_id=session.run_id,
            revision_id=session.active_revision_id,
            run_id=session.run_id or request_id,
            status=session.status,
            events=(
                EventDraft(
                    EventType.ACTIVATION_FAILED,
                    "core",
                    "core",
                    {"request_id": request_id, "source": source, "error": error, "blockers": list(blockers)},
                ),
            ),
        )
        self._host.notify_commit()
