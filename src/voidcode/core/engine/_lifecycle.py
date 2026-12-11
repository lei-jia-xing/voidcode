"""Core state, lifecycle, dispatch fence, session locks, and shutdown.

Declares the mutable facade state, then implements store access, locks, the
commit clock, dispatch accounting, and shutdown. Public ``Core`` in
``engine/__init__.py`` owns construction and is the only supported entry point.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Self
from uuid import uuid4

if TYPE_CHECKING:
    from ..clock import Clock
    from ._turn_contracts import TurnExecutionSnapshot

from ...sdk._client_common import validated_session_id
from ...sdk.hooks import ObservedFactKind, StopCause
from ...sdk.plugin import StateScope
from ...sdk.provider import ProviderReasoningEffort
from ...sdk.services import BudgetExhaustion
from ..activation import Admission, ExecutionConfig, validate_state_payload
from ..activation_coordinator import ActivationCoordinator, ActivationFenced
from ..artifacts import ArtifactStore
from ..background_actions import BackgroundActionRegistry
from ..background_execution import BackgroundExecution
from ..cancellation import CURRENT, Cancellation, CancellationCoordinator, CancelTarget
from ..context_projection import ContextProjector
from ..delegation import DelegationManager
from ..execution import _Execution
from ..fact_delivery import FactDelivery
from ..output_projection import ResultProjector
from ..plugins import PluginRuntime
from ..processes import ProcessHost
from ..storage.store import (
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    InvalidRevision,
    ObserverReceiptRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StaleRevision,
    StoreConflict,
    StoredEvent,
)
from ..workspace_lock import WorkspaceLease
from ._capability import _Snapshot
from ._lifecycle_cancel import cancel_session_run, settle_parked_cancel
from .activation_manager import ActivationManager
from .command_runtime import CommandRuntime
from .commit_pipeline import CheckpointBinding, CommitPipeline, RootBudgetGrant
from .continuation_scheduler import ContinuationScheduler
from .deferred_cancellation import DeferredCancellationManager
from .followup import FollowupManager
from .foreground_composition import ForegroundCompositionManager
from .governance import ToolGovernance
from .interactive_ask import InteractiveAskManager
from .model_query import ModelQueryRuntime
from .run_coordinator import RunCoordinator
from .session_reads import SessionReadManager
from .session_rewind import SessionRewindManager
from .tool_execution import ToolExecutionManager
from .turn_execution import TurnDriver
from .wakeups import WakeupManager


@dataclass(frozen=True, slots=True)
class _ActiveDispatch:
    description: str
    branch_id: str | None


class CoreLifecycle:
    """Own the facade state and the activation/shutdown fence."""

    auto_drain: bool
    workspace: Path
    store: SqliteStore
    _clock: Clock
    _snapshot: _Snapshot
    _closed: bool
    _abort: Cancellation
    _session_locks: dict[str, Lock]
    _session_locks_guard: Lock
    _cancellations: CancellationCoordinator
    _background: BackgroundActionRegistry
    _background_execution: BackgroundExecution
    _commit_cond: threading.Condition
    _commit_generation: int
    _calls_lock: threading.Condition
    _active_calls: dict[str, _ActiveDispatch]
    _active_dispatch_threads: dict[int, int]
    _activating_thread: int | None
    _activation_requested: threading.Event
    _state_dir: Path
    _admits: Callable[..., Admission] | None
    _config_filename: str
    _process_host: ProcessHost
    _delegation: DelegationManager
    _artifacts: ArtifactStore
    _workspace_lease: WorkspaceLease
    _activation: ActivationCoordinator
    _projection: ResultProjector
    _context_projection: ContextProjector
    _command_runtime: CommandRuntime
    _fact_delivery: FactDelivery
    _model_query: ModelQueryRuntime
    _governance: ToolGovernance
    _interactive_ask: InteractiveAskManager
    _followup: FollowupManager
    _commit_pipeline: CommitPipeline
    _tool_execution: ToolExecutionManager
    _continuation_scheduler: ContinuationScheduler
    _turn_driver: TurnDriver
    _run_coordinator: RunCoordinator
    _session_reads: SessionReadManager
    _activation_manager: ActivationManager
    _session_rewind: SessionRewindManager
    _deferred_cancellation: DeferredCancellationManager
    _foreground_composition: ForegroundCompositionManager
    _background_started: bool
    _shutdown_event: threading.Event
    _background_workers: list[threading.Thread]
    _wakeups: WakeupManager
    _resources: ExitStack

    def now_ms(self) -> int:
        """Current wall-clock milliseconds via the injected clock (see core.clock)."""
        return self._clock.now_ms()

    def _process_spool_dir(self) -> Path:
        """Stable runtime-owned spool ancestor for confined logs: state_dir/process-spool (0700)."""
        spool = self._state_dir / "process-spool"
        spool.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(spool, 0o700)
        return spool

    def _assert_state_schema_compatible(self) -> None:
        """Refuse stored owner state that does not match the declared version and schema."""
        states = self._snapshot.plugin_runtime.state_metadata()
        scopes: list[tuple[StateScope, str]] = [("workspace", str(self.workspace))]
        scopes.extend(("session", record.session_id) for record in self.store.sessions(workspace=str(self.workspace), limit=None))
        for scope, scope_key in scopes:
            for row in self.store.plugin_state_rows(scope, scope_key):
                state = states.get(row.owner)
                if state is None:
                    continue
                if state.version != row.schema_version:
                    raise ValueError(f"plugin {row.owner} state schema mismatch: stored v{row.schema_version}, declared v{state.version}")
                validate_state_payload(row.payload, state)

    def _start_background_work(self) -> None:
        """Start the continuation driver, the wakeup ticker, and the background loop, exactly once."""
        with self._session_locks_guard:
            if self._closed or self._background_started:
                return
            self._background_started = True
            self._background.wire(self._snapshot.plugin_runtime)
            for target, name in (
                (self._drive_pending_activations, "CoreActivationDriver"),
                (self._wakeups.loop, "CoreWakeupTicker"),
            ):
                worker = threading.Thread(target=target, name=name, daemon=True)
                worker.start()
                self._background_workers.append(worker)
            self._background_workers.append(self._background.start())

    def wire_background_runtime(self, runtime: PluginRuntime) -> None:
        """Bind one runtime's background projections to this core's live driver registry."""
        self._background.wire(runtime)

    def _stop_background_work(self) -> None:
        """Join coordination workers before runtime/store callbacks close their resources."""
        self.cancel("core shutdown", cause="shutdown")
        self._background.park("core shutdown")
        with self._session_locks_guard:
            self._closed = True
            self._shutdown_event.set()
            workers, self._background_workers = self._background_workers, []
        self._background.notify()
        for worker in workers:
            worker.join()
        self._wakeups.stop()

    @contextmanager
    def _session_lock(self, session_id: str, *, blocking: bool = True) -> Generator[None]:
        """Serialize work of ONE session; different sessions never block each other."""
        with self._session_locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = Lock()
                self._session_locks[session_id] = lock
        if not lock.acquire(blocking=blocking):
            raise StoreConflict(f"session {session_id!r} has active work; retry once it settles")
        try:
            yield
        finally:
            lock.release()

    def _drain_session_locks(self) -> None:
        """Wait for every in-flight session run to finish; callers have already set `_closed`."""
        with self._session_locks_guard:
            locks = list(self._session_locks.values())
        for lock in locks:
            with lock:
                continue

    def _close_runtime(self) -> None:
        self._snapshot.plugin_runtime.close()

    @property
    def plugin_runtime(self) -> PluginRuntime:
        return self._snapshot.plugin_runtime

    @property
    def config(self) -> ExecutionConfig:
        return self._snapshot.config

    @property
    def admission(self) -> Admission | None:
        return self._snapshot.admission

    @property
    def revision_id(self) -> str:
        return self._snapshot.revision_id

    @property
    def policy_read_only(self) -> bool:
        return self.config.policy.read_only

    @property
    def approval_mode(self) -> str:
        return self.config.policy.approval_mode

    @property
    def commit_generation(self) -> int:
        """Current store-commit generation; event streams wait for it to advance."""
        with self._commit_cond:
            return self._commit_generation

    def notify_commit(self) -> None:
        """Record one committed session-events write and wake event-stream waiters.

        Call after every committed session-events write affecting sessions (all commit_staged /
        commit_activation / claim paths in engine and delegation). Level-triggered:
        waiters record a generation, wait for ANY change, then re-read their event
        cursor — no wakeup is ever lost (a check after a bump sees the new value),
        and spurious wakes or timeouts just re-read an unchanged cursor.
        """
        with self._commit_cond:
            self._commit_generation += 1
            self._commit_cond.notify_all()

    @property
    def observer_owners(self) -> Mapping[ObservedFactKind, tuple[str, ...]]:
        return self.plugin_runtime.observer_owners

    def notify_tool_waiters(self) -> None:
        self._background.notify_tool_waiters()

    def delivering_session(self, session_id: str) -> bool:
        return self._fact_delivery.delivering_session(session_id)

    def deliver_facts(
        self,
        execution: _Execution,
        events: Sequence[StoredEvent],
        *,
        tolerate_conflicts: bool = True,
    ) -> None:
        self._fact_delivery.deliver(execution, events, tolerate_conflicts=tolerate_conflicts)

    def wait_for_commit(self, after_generation: int, timeout: float) -> int:
        """Block until a commit lands past ``after_generation`` (or timeout); return current generation."""
        with self._commit_cond:
            self._commit_cond.wait_for(lambda: self._commit_generation != after_generation, timeout=timeout)
            return self._commit_generation

    @contextmanager
    def dispatch(self, description: str, *, session_id: str | None = None) -> Generator[_Snapshot]:
        """Capture the current generation and hold a call slot until the caller's result commits.

        The slot is what makes an activation safe: a switch is refused while any foreign
        dispatch is in flight, and refused-for-new once the fence is set, so no result can be
        committed under a generation other than the one that produced it.
        """
        call_id = uuid4().hex
        with self._calls_lock:
            if self._activating_thread is not None and self._activating_thread != threading.get_ident():
                raise ActivationFenced("capability activation is in progress; retry")
            snapshot = self._snapshot
            thread_id = threading.get_ident()
            branch_id = None
            if session_id is not None:
                session = self.store.session(session_id)
                if session.workspace != str(self.workspace):
                    raise ValueError("session belongs to another workspace")
                session.require_unarchived()
                branch_id = session.root_session_id
            self._active_calls[call_id] = _ActiveDispatch(description, branch_id)
            self._active_dispatch_threads[thread_id] = self._active_dispatch_threads.get(thread_id, 0) + 1
        try:
            yield snapshot
        finally:
            with self._calls_lock:
                self._active_calls.pop(call_id, None)
                dispatch_count = self._active_dispatch_threads.get(thread_id, 0)
                if dispatch_count <= 1:
                    self._active_dispatch_threads.pop(thread_id, None)
                else:
                    self._active_dispatch_threads[thread_id] = dispatch_count - 1
                self._calls_lock.notify_all()

    def assert_background_wait_unleased(self) -> None:
        """Refuse waits from any active plugin lease or Core dispatch on this thread."""
        thread_id = threading.get_ident()
        if PluginRuntime.current_thread_has_active_lease():
            raise RuntimeError("background tool wait is unavailable inside an active plugin callback")
        with self._calls_lock:
            if self._active_dispatch_threads.get(thread_id, 0) or self._activating_thread == thread_id:
                raise RuntimeError("background tool wait is unavailable inside an active Core dispatch")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def cancel_session(
        self,
        session_id: str,
        reason: str = "user cancellation",
        *,
        cause: StopCause = "user_stop",
        target: CancelTarget = CURRENT,
    ) -> bool:
        """Signal the currently executing run and command invocations of one session."""
        return self.cancel_session_run(session_id, reason, cause=cause, target=target)

    def cancel_session_run(self, session_id: str, reason: str, *, cause: StopCause, target: CancelTarget) -> bool:
        return cancel_session_run(self, session_id, reason, cause=cause, target=target)

    def _settle_parked_cancel(
        self,
        session_id: str,
        reason: str,
        cause: StopCause,
        *,
        expected_run_id: str | None = None,
        is_bound: bool = False,
    ) -> bool:
        return settle_parked_cancel(self, session_id, reason, cause, expected_run_id=expected_run_id, is_bound=is_bound)

    def admits_fresh_work(self, session: SessionRecord) -> bool:
        """Whether a session accepts a fresh user turn or auto-driven follow-up work.

        Idle, finished, and failed sessions are open, and so is a terminal
        interruption of the session's own run. Anything else still holds
        unfinished native work that only an explicit resume may re-enter.
        """
        if session.archived_at is not None:
            return False
        if session.status in {SessionStatus.IDLE, SessionStatus.COMPLETED, SessionStatus.FAILED}:
            return True
        checkpoint = self.store.checkpoint(session.session_id)
        return (
            session.status is SessionStatus.INTERRUPTED
            and checkpoint is not None
            and checkpoint.kind is CheckpointKind.TERMINAL
            and checkpoint.run_id == session.run_id
        )

    def cancel(self, reason: str = "user cancellation", *, cause: StopCause = "user_stop") -> None:
        self._abort.set_cancelled(True, reason=reason, stop_cause=cause)
        for session_id in self._cancellations.session_ids():
            self.store.cancel_pending_continuations(session_id, "core")
        self._cancellations.signal_all(reason=reason, cause=cause)
        self._delegation.notify_child_state_changed()

    def close(self) -> None:
        self.cancel("core shutdown", cause="shutdown")
        with self._session_locks_guard:
            if self._closed:
                return
            self._closed = True
            self._shutdown_event.set()
        self._background.signal_stop("core shutdown")
        self._delegation.close()
        # No new session work can start (run/resume check `_closed` under their lock), so
        # draining every session lock now waits only for work that was already admitted.
        self._drain_session_locks()
        self._background.quiesce("core shutdown")
        # The core's own shutdown is an owner shutdown: every background job, including ones
        # started by an earlier generation, ends here. A reload is not an owner shutdown and
        # never calls this; the shared host keeps those jobs alive.
        self._process_host.stop_background()
        self._resources.close()

    def ensure_open(self) -> None:
        """Refuse work on a closed core; also the explicit host-protocol open check."""
        if self._closed:
            raise RuntimeError("engine is closed")

    def session(self, session_id: str) -> SessionRecord:
        """Fetch session metadata by ID, verifying workspace."""
        self.ensure_open()
        s = self.store.session(session_id)
        if s.workspace != str(self.workspace):
            raise ValueError("session belongs to another workspace")
        return s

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

    def _create_session_row(self, session_id: str) -> SessionRecord:
        """Create a session on the workspace's recorded revision, retrying if it moves first."""
        for _attempt in range(3):
            recorded = self.store.workspace_current(str(self.workspace)) or self.revision_id
            try:
                return self.store.create_session(session_id, str(self.workspace), recorded)
            except StoreConflict:
                continue
        raise StoreConflict(f"could not create session {session_id!r}: the workspace revision kept moving")

    def check_session(self, session: SessionRecord) -> None:
        if session.workspace != str(self.workspace) or session.active_revision_id != self.revision_id:
            raise ValueError("session workspace or revision mismatch")
        session.require_unarchived()

    def _check_expected_revision(self, expected_revision: str) -> None:
        """Bind a client action to the catalog generation it displayed."""
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise InvalidRevision("expected_revision must be the revision the client displayed", expected_revision)
        if expected_revision != self.revision_id:
            raise StaleRevision(f"displayed catalog revision {expected_revision} is stale; refresh the catalog", expected_revision, self.revision_id)

    def check_expected_revision(self, expected_revision: str) -> None:
        self._check_expected_revision(expected_revision)

    def session_lock(self, session_id: str) -> AbstractContextManager[None]:
        return self._session_lock(session_id)

    @property
    def admits(self) -> Callable[..., Admission] | None:
        return self._admits

    @property
    def session_locks_guard(self) -> Lock:
        return self._session_locks_guard

    @property
    def shutdown_event(self) -> threading.Event:
        return self._shutdown_event

    @property
    def commit_pipeline(self) -> CommitPipeline:
        return self._commit_pipeline

    @property
    def background_execution(self) -> BackgroundExecution:
        return self._background_execution

    @property
    def wakeups(self) -> WakeupManager:
        return self._wakeups

    @property
    def context_projection(self) -> ContextProjector:
        return self._context_projection

    @property
    def tool_execution(self) -> ToolExecutionManager:
        return self._tool_execution

    @property
    def turn_driver(self) -> TurnDriver:
        return self._turn_driver

    @property
    def fact_delivery(self) -> FactDelivery:
        return self._fact_delivery

    @property
    def activation(self) -> ActivationCoordinator:
        return self._activation

    @property
    def session_reads(self) -> SessionReadManager:
        return self._session_reads

    @property
    def delegation(self) -> DelegationManager:
        return self._delegation

    @property
    def background(self) -> BackgroundActionRegistry:
        return self._background

    @property
    def model_query(self) -> ModelQueryRuntime:
        return self._model_query

    @property
    def governance(self) -> ToolGovernance:
        return self._governance

    @property
    def process_host(self) -> ProcessHost:
        return self._process_host

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def config_filename(self) -> str:
        return self._config_filename

    @property
    def snapshot(self) -> _Snapshot:
        return self._snapshot

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def activation_requested(self) -> threading.Event:
        """Set while an activation is trying to drain cooperative drivers before its fence."""
        return self._activation_requested

    @property
    def default_model(self) -> str | None:
        return self.config.model

    @property
    def reasoning_effort(self) -> ProviderReasoningEffort | None:
        return self.config.reasoning_effort

    def validate_model_target(self, model: str, *, snapshot: _Snapshot | TurnExecutionSnapshot | None = None) -> tuple[str, str]:
        """Validate `<provider>/<model>` against registered plugins and admitted provider config."""
        if not isinstance(model, str) or model != model.strip() or not model or "\0" in model:
            raise ValueError("model must name a configured provider/model")
        provider_name, separator, model_name = model.partition("/")
        if (
            not separator
            or not provider_name.strip()
            or not model_name.strip()
            or provider_name != provider_name.strip()
            or model_name != model_name.strip()
        ):
            raise ValueError("model must name a configured provider/model")
        active = self._snapshot if snapshot is None else snapshot
        if provider_name not in active.plugin_runtime.providers:
            raise ValueError("model must name a configured provider/model")
        admission = active.admission
        if admission is not None:
            configured = admission.private_snapshot.get("providers")
            if isinstance(configured, Mapping) and provider_name not in configured:
                raise ValueError("model must name a configured provider/model")
        return provider_name, model_name

    @property
    def abort_signal(self) -> Cancellation:
        return self._abort

    @property
    def cancellations(self) -> CancellationCoordinator:
        return self._cancellations

    @property
    def artifacts(self) -> ArtifactStore:
        return self._artifacts

    @property
    def default_abort(self) -> Cancellation:
        return self._abort

    def register_run(self, session_id: str, run_id: str | None, abort: Cancellation) -> None:
        self._cancellations.register_run(session_id, run_id, abort)

    def unregister_run(self, session_id: str) -> None:
        self._cancellations.unregister_run(session_id)

    def has_abort(self, session_id: str) -> bool:
        return self._cancellations.has_abort(session_id)

    def active_abort(self, session_id: str) -> Cancellation | None:
        return self._cancellations.active_abort(session_id)

    def reset_abort(self) -> None:
        self._abort.set_cancelled(False)

    def _commit(
        self,
        execution: _Execution,
        status: SessionStatus,
        kind: CheckpointKind | None,
        *events: EventDraft,
        start_turn: bool = False,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        completed_continuation_id: str | None = None,
        completed_continuation_status: ContinuationStatus = ContinuationStatus.COMPLETED,
        reserve_root: bool = False,
        root_budget_grant: RootBudgetGrant | tuple[str, int, str] | None = None,
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]:
        return self._commit_pipeline.commit(
            execution,
            status,
            kind,
            *events,
            start_turn=start_turn,
            staged_state=staged_state,
            staged_continuations=staged_continuations,
            staged_cancellations=staged_cancellations,
            staged_wakeups=staged_wakeups,
            staged_wakeup_cancels=staged_wakeup_cancels,
            staged_budgets=staged_budgets,
            observer_receipts=observer_receipts,
            completed_continuation_id=completed_continuation_id,
            completed_continuation_status=completed_continuation_status,
            reserve_root=reserve_root,
            root_budget_grant=root_budget_grant,
            checkpoint_bindings=checkpoint_bindings,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            ask_answer_guard=ask_answer_guard,
        )

    def _interrupt_batch(
        self,
        execution: _Execution,
        *,
        budget_exhaustion: BudgetExhaustion | None = None,
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
    ) -> None:
        self._tool_execution.interrupt_batch(
            execution,
            budget_exhaustion=budget_exhaustion,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
        )

    def begin_activation(self) -> None:
        """Enter the dispatch fence after bounded cooperation from long-lived drivers.

        Short dispatches (model turns, tools, commands) are waited out for the drain
        window so a switch is not refused by a momentarily busy callback; cooperative
        background drivers observe `activation_requested` and stop starting dispatches.
        A driver that never yields still refuses the activation after the window.
        """
        thread_id = threading.get_ident()
        deadline = time.monotonic() + 2.0
        while True:
            with self._calls_lock:
                if self._activating_thread is not None:
                    raise ActivationFenced("another capability activation is already in progress")
                if not self._active_calls:
                    self._activating_thread = thread_id
                    return
                busy = ", ".join(sorted(call.description for call in self._active_calls.values()))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ActivationFenced(f"capability activation is blocked by in-flight work: {busy}")
                self._calls_lock.wait(timeout=min(remaining, 0.05))

    def end_activation(self) -> None:
        self._clear_fence()

    def _clear_fence(self) -> None:
        with self._calls_lock:
            self._activating_thread = None
            self._calls_lock.notify_all()

    def install_snapshot(self, snapshot: _Snapshot) -> None:
        """Swap the generation pointer and release the fence in one critical section."""
        with self._calls_lock:
            self._snapshot = snapshot
            self._activating_thread = None
            self._calls_lock.notify_all()

    def _drive_pending_activations(self) -> None:
        self._run_coordinator.drive_pending_activations()
