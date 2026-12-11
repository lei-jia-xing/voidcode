"""Capability activation: candidate assembly, fence entry, and publication.

The lifecycle base owns the dispatch fence state and the generation pointer;
this manager owns building a candidate runtime with every host callback bound,
publishing it atomically, and the activation bookkeeping facts.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ...sdk.codec import encode_tool_call
from ...sdk.json_values import json_wire_object
from ...sdk.tools import ToolCall
from ..activation import Admission
from ..activation_coordinator import ActivationCoordinator, ActivationSnapshot, PreparedActivation
from ..background_actions import BackgroundActionRegistry
from ..delegation import DelegationManager
from ..events import EventType
from ..execution import _Cursor, _Execution, bound_session_events
from ..fact_delivery import FactDelivery
from ..log_context import bind_log_context
from ..plugins import LeaseIdentity, PluginRuntime, PluginSource
from ..processes import ProcessHost
from ..sandbox import SandboxBackend
from ..storage.store import CheckpointKind, EventDraft, SessionStatus, SqliteStore, StoreConflict, StoredEvent
from ._capability import _Snapshot
from .commit_pipeline import CommitPipeline
from .governance import ToolGovernance
from .model_query import ModelQueryRuntime
from .session_reads import SessionReadManager

logger = logging.getLogger(__name__)


class ActivationManagerHost(Protocol):
    """Core capabilities required to build and publish capability generations."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def state_dir(self) -> Path: ...

    @property
    def activation(self) -> ActivationCoordinator: ...

    @property
    def admits(self) -> Callable[..., Admission] | None: ...

    @property
    def session_reads(self) -> SessionReadManager: ...

    @property
    def delegation(self) -> DelegationManager: ...

    @property
    def background(self) -> BackgroundActionRegistry: ...

    @property
    def model_query(self) -> ModelQueryRuntime: ...

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def governance(self) -> ToolGovernance: ...

    @property
    def fact_delivery(self) -> FactDelivery: ...

    @property
    def process_host(self) -> ProcessHost: ...

    def install_snapshot(self, snapshot: _Snapshot) -> None: ...

    def wire_background_runtime(self, runtime: PluginRuntime) -> None: ...

    def validate_model_target(self, model: str, *, snapshot: _Snapshot | None = None) -> tuple[str, str]: ...

    def commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        start_turn: bool = False,
    ) -> tuple[StoredEvent, ...]: ...


class ActivationManager:
    """Build, fence, publish, and retire capability generations."""

    def __init__(self, host: ActivationManagerHost) -> None:
        self._host = host
        self._activation_queue_lock = threading.Lock()
        self._pending_activation_requests: list[tuple[str, str, str, str]] = []

    def enqueue_activation_request(self, identity: LeaseIdentity, reason: str) -> None:
        """Queue one plugin-staged activation for the next safe turn boundary of its session."""
        if self._host.admits is None:
            raise RuntimeError("capability activation is unavailable")
        if identity.readonly:
            raise PermissionError("read-only leases cannot request activation")
        with self._activation_queue_lock:
            self._pending_activation_requests.append((identity.session_id, identity.owner, identity.run_id, reason))

    def stage_queued_activation_requests(self, execution: _Execution) -> None:
        """Commit this session's queued activation requests as staged events at the boundary."""
        with self._activation_queue_lock:
            mine = [r for r in self._pending_activation_requests if r[0] == execution.session.session_id]
            self._pending_activation_requests = [r for r in self._pending_activation_requests if r[0] != execution.session.session_id]
        if not mine:
            return
        self._host.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            *(
                EventDraft(
                    EventType.ACTIVATION_REQUESTED,
                    "core",
                    "plugin",
                    {
                        "request_id": uuid4().hex,
                        "source": f"plugin:{owner}",
                        "run_id": run_id,
                        "logical_turn": execution.cursor.logical_turn,
                        "reason": reason,
                        "target_revision_id": "",
                    },
                )
                for _session_id, owner, run_id, reason in mine
            ),
        )

    def activate(self, *, session_id: str, source: str, request_id: str = "", target_revision_id: str = "") -> dict[str, object]:
        """Run one capability activation for an already-safe boundary; refusals stay durable outcomes."""
        return self._host.activation.activate(
            session_id=session_id,
            source=source,
            request_id=request_id,
            target_revision_id=target_revision_id,
        )

    def park_background_drivers(self, reason: str) -> None:
        self._host.background.park(reason)

    def flush_old_generation_facts(self, deferred_to_candidate: frozenset[str]) -> None:
        self._host.fact_delivery.replay_pending(require_complete=True, defer_to_candidate=deferred_to_candidate)

    def build_runtime(self, sources: tuple[PluginSource, ...], *, revision_id: str, sandbox_backend: SandboxBackend | None) -> PluginRuntime:
        """Assemble one runtime generation with every host callback bound to this core."""
        host = self._host
        return PluginRuntime(
            sources,
            workspace=host.workspace,
            revision_id=revision_id,
            store=host.store,
            usage_callback=host.session_reads.get_session_usage,
            budget_callback=host.store.owner_budget,
            spawn_child_callback=host.delegation.spawn_child_from_request,
            find_child_callback=host.delegation.find_keyed_child,
            join_child_callback=lambda parent, child, timeout: host.delegation.join_child(parent, child, timeout_seconds=timeout),
            wait_children_callback=lambda _owner, parent, children, guard: host.delegation.wait_children(parent, children, admission_guard=guard),
            acknowledge_child_completion_callback=lambda _owner, parent, child, run: host.delegation.acknowledge_child_completion(parent, child, run),
            send_child_callback=lambda parent, child, prompt, label, notify, guard: host.delegation.send_child(
                parent,
                child,
                prompt,
                label=label,
                notify_on_completion=notify,
                admission_guard=guard,
            ),
            send_parent_callback=lambda child, prompt, progress, await_reply, guard: host.delegation.send_parent(
                child,
                prompt,
                progress=progress,
                await_reply=await_reply,
                admission_guard=guard,
            ),
            cancel_child_callback=host.delegation.cancel_child,
            list_descendants_callback=host.delegation.list_descendants,
            read_child_snapshot_callback=host.delegation.read_child_snapshot,
            cancel_subtree_callback=lambda bound, target, run, reason: host.delegation.cancel_descendant_subtree(
                bound, target, expected_run_id=run, reason=reason
            ),
            cancel_background_action_callback=host.background.cancel_action,
            model_query_callback=host.model_query.query,
            model_query_structured_callback=host.model_query.query_structured,
            progress_callback=host.commit_pipeline.report_progress,
            tool_definition_callback=host.governance.visible_tool_definition,
            catalog_callback=host.session_reads.catalog_snapshot,
            config_summary_callback=host.session_reads.config_summary,
            activation_request_callback=self.enqueue_activation_request,
            trace_callback=lambda sid, since, until, inc: host.session_reads.trace(
                sid, since_sequence=since, until_sequence=until, include_children=inc
            ),
            session_read_only_callback=host.governance.session_read_only,
            validate_model_callback=host.validate_model_target,
            artifacts_dir=host.state_dir / "artifacts",
            sandbox_backend=sandbox_backend,
            process_host=host.process_host,
        )

    def build_candidate_runtime(self, admission: Admission, target_revision_id: str) -> PluginRuntime:
        """Assemble one candidate generation with every host callback bound to this core."""
        return self.build_runtime(
            admission.plugins,
            revision_id=target_revision_id,
            sandbox_backend=self._host.activation.candidate_sandbox_backend(admission),
        )

    def publish_activation(self, snapshot: ActivationSnapshot, prepared: PreparedActivation) -> None:
        """Swap the generation pointer, release the fence, and retire the old runtime."""
        admission = prepared.admission
        self._host.install_snapshot(
            _Snapshot.build(
                revision_id=admission.revision_id,
                config=admission.config,
                admission=admission,
                plugin_runtime=prepared.plugin_runtime,
                with_reload=self._host.admits is not None,
            )
        )
        # The revision is durable and published: nothing below may escape, and no
        # failure may leave the installed snapshot pointing at a runtime this method closes.
        with bind_log_context(revision_id=admission.revision_id):
            try:
                self._host.wire_background_runtime(prepared.plugin_runtime)
                self._host.background.notify()
            except Exception:
                logger.exception("activation %s: background runtime wiring failed after publication", admission.revision_id)
            # Deliver facts deferred to owners the candidate now registers, under the new runtime.
            try:
                self._host.fact_delivery.replay_pending()
            except Exception:
                logger.exception("activation %s: deferred fact replay failed after publication", admission.revision_id)
            try:
                snapshot.plugin_runtime.close()
            except Exception:
                logger.exception("activation %s: old runtime close failed after publication", admission.revision_id)

    def activation_checkpoint(self, payload: Mapping[str, object] | None, /, *, source: str, request_id: str) -> Mapping[str, object]:
        """Carry the session's own cursor across the switch, plus a real resume intent where owed."""
        cursor = _Cursor()
        if payload is not None:
            cursor = _Cursor.model_validate(json_wire_object(payload))
        if source == "model":
            cursor.resume_intent = request_id
        return json_wire_object(cursor.model_dump())

    def bound_target(self, execution: _Execution, call: ToolCall) -> str | None:
        """The pinned candidate an approval was bound to, if one exists for this exact native call."""
        encoded = encode_tool_call(call)
        target: str | None = None
        for event in execution.events:
            if event.event_type != EventType.APPROVAL_REQUESTED:
                continue
            payload = event.payload if isinstance(event.payload, Mapping) else {}
            bound = payload.get("target_revision_id")
            bound_call = payload.get("call")
            if isinstance(bound, str) and isinstance(bound_call, Mapping) and json_wire_object(bound_call) == encoded:
                target = bound
        return target

    def pending_activation_request(self, execution: _Execution) -> Mapping[str, object] | None:
        """The newest staged activation request of this run that no answer has consumed yet."""
        request: Mapping[str, object] | None = None
        answered: set[str] = set()
        for event in execution.events:
            payload = event.payload if isinstance(event.payload, Mapping) else {}
            request_id = payload.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                continue
            if event.event_type == EventType.ACTIVATION_REQUESTED:
                request = payload
            elif event.event_type in {EventType.ACTIVATION_COMMITTED, EventType.ACTIVATION_FAILED}:
                answered.add(request_id)
        if request is None:
            return None
        return None if str(request.get("request_id", "")) in answered else request

    def record_activation_refusal(
        self,
        session_id: str,
        request_id: str,
        source: str,
        error: str,
        blockers: Sequence[str],
    ) -> None:
        """Record why an activation did not happen, on the acting session, without consuming the request."""
        session = self._host.store.session(session_id)
        cursor = _Cursor()
        checkpoint = self._host.store.checkpoint(session_id)
        if checkpoint is not None and isinstance(checkpoint.payload, Mapping):
            cursor = _Cursor.model_validate(json_wire_object(checkpoint.payload))
        execution = _Execution(session, cursor, bound_session_events(self._host.store, session), session.run_id or request_id)
        try:
            self._host.commit_pipeline.commit(
                execution,
                session.status,
                checkpoint.kind if checkpoint is not None else CheckpointKind.READY,
                EventDraft(
                    EventType.ACTIVATION_FAILED,
                    "core",
                    "core",
                    {
                        "request_id": request_id,
                        "source": source,
                        "error": error,
                        "blockers": list(blockers),
                    },
                ),
            )
        except StoreConflict, ValueError:
            # The refusal is a diagnostic, never a reason to lose the durable request.
            pass

    def prepare_activation_target(self) -> tuple[str, Admission]:
        return self._host.activation.prepare_target()
