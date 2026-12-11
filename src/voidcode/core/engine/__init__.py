"""Governed turns over immutable revisions and durable native tool batches.

`Core` is the stable public facade. Construction and facade delegates live
here because it is the one place that wires every responsibility together;
behaviour lives in manager objects and the remaining private responsibility
mixins. Only the facade and the result types callers already depend on are
exported.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from ...sdk._client_rewind_models import RewindPlanReceipt, RewindPoint, RewindReceipt
from ...sdk._client_run_models import ApprovalPolicyRule, FollowupListReceipt, FollowupWithdrawReceipt, ResumeSpec
from ...sdk.commands import CommandCatalog, CommandInputSnapshot, CommandResult
from ...sdk.hooks import StopCause
from ...sdk.invocation import ToolContext
from ...sdk.maintenance import PrunePlan, StateGcPlan
from ...sdk.provider import ImageAttachment, ProviderAbortSignal, ProviderMessage
from ...sdk.services import (
    ArtifactPage,
    BudgetExhaustion,
    CancelSubtreeReceipt,
    ChildOutcome,
    ChildSendReceipt,
    ContinuationResult,
    DescendantNode,
    ParentSendReceipt,
    PluginBudget,
    SessionUsageReport,
    StructuredModelResult,
)
from ...sdk.tools import Change, ToolCall, ToolDefinition, ToolResult
from ...sdk.trace import SessionTraceReport
from ...sdk.transcript import ContextHistory, TranscriptPage
from ...sdk.views import ViewsSnapshot
from .._snapshot_contracts import ToolVisibilitySnapshot
from ..activation import Admission, ExecutionConfig
from ..activation_coordinator import ActivationCoordinator, ActivationSnapshot, PreparedActivation
from ..artifacts import ArtifactStore
from ..background_actions import BackgroundActionRegistry, BackgroundActionWaitEntry
from ..background_execution import BackgroundExecution
from ..cancellation import Cancellation, CancellationCoordinator
from ..child_contracts import ChildRunStatus, ChildSpawnRequest
from ..clock import SYSTEM_CLOCK, Clock
from ..context_projection import ContextProjector
from ..delegation import DelegationManager
from ..events import EventType
from ..execution import RewriteStep, _Cursor, _Execution
from ..fact_delivery import BirthAuthorization, FactDelivery
from ..output_projection import ResultProjector
from ..plugins import EffectiveTool, PluginRuntime, PluginSource
from ..processes import ProcessHost
from ..sandbox import SandboxBackend
from ..state_lock import state_directory_lease
from ..storage.store import (
    DATABASE_FILENAME,
    CheckpointKind,
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SessionOverlayRecord,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedConfirmation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoredEvent,
)
from ..workspace_lock import acquire_workspace_lock
from ._capability import _Snapshot
from ._lifecycle import CoreLifecycle
from .activation_manager import ActivationManager
from .command_runtime import CommandRuntime
from .commit_pipeline import CheckpointBinding, CommitPipeline, RootBudgetGrant
from .continuation_scheduler import ContinuationScheduler
from .deferred_cancellation import DeferredCancellationManager
from .followup import ClaimedFollowup, FollowupManager, FollowupSubmission
from .foreground_composition import ForegroundCompositionManager
from .governance import GateOutcome, GovernanceSnapshot, ToolGovernance
from .interactive_ask import AskBinding, AskOutcome, InteractiveAskManager
from .model_query import ModelQueryRuntime
from .run_coordinator import RunCoordinator
from .session_reads import SessionReadManager
from .session_rewind import SessionRewindManager
from .tool_execution import ToolExecutionManager, ToolExecutionSnapshot
from .turn_execution import MODEL_CONFIGURATION_GUIDANCE, CoreResult, TurnDriver
from .wakeups import WakeupManager, WakeupTickOutcome, WakeupTickStatus

logger = logging.getLogger(__name__)

__all__ = (
    "Core",
    "CoreResult",
    "MODEL_CONFIGURATION_GUIDANCE",
    "_Cursor",
    "_Execution",
)


class Core(
    CoreLifecycle,
):
    """Authority for governed runs, dispatch, persistence, and capability generations."""

    def __init__(
        self,
        *,
        workspace: Path,
        state_dir: Path,
        config: ExecutionConfig,
        plugins: tuple[PluginSource, ...],
        revision_id: str,
        revision_payload: Mapping[str, object],
        auto_drain: bool = True,
        admission: Admission | None = None,
        admits: Callable[..., Admission] | None = None,
        sandbox_backend: SandboxBackend | None = None,
        process_host: ProcessHost | None = None,
        # Product-owned config filename (e.g. voidcode.toml): the product layer
        # passes its own name in; the core never spells it, only guards it.
        config_filename: str = "voidcode.toml",
        clock: Clock | None = None,
    ) -> None:
        self.auto_drain = auto_drain
        self._clock = clock if clock is not None else SYSTEM_CLOCK
        self._config_filename = config_filename
        self.workspace = workspace.resolve(strict=True)
        self._abort = Cancellation()
        self._closed = False
        # One run lock per session: independent sessions (delegated children, cron firings, a
        # user turn beside a background run) execute concurrently in the same workspace. The
        # activation barrier does not depend on this lock; it uses the dispatch fence and the
        # in-transaction blocker check.
        self._session_locks: dict[str, Lock] = {}
        self._session_locks_guard = Lock()
        self._cancellations = CancellationCoordinator()
        # Background action drivers: claimed-but-unsettled action ids this process drives.
        # Cross-process double-driving is impossible: construction holds an exclusive
        # workspace flock (`another process owns this workspace`), so a claimed row this
        # process does not drive is necessarily stale, never a live foreign claim.
        self._background = BackgroundActionRegistry(self)
        self._background_execution = BackgroundExecution(self, self._background)
        # Commit clock for event streams: bumped under this condition after every
        # committed session-events write (see notify_commit); waiters re-read cursors.
        self._commit_cond = threading.Condition()
        self._commit_generation = 0
        # One pointer per capability generation, plus short-critical-section call accounting.
        # The activation fence rejects new dispatches and reports foreign in-flight calls as
        # busy instead of blocking any run, and no lock is ever held across an RPC.
        self._calls_lock = threading.Condition()
        self._active_calls = {}
        self._active_dispatch_threads: dict[int, int] = {}
        self._activating_thread: int | None = None
        # Set before the fence is attempted so long-lived drivers can release their slots;
        # cleared if the attempt is refused or after the switch commits.
        self._activation_requested = threading.Event()
        state_dir = state_dir.resolve()
        self._state_dir = state_dir
        self._admits = admits
        self._delegation = DelegationManager(self)
        self._artifacts = ArtifactStore(state_dir / "artifacts")
        with ExitStack() as resources:
            resources.enter_context(state_directory_lease(state_dir))
            # Lock the workspace exclusively without writing or mutating files inside it.
            workspace_lease = acquire_workspace_lock(self.workspace)
            resources.callback(workspace_lease.release)
            self._workspace_lease = workspace_lease
            # Generations share one process host. Materialize its spool before sandbox setup.
            self._process_host = process_host if process_host is not None else ProcessHost(spool_dir=self._process_spool_dir())
            _ = self._process_host.spool_dir
            self.store = SqliteStore(state_dir / DATABASE_FILENAME, clock=self._clock)
            self._delegation.attach_store(self.store)
            self._activation = ActivationCoordinator(self)
            self._projection = ResultProjector(self._artifacts)
            self._context_projection = ContextProjector(self)
            self._command_runtime = CommandRuntime(self)
            self._fact_delivery = FactDelivery(self)
            self._model_query = ModelQueryRuntime(self)
            self._governance = ToolGovernance(self)
            self._interactive_ask = InteractiveAskManager(self)
            self._followup = FollowupManager(self)
            self._commit_pipeline = CommitPipeline(self)
            self._tool_execution = ToolExecutionManager(self)
            self._continuation_scheduler = ContinuationScheduler(self)
            self._turn_driver = TurnDriver(self)
            self._run_coordinator = RunCoordinator(self)
            self._session_reads = SessionReadManager(self)
            self._activation_manager = ActivationManager(self)
            self._session_rewind = SessionRewindManager(self)
            self._deferred_cancellation = DeferredCancellationManager(self)
            self._foreground_composition = ForegroundCompositionManager(self)
            self._wakeups = WakeupManager(self)
            resources.callback(self.store.close)
            runtime = self._build_runtime(plugins, revision_id=revision_id, sandbox_backend=sandbox_backend)
            # A runtime whose registry cannot be published is closed here: nothing may outlive a
            # failed construction, and the late-bound cleanup callback is registered only after
            # the generation that owns this runtime is complete.
            try:
                if admission is not None and admission.validate is not None:
                    admission.validate(runtime.providers)
                self.store.put_revision(revision_payload, revision_id=revision_id)
                if admission is not None and admission.revision_id != revision_id:
                    raise ValueError("admission does not describe the generation it was opened with")
                self._snapshot = _Snapshot.build(
                    revision_id=revision_id,
                    config=config,
                    admission=admission,
                    plugin_runtime=runtime,
                    with_reload=admits is not None,
                )
                self._assert_state_schema_compatible()
            except BaseException:
                runtime.close()
                raise
            # Late-bound so the callback closes whatever generation is current at shutdown.
            resources.callback(self._close_runtime)
            # Initialization work still owns the resources: a failure here unwinds the stack
            # (runtime, store, workspace lease) instead of leaking an already-detached core.
            self._background_started = False
            self._shutdown_event = threading.Event()
            self._background_workers: list[threading.Thread] = []
            resources.callback(self._stop_background_work)
            # Startup holds the workspace lease, so a claimed wakeup run still marked
            # running was abandoned by the process that owned it. Settle it at its last
            # committed boundary before fact replay and before the ticker starts; never
            # replay a run-finished session.
            recovered = self.store.recover_claimed_wakeup_runs(
                str(self.workspace),
                revision_id=self.revision_id,
                fact_observers=self.plugin_runtime.observer_owners,
            )
            if recovered:
                recovered_summary = ", ".join(f"{sid}:{status}" for sid, status in recovered)
                logger.warning("startup recovered %d claimed wakeup run(s): %s", len(recovered), recovered_summary)
            # A parked composition's Python frame belongs to its old generation. Adopt a committed
            # result or interrupt it before replaying facts; never replay the frame after restart.
            self.recover_foreground_compositions()
            # Deliver recovered run-finished facts (and every other unsettled fact) only after
            # recovery has appended its exactly-once interruption events.
            self._fact_delivery.replay_pending()
            if self.auto_drain:
                self._start_background_work()
            # Adopt the generation LAST: a failed cold start must leave the workspace unadopted, so
            # fixing the same authorized source and retrying works without deleting any database.
            self.store.record_workspace_revision(str(self.workspace), revision_id)
            self._resources = resources.pop_all()

    # Background-action facade: logic lives in BackgroundActionRegistry,
    # BackgroundExecution, and RunCoordinator; these Core methods are the
    # surface their host protocols and external callers bind to.

    def drive_background_action(self, claimed: ContinuationRecord, abort: threading.Event) -> None:
        """Delegate one claimed action to the background executor."""
        self._background_execution.drive(claimed, abort)

    def wait_background_actions(
        self, session_id: str, *, action_id: str | None = None, timeout_seconds: float = 300.0
    ) -> tuple[BackgroundActionWaitEntry, ...]:
        """Wait until background actions settle and raise if any action failed."""
        return self._background.wait_actions(session_id, action_id=action_id, timeout_seconds=timeout_seconds)

    def background_abort_event(self, action_id: str) -> threading.Event | None:
        return self._background.abort_event(action_id)

    def background_stop_cause(self, action_id: str) -> StopCause:
        return self._background.stop_cause(action_id)

    def background_drain_pending(self, session_id: str) -> None:
        self._background_execution.drain_pending(session_id)

    def background_reconcile_lost(self, session_id: str) -> None:
        self._background_execution.reconcile_lost(session_id)

    def drain_background_pending(self, session_id: str) -> None:
        self._background_execution.drain_pending(session_id)

    def drive_pending(self, session_id: str, *, limit: int = 32) -> None:
        self._run_coordinator.drive_pending(session_id, limit=limit)

    def cancel_background_action(self, session_id: str, owner: str, action_id: str, reason: str = "owner cancellation") -> bool:
        """Cancel one owner action and only its own queued or in-flight tool requests."""
        return self._background.cancel_action(session_id, owner, action_id, reason)

    # Approval-policy and session-store facade: policy logic lives in
    # ToolGovernance; the rest delegates straight to the store/projection.

    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool:
        return self._governance.has_approval_policy(session_id, tool_name, arguments, definition_digest=definition_digest, target_id=target_id)

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        return self._governance.list_approval_policies(session_id)

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        return self._governance.revoke_approval_policy(session_id, rule_id)

    def session_budgets(self, session_id: str) -> Sequence[PluginBudget]:
        return self.store.session_budgets(session_id)

    def cancel_pending_continuations(self, session_id: str, reason: str) -> None:
        self.store.cancel_pending_continuations(session_id, reason)

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage:
        return self._projection.page(digest, offset, limit)

    def create_session_row(self, session_id: str) -> SessionRecord:
        return self._create_session_row(session_id)

    # Follow-up queue and ask facade: logic lives in FollowupManager and
    # InteractiveAskManager.

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        return self._followup.list_followups(session_id)

    def withdraw_followup(self, session_id: str, continuation_id: str, *, expected_revision: str) -> FollowupWithdrawReceipt:
        return self._followup.withdraw_followup(session_id, continuation_id, expected_revision=expected_revision)

    def queue_followup(
        self,
        session: SessionRecord,
        prompt: str,
        max_steps: int | None,
        *,
        images: tuple[ImageAttachment, ...] = (),
    ) -> CoreResult:
        return self._followup.queue_followup(session, FollowupSubmission(prompt=prompt, max_steps=max_steps, images=images))

    def execute_claimed_followup(self, session_id: str, claim: ClaimedFollowup) -> CoreResult:
        return self._followup.execute_claimed_followup(session_id, claim)

    def claim_pending_followup(self, session_id: str) -> ClaimedFollowup | None:
        return self._followup.claim_pending_followup(session_id)

    def ask_binding(self, execution: _Execution, cursor: _Cursor) -> AskBinding:
        return self._interactive_ask.resolve_ask_binding(execution, cursor)

    def ask_binding_expired(self, binding: AskBinding) -> bool:
        return self._interactive_ask.is_ask_binding_expired(binding)

    def adopt_ask_terminal(self, execution: _Execution, binding: AskBinding, outcome: AskOutcome) -> None:
        self._interactive_ask.adopt_ask_terminal(execution, binding, outcome)

    # Persistence facade: durable writes go through CommitPipeline; these Core
    # methods are the surface turn execution, tools, and plugins bind to.

    @staticmethod
    def measured_run_elapsed_fields(execution: _Execution, *, now_ms: int) -> dict[str, int]:
        """Stamp the duration this process actually measured for the run, if it dispatched at all."""
        starts: list[float] = []
        for event in execution.events:
            if event.run_id != execution.run_id or event.event_type != EventType.PROVIDER_INTENT:
                continue
            start_ms = event.payload.get("start_time_ms")
            if isinstance(start_ms, (int, float)) and not isinstance(start_ms, bool):
                starts.append(float(start_ms))
        if not starts:
            return {}
        return {"elapsed_ms": max(0, int(now_ms - min(starts)))}

    def commit(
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

    _commit = commit

    def commit_staged_rebased(
        self,
        execution: _Execution,
        *,
        status: SessionStatus,
        kind: CheckpointKind | None,
        events: Sequence[EventDraft] = (),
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
        start_turn: bool = False,
        checkpoint_bindings: Sequence[CheckpointBinding | tuple[str, str]] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        ask_answer_guard: str | None = None,
    ) -> tuple[StoredEvent, ...]:
        return self._commit_pipeline.commit_staged_rebased(
            execution,
            status=status,
            kind=kind,
            events=events,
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
            start_turn=start_turn,
            checkpoint_bindings=checkpoint_bindings,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            ask_answer_guard=ask_answer_guard,
        )

    def commit_public_staged(
        self,
        session_id: str,
        *,
        events: Sequence[EventDraft],
        run_id: str | None = None,
        status: SessionStatus | None = None,
        revision_id: str | None = None,
        checkpoint_kind: CheckpointKind | None = None,
        checkpoint_payload: Mapping[str, object] | None = None,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        staged_confirmations: Sequence[StagedConfirmation] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord:
        return self._commit_pipeline.commit_public_staged(
            session_id,
            events=events,
            run_id=run_id,
            status=status,
            revision_id=revision_id,
            checkpoint_kind=checkpoint_kind,
            checkpoint_payload=checkpoint_payload,
            staged_state=staged_state,
            staged_continuations=staged_continuations,
            staged_cancellations=staged_cancellations,
            staged_wakeups=staged_wakeups,
            staged_wakeup_cancels=staged_wakeup_cancels,
            staged_budgets=staged_budgets,
            staged_confirmations=staged_confirmations,
            observer_receipts=observer_receipts,
            root_action_id=root_action_id,
            initial_root_budget=initial_root_budget,
        )

    def commit_public_fact(
        self,
        session_id: str,
        event: EventDraft,
        *,
        run_id: str | None = None,
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord:
        return self._commit_pipeline.commit_public_fact(
            session_id,
            event,
            run_id=run_id,
            root_action_id=root_action_id,
            initial_root_budget=initial_root_budget,
        )

    def commit_accounted_event(self, session_id: str, event: EventDraft) -> None:
        return self._commit_pipeline.commit_accounted_event(session_id, event)

    def commit_control_event(self, session_id: str, event: EventDraft) -> None:
        return self._commit_pipeline.commit_control_event(session_id, event)

    def commit_hook_events(self, execution: _Execution, events: tuple[EventDraft, ...]) -> None:
        return self._commit_pipeline.commit_hook_events(execution, events)

    def lifecycle_events(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        kind: Literal["session_start", "session_end"],
        *,
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
    ) -> tuple[EventDraft, ...]:
        return self._governance.lifecycle_events(execution, snapshot, kind, status=status, error=error)

    def report_provider_progress(
        self,
        session_id: str,
        *,
        run_id: str,
        dispatch_id: str,
        dispatch_sequence: int,
        channel: str,
        text_delta: str | None,
    ) -> None:
        return self._commit_pipeline.report_provider_progress(
            session_id,
            run_id=run_id,
            dispatch_id=dispatch_id,
            dispatch_sequence=dispatch_sequence,
            channel=channel,
            text_delta=text_delta,
        )

    # Governance facade: decisions live in ToolGovernance; these Core methods
    # are the surface turn/tool host protocols bind to.

    def denial(self, call: ToolCall, definition: ToolDefinition, *, read_only: bool) -> str | None:
        return self._governance.denial(call, definition, read_only=read_only)

    def gate_denial(self, execution: _Execution, snapshot: GovernanceSnapshot, call: ToolCall, *, readonly: bool) -> str | None:
        return self._governance.gate_denial(execution, snapshot, call, readonly=readonly)

    def gate_decision(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        allow_rewrite: bool,
    ) -> GateOutcome:
        return self._governance.gate_decision(execution, snapshot, call, readonly=readonly, allow_rewrite=allow_rewrite)

    def needs_approval(self, definition: ToolDefinition) -> bool:
        return self._governance.needs_approval(definition)

    def catalog_tool(self, execution: _Execution, snapshot: GovernanceSnapshot, name: str) -> EffectiveTool | None:
        return self._governance.catalog_tool(execution, snapshot, name)

    def effective_tool(self, execution: _Execution, snapshot: GovernanceSnapshot, name: str) -> EffectiveTool | None:
        return self._governance.effective_tool(execution, snapshot, name)

    def visible_tools(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        *,
        refresh: bool = False,
    ) -> tuple[ToolDefinition, ...]:
        return self._governance.visible_tools(execution, snapshot, refresh=refresh)

    def post_tool_hooks(
        self,
        execution: _Execution,
        snapshot: ToolExecutionSnapshot,
        call: ToolCall,
        result: ToolResult,
    ) -> ToolResult:
        return self._governance.post_tool_hooks(execution, snapshot, call, result)

    def visible_tool_names_for_session(self, session_id: str, snapshot: ToolVisibilitySnapshot) -> tuple[str, ...]:
        return self._governance.visible_tool_names_for_session(session_id, snapshot)

    def session_read_only(self, session_id: str) -> bool:
        """Effective read-only for one session: the frozen core policy OR owner overlays."""
        return self._governance.session_read_only(session_id)

    # Tool/turn facade: invocation and reporting live in ToolExecutionManager,
    # turn outcomes in TurnDriver, projections in their projectors.

    def stop(
        self,
        execution: _Execution,
        reason: str,
        *,
        stop_cause: StopCause = "user_stop",
        budget_exhaustion: BudgetExhaustion | None = None,
    ) -> CoreResult:
        return self._turn_driver.stop(execution, reason, stop_cause=stop_cause, budget_exhaustion=budget_exhaustion)

    def result(
        self,
        execution: _Execution,
        *,
        output: str | None = None,
        error: str | None = None,
        pending_approval: Mapping[str, object] | None = None,
        pending_composition: Mapping[str, object] | None = None,
        pending_ask: Mapping[str, object] | None = None,
        stop_cause: StopCause | None = None,
        budget_exhaustion: BudgetExhaustion | None = None,
    ) -> CoreResult:
        return self._turn_driver.result(
            execution,
            output=output,
            error=error,
            pending_approval=pending_approval,
            pending_composition=pending_composition,
            pending_ask=pending_ask,
            stop_cause=stop_cause,
            budget_exhaustion=budget_exhaustion,
        )

    def drive(self, execution: _Execution) -> CoreResult:
        return self._turn_driver.drive(execution)

    def invoke(
        self,
        execution: _Execution,
        call: ToolCall,
        effective: EffectiveTool,
        *,
        original_call: ToolCall | None = None,
        rewrites: tuple[RewriteStep, ...] = (),
    ) -> CoreResult | None:
        return self._tool_execution.invoke(execution, call, effective, original_call=original_call, rewrites=rewrites)

    def invoke_readonly_batch(
        self,
        execution: _Execution,
        calls: tuple[ToolCall, ...],
        bindings: tuple[EffectiveTool, ...],
    ) -> CoreResult | None:
        return self._tool_execution.invoke_readonly_batch(execution, calls, bindings)

    def report(
        self,
        execution: _Execution,
        call: ToolCall,
        result: ToolResult,
        *,
        interrupted: bool = False,
        staged_state: tuple[StagedStateUpdate, ...] = (),
        staged_events: tuple[EventDraft, ...] = (),
        staged_conts: tuple[StagedContinuationDraft, ...] = (),
        staged_cancels: tuple[StagedCancellation, ...] = (),
        staged_budget: PluginBudget | None | Literal["clear"] = None,
        staged_receipts: tuple[ObserverReceiptRecord, ...] = (),
        staged_wakeups: tuple[StagedWakeup, ...] = (),
        staged_wakeup_cancels: tuple[StagedWakeupCancel, ...] = (),
        budget_exhaustion: BudgetExhaustion | None = None,
        staged_observations: tuple[Change, ...] = (),
        pinned_run_id: str | None = None,
        enforce_pin: bool = False,
        prefix_events: tuple[EventDraft, ...] = (),
        ask_answer_guard: str | None = None,
    ) -> None:
        self._tool_execution.report(
            execution,
            call,
            result,
            interrupted=interrupted,
            staged_state=staged_state,
            staged_events=staged_events,
            staged_conts=staged_conts,
            staged_cancels=staged_cancels,
            staged_budget=staged_budget,
            staged_receipts=staged_receipts,
            staged_wakeups=staged_wakeups,
            staged_wakeup_cancels=staged_wakeup_cancels,
            budget_exhaustion=budget_exhaustion,
            staged_observations=staged_observations,
            pinned_run_id=pinned_run_id,
            enforce_pin=enforce_pin,
            prefix_events=prefix_events,
            ask_answer_guard=ask_answer_guard,
        )

    def interrupt_batch(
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

    _interrupt_batch = interrupt_batch

    def bound_target(self, execution: _Execution, call: ToolCall) -> str | None:
        return self._activation_manager.bound_target(execution, call)

    def settle_parked_cancel(self, session_id: str, reason: str, stop_cause: StopCause) -> None:
        self._settle_parked_cancel(session_id, reason, stop_cause)

    def prepare_report(self, result: ToolResult) -> tuple[ToolResult, int, bool]:
        return self._projection.prepare_report(result)

    def project_messages(
        self,
        execution: _Execution,
        *,
        model: str = "",
        tool_schema_characters: int = 0,
        allow_pending: bool = False,
    ) -> tuple[ProviderMessage, ...]:
        return self._context_projection.messages(
            execution,
            model=model,
            tool_schema_characters=tool_schema_characters,
            allow_pending=allow_pending,
        )

    def messages(self, execution: _Execution, *, completed_only: bool, model: str) -> tuple[ProviderMessage, ...]:
        return self._context_projection.messages(execution, completed_only=completed_only, model=model)

    def settle_unsettled_dispatches(self, execution: _Execution) -> None:
        self._fact_delivery.settle_unsettled_dispatches(execution)

    # Model-query and session-store facade: side turns live in
    # ModelQueryRuntime; overlay reads delegate straight to the store.

    def governed_model_query(
        self,
        session_id: str,
        prompt: str,
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
        owner: str | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> str:
        """A tool-free side turn, optionally reading the current conversation window.

        Actual provider usage is recorded against the invoking ``owner`` and the
        session, but the question and answer never extend the conversation.
        """
        return self._model_query.query(
            session_id,
            prompt,
            model=model,
            max_output_tokens=max_output_tokens,
            include_context=include_context,
            owner=owner,
            abort_signal=abort_signal,
        )

    def governed_model_query_structured(
        self,
        session_id: str,
        prompt: str,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
        owner: str | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> StructuredModelResult:
        """A tool-free side turn parsed and validated against ``result_schema``.

        Same dispatch, abort, usage event, and tool-calls guard as
        ``governed_model_query``.
        """
        return self._model_query.query_structured(
            session_id,
            prompt,
            result_schema,
            model=model,
            max_output_tokens=max_output_tokens,
            include_context=include_context,
            owner=owner,
            abort_signal=abort_signal,
        )

    def session_overlay_records(self, session_id: str) -> tuple[SessionOverlayRecord, ...]:
        """Typed active overlay rows for one session."""
        return self.store.session_overlay_records(session_id)

    def overlay_active(self, session_id: str, owner: str) -> bool:
        """Whether one owner's read-only overlay is active on this session."""
        self.ensure_open()
        return self.store.session_overlay(session_id, owner) is not None

    # Session-read facade: projections live in SessionReadManager; session
    # lookup and archive/restore are lifecycle primitives inherited above.

    def sessions(self, *, limit: int = 100, include_archived: bool = False) -> tuple[SessionRecord, ...]:
        return self._session_reads.sessions(limit=limit, include_archived=include_archived)

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        return self._session_reads.session_prune_plan(session_id)

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        return self._session_reads.state_gc_plan(spool_age_days=spool_age_days)

    def plugin_query(self, session_id: str, name: str, arguments: Mapping[str, object]) -> Mapping[str, object] | None:
        return self._session_reads.plugin_query(session_id, name, arguments)

    def show(self, session_id: str, *, events: bool = False) -> dict[str, object]:
        return self._session_reads.show(session_id, events=events)

    def events_after(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> tuple[StoredEvent, ...]:
        return self._session_reads.events_after(session_id, after_sequence=after_sequence, limit=limit)

    def tail_window(self, session_id: str, *, after_sequence: int = 0, tail_limit: int) -> tuple[int, int]:
        return self._session_reads.tail_window(session_id, after_sequence=after_sequence, tail_limit=tail_limit)

    def recent_user_prompts(self, session_id: str, *, until_sequence: int, limit: int = 100) -> tuple[str, ...]:
        return self._session_reads.recent_user_prompts(session_id, until_sequence=until_sequence, limit=limit)

    def latest_model_turn_metrics(self, session_id: str, *, until_sequence: int) -> tuple[int | None, float | None]:
        return self._session_reads.latest_model_turn_metrics(session_id, until_sequence=until_sequence)

    def transcript_page(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        return self._session_reads.transcript_page(session_id, after_sequence=after_sequence, limit=limit)

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        return self._session_reads.context_history(session_id, limit=limit)

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        return self._session_reads.usage(session_id, since_sequence=since_sequence, until_sequence=until_sequence)

    def prefix_usage(self, session_id: str, *, through_sequence: int) -> SessionUsageReport:
        return self._session_reads.prefix_usage(session_id, through_sequence=through_sequence)

    def get_session_usage(
        self,
        session_id: str,
        *,
        since_sequence: int | None = None,
        session: SessionRecord | None = None,
    ) -> SessionUsageReport:
        seq = 0 if since_sequence is None else since_sequence
        return self._session_reads.get_session_usage(session_id, since_sequence=seq, session=session)

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        return self._session_reads.trace(session_id, since_sequence=since_sequence, until_sequence=until_sequence, include_children=include_children)

    # Session-run facade: execution lives in RunCoordinator, asks in
    # InteractiveAskManager, deferred drives in ContinuationScheduler.

    def background_abort_cause(self, action_id: str) -> StopCause | None:
        return self._background.abort_cause(action_id)

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        """Read immutable workspace artifact bytes, never a caller-supplied path."""
        self.ensure_open()
        return self._projection.read(sha256, offset=offset, limit=limit)

    def run(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        max_steps: int | None = None,
        root_action_budget: int | None = None,
        images: tuple[ImageAttachment, ...] = (),
        interaction: Literal["interactive", "unattended"] | None = None,
    ) -> CoreResult:
        return self._run_coordinator.run(
            prompt,
            session_id=session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            images=images,
            interaction=interaction,
        )

    def run_internal(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        max_steps: int | None = None,
        root_action_budget: int | None = None,
        prompt_max_bytes: int,
        images: tuple[ImageAttachment, ...] = (),
        _root_id: str | None = None,
        _refuse_reserved_cancelled: bool = False,
        interaction: Literal["interactive", "unattended"] | None = None,
    ) -> CoreResult:
        return self._run_coordinator.run_internal(
            prompt,
            session_id=session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            prompt_max_bytes=prompt_max_bytes,
            images=images,
            _root_id=_root_id,
            _refuse_reserved_cancelled=_refuse_reserved_cancelled,
            interaction=interaction,
        )

    def resume(self, session_id: str, spec: ResumeSpec | None = None) -> CoreResult:
        return self._run_coordinator.resume(session_id, spec or ResumeSpec())

    def answer_ask(
        self,
        session_id: str,
        request_id: str,
        values: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> CoreResult:
        """Adopt one client's answer for the session's live ask and continue the run."""
        return self._interactive_ask.answer_ask(session_id, request_id, values, expected_revision=expected_revision)

    def cancel_ask(self, session_id: str, request_id: str, *, expected_revision: str) -> CoreResult:
        """Adopt one client's cancellation for the session's live ask and continue the run."""
        return self._interactive_ask.cancel_ask(session_id, request_id, expected_revision=expected_revision)

    def sweep_expired_asks(self) -> None:
        """Settle caller-declared ask expiries due now; one bad session never stops the sweep."""
        self._interactive_ask.sweep_expired_asks()

    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None:
        """Run committed deferred requests after their caller's callback lease has returned."""
        self._continuation_scheduler.drain_deferred_requests(
            session_id,
            background_action_id=background_action_id,
            foreground_composition_id=foreground_composition_id,
            action_abort=action_abort,
        )

    def create_session(self, session_id: str | None = None) -> SessionRecord:
        """Create a new durable session in idle state bound to workspace and active revision."""
        self.ensure_open()
        sid = uuid4().hex if session_id is None else session_id
        return self._create_session_row(sid)

    # Rewind facade: causal fork orchestration lives in SessionRewindManager.

    def claim_reserved_child(self, child_id: str, reason: str) -> bool:
        return self._delegation._claim_reserved_child(child_id, reason)

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        """List committed user prompts where ``session_id`` may fork backward."""
        return self._session_rewind.rewind_points(session_id)

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        """Read-only causal effect plan for rewinding ``session_id`` without mutating sessions or processes."""
        return self._session_rewind.rewind_plan(session_id, before_sequence=before_sequence, through_sequence=through_sequence)

    def rewind_session(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        cancel_active: bool = True,
    ) -> RewindReceipt:
        """Create a derived idle session tree (parent, surviving children, and states) at a rewind cut."""
        return self._session_rewind.rewind_session(
            session_id,
            before_sequence=before_sequence,
            through_sequence=through_sequence,
            new_session_id=new_session_id,
            cancel_active=cancel_active,
        )

    # Wakeup facade: claiming/driving/ticker state lives in WakeupManager.

    def tick(self, now_ms: int | None = None) -> WakeupTickOutcome:
        return self._wakeups.tick(now_ms)

    def wakeup_tick_status(self) -> WakeupTickStatus:
        """Last wakeup tick's bounded claim/skip/error report (never a delivery log)."""
        return self._wakeups.wakeup_tick_status()

    # Command facade: catalog/planning/execution live in CommandRuntime,
    # continuation draining in ContinuationScheduler.

    def command_catalog(self) -> CommandCatalog:
        """Command catalog captured together with the revision that admits it."""
        return self._command_runtime.command_catalog()

    def command_help(self) -> CommandResult:
        """Reserved help command: the attached revision's command catalog with usage."""
        return self._command_runtime.command_help()

    def owner_cancel_claimed_work(
        self,
        session_id: str,
        cancellations: Sequence[StagedCancellation],
        reason: str,
    ) -> None:
        """Settle work whose own claimed continuation an owner just cancelled."""
        self._continuation_scheduler.settle_cancellations(session_id, cancellations, reason=reason)

    def command_abort(self, context: ToolContext) -> AbstractContextManager[ToolContext]:
        return self._command_runtime.command_abort(context)

    def command_input(
        self, session_id: str, name: str, *, expected_revision: str, arguments: Mapping[str, object] | None = None
    ) -> CommandInputSnapshot:
        """Render optional plugin-owned input; never execute the command to discover values."""
        return self._command_runtime.command_input(session_id, name, expected_revision=expected_revision, arguments=arguments)

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> CommandResult:
        """Capture one command plan and delegate its governed invocation to the command runtime."""
        return self._command_runtime.invoke_command(session_id, name, arguments, expected_revision=expected_revision)

    def confirm_action(
        self,
        session_id: str,
        request_id: str,
        decision: Literal["allow", "deny"],
        *,
        expected_revision: str,
    ) -> CommandResult:
        """Resolve a pending confirmation request by exact ID and state version."""
        self.ensure_open()
        self._check_expected_revision(expected_revision)
        return self._command_runtime.confirm(
            self.session(session_id),
            request_id,
            decision,
            expected_revision=expected_revision,
        )

    def plugin_views(
        self,
        session_id: str,
    ) -> ViewsSnapshot:
        """Render declarative views contributed by admitted plugins for the session."""
        return self._command_runtime.plugin_views(session_id)

    def drain_continuations(
        self,
        session_id: str,
        *,
        limit: int = 10,
        max_steps: int | None = None,
        continuation_id: str | None = None,
        _automatic: bool = False,
    ) -> tuple[ContinuationResult, ...]:
        """Claim and execute pending continuations as governed runs with plugin provenance."""
        return self._continuation_scheduler.drain(
            session_id,
            limit=limit,
            max_steps=max_steps,
            continuation_id=continuation_id,
            automatic=_automatic,
        )

    # Delegated-child facade: durable mechanics live in DelegationManager.

    def _spawn_child_callback(self, request: ChildSpawnRequest) -> str:
        return self._delegation.spawn_child_from_request(request)

    def birth_record(self, session_id: str) -> BirthAuthorization | None:
        """Decode one child's durable birth into its captured root authorization."""
        return self._delegation.birth_record(session_id)

    def capture_root_authorization(self, session: SessionRecord) -> tuple[str, int | None]:
        """Capture the current invocation's root, or inherit an immutable child birth."""
        return self._delegation.capture_root_authorization(session)

    def spawn_child(
        self,
        parent_session_id: str,
        prompt: str,
        *,
        label: str = "",
        tool_allowlist: tuple[str, ...] | None = None,
        max_steps: int | None = None,
        readonly: bool = False,
        notify_on_completion: bool = False,
        owner: str = "",
        idempotency_key: str | None = None,
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
        admission_guard: Callable[[], bool] | None = None,
        result_schema: Mapping[str, object] | None = None,
        model: str | None = None,
        workspace_override: str | None = None,
    ) -> str:
        return self._delegation.spawn_child(
            parent_session_id,
            prompt,
            label=label,
            tool_allowlist=tool_allowlist,
            max_steps=max_steps,
            readonly=readonly,
            notify_on_completion=notify_on_completion,
            owner=owner,
            idempotency_key=idempotency_key,
            root_action_id=root_action_id,
            initial_root_budget=initial_root_budget,
            admission_guard=admission_guard,
            result_schema=result_schema,
            model=model,
            workspace_override=workspace_override,
        )

    def find_keyed_child(self, parent_session_id: str, owner: str, idempotency_key: str) -> str | None:
        """The child one parent spawned under one owner key; a read-only mapping lookup."""
        return self._delegation.find_keyed_child(parent_session_id, owner, idempotency_key)

    def join_child(self, parent_session_id: str, child_id: str, *, timeout_seconds: float = 300.0) -> ChildOutcome:
        return self._delegation.join_child(parent_session_id, child_id, timeout_seconds=timeout_seconds)

    def send_child(
        self,
        parent_session_id: str,
        child_id: str,
        prompt: str,
        *,
        label: str = "",
        notify_on_completion: bool = True,
        admission_guard: Callable[[], bool] | None = None,
    ) -> ChildSendReceipt:
        return self._delegation.send_child(
            parent_session_id,
            child_id,
            prompt,
            label=label,
            notify_on_completion=notify_on_completion,
            admission_guard=admission_guard,
        )

    def send_parent(
        self,
        child_session_id: str,
        prompt: str,
        *,
        progress: bool = False,
        await_reply: bool = False,
        admission_guard: Callable[[], bool] | None = None,
    ) -> ParentSendReceipt:
        return self._delegation.send_parent(
            child_session_id,
            prompt,
            progress=progress,
            await_reply=await_reply,
            admission_guard=admission_guard,
        )

    def unresolved_parent_awaits(self, parent_session_id: str) -> tuple[tuple[str, str, str], ...]:
        return self._delegation.unresolved_parent_awaits(parent_session_id)

    def cancel_child(self, parent_session_id: str, child_id: str, reason: str = "owner cancellation") -> bool:
        return self._delegation.cancel_child(parent_session_id, child_id, reason=reason)

    def list_descendants(self, session_id: str) -> tuple[DescendantNode, ...]:
        return self._delegation.list_descendants(session_id)

    def cancel_descendant_subtree(
        self, bound_session_id: str, target_session_id: str, *, expected_run_id: str | None, reason: str = "owner cancellation"
    ) -> CancelSubtreeReceipt:
        return self._delegation.cancel_descendant_subtree(bound_session_id, target_session_id, expected_run_id=expected_run_id, reason=reason)

    def child_captured_root_id(self, child_session_id: str) -> str:
        return self._delegation._captured_child_root_id(child_session_id)

    def captured_child_root_id(self, session_id: str) -> str:
        return self._delegation._captured_child_root_id(session_id)

    def raw_birth_record(self, session_id: str) -> Mapping[str, object] | None:
        return self._delegation._birth_record(session_id)

    def recover_unstarted_child_drivers(self) -> list[tuple[str, str]]:
        return self._delegation._recover_unstarted_child_drivers()

    def recover_child_publications(self) -> list[tuple[str, str]]:
        return self._delegation._recover_child_publications()

    def first_child_message(self, session_id: str) -> ContinuationRecord | None:
        return self._delegation._first_child_message(session_id)

    def merge_child_messages(self, execution: _Execution) -> None:
        self._delegation._merge_child_messages(execution)

    def chain_of(self, session_id: str) -> frozenset[str]:
        return self._delegation._chain_of(session_id)

    def notify_requested(self, child_session: SessionRecord, events: Sequence[StoredEvent]) -> bool:
        return self._delegation._notify_requested(child_session, events)

    def publish_child_terminal(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        run_id: str,
        status: ChildRunStatus,
        output: str | None,
        error: str | None,
        stop_cause: StopCause | None,
        label: str,
        notify: bool,
        deliver: bool,
        budget_exhaustion: BudgetExhaustion | None,
    ) -> None:
        self._delegation._publish_child_terminal(
            parent_session_id,
            child_session_id,
            run_id=run_id,
            status=status,
            output=output,
            error=error,
            stop_cause=stop_cause,
            label=label,
            notify=notify,
            deliver=deliver,
            budget_exhaustion=budget_exhaustion,
        )

    def deliver_child_notice(self, parent_session_id: str, notice_id: str) -> None:
        self._delegation._deliver_child_notice(parent_session_id, notice_id)

    def notify_child_state_changed(self) -> None:
        self._delegation.notify_child_state_changed()

    # Deferred-cancellation facade: sweeps live in DeferredCancellationManager.

    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None:
        self._deferred_cancellation.cancel_background_tool_requests(session_id, action_id, status=status, stop_cause=stop_cause, reason=reason)

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None:
        self._deferred_cancellation.cancel_foreground_tool_requests(session_id, composition_id, status=status, stop_cause=stop_cause, reason=reason)

    # Foreground-composition facade: adoption/recovery/settlement live in
    # ForegroundCompositionManager.

    def cancel_foreground_service_process(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        revision_id: str,
    ) -> None:
        self._foreground_composition.cancel_foreground_service_process(process_id, owner=owner, session_id=session_id, revision_id=revision_id)

    def adopt_foreground_composition(self, composition_id: str) -> None:
        """Adopt one durable composition terminal without replaying its Python frame."""
        self._foreground_composition.adopt_foreground_composition(composition_id)

    def settle_foreground_composition(
        self,
        composition_id: str,
        reason: str,
        *,
        status: Literal["cancelled", "interrupted", "failed"],
    ) -> bool:
        """Terminalize an abandoned foreground frame without replaying it."""
        return self._foreground_composition.settle_foreground_composition(composition_id, reason, status=status)

    def recover_foreground_compositions(self) -> None:
        """Exhaustively recover parked compositions in bounded session-id pages."""
        self._foreground_composition.recover_foreground_compositions()

    def commit_tool_wait_events(
        self,
        session_id: str,
        expected_session: SessionRecord,
        events: Sequence[EventDraft],
        *,
        status: SessionStatus | str | None = None,
        checkpoint_kind: CheckpointKind | str | None = None,
        checkpoint_payload: Mapping[str, object] | None = None,
        run_id: str | None = None,
    ) -> None:
        self._foreground_composition.commit_tool_wait_events(
            session_id,
            expected_session,
            events,
            status=status,
            checkpoint_kind=checkpoint_kind,
            checkpoint_payload=checkpoint_payload,
            run_id=run_id,
        )

    # Activation facade: candidate assembly/publication live in
    # ActivationManager; the fence primitives are lifecycle methods above.

    def activate(self, *, session_id: str, source: str, request_id: str = "", target_revision_id: str = "") -> dict[str, object]:
        """Run one capability activation for an already-safe boundary; refusals stay durable outcomes."""
        return self._activation_manager.activate(session_id=session_id, source=source, request_id=request_id, target_revision_id=target_revision_id)

    def _build_runtime(self, sources: tuple[PluginSource, ...], *, revision_id: str, sandbox_backend: SandboxBackend | None) -> PluginRuntime:
        """Assemble one runtime generation with every host callback bound to this core."""
        return self._activation_manager.build_runtime(sources, revision_id=revision_id, sandbox_backend=sandbox_backend)

    def build_candidate_runtime(self, admission: Admission, target_revision_id: str) -> PluginRuntime:
        """Assemble one candidate generation with every host callback bound to this core."""
        return self._activation_manager.build_candidate_runtime(admission, target_revision_id)

    def publish_activation(self, snapshot: ActivationSnapshot, prepared: PreparedActivation) -> None:
        """Swap the generation pointer, release the fence, and retire the old runtime."""
        self._activation_manager.publish_activation(snapshot, prepared)

    def activation_checkpoint(self, payload: Mapping[str, object] | None, /, *, source: str, request_id: str) -> Mapping[str, object]:
        """Carry the session's own cursor across the switch, plus a real resume intent where owed."""
        return self._activation_manager.activation_checkpoint(payload, source=source, request_id=request_id)

    def record_activation_refusal(
        self,
        session_id: str,
        request_id: str,
        source: str,
        error: str,
        blockers: Sequence[str],
    ) -> None:
        """Record why an activation did not happen, on the acting session, without consuming the request."""
        self._activation_manager.record_activation_refusal(session_id, request_id, source, error, blockers)

    def prepare_activation_target(self) -> tuple[str, Admission]:
        return self._activation_manager.prepare_activation_target()

    def pending_activation_request(self, execution: _Execution) -> Mapping[str, object] | None:
        return self._activation_manager.pending_activation_request(execution)

    def flush_old_generation_facts(self, deferred_to_candidate: frozenset[str]) -> None:
        self._activation_manager.flush_old_generation_facts(deferred_to_candidate)

    def park_background_drivers(self, reason: str) -> None:
        self._activation_manager.park_background_drivers(reason)
