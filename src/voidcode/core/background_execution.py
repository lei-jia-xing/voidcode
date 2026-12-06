"""Background-action tool waits: the domain side of deferred background results.

The `BackgroundActionRegistry` owns claim/live/abort state and the driver loop. This
module owns what a *running* driver does while it waits for a tool request it queued:
reconcile lost waits after restart, drain still-owed tool requests for foreground
sessions, and turn one committed deferred result or cancellation into a
`ToolAwaitResult`. It never takes the session run lock: a background driver's commits
must not block (or be blocked by) a model turn.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Literal, Protocol, TypeGuard
from uuid import uuid4

from ..sdk.codec import decode_tool_call, decode_tool_result, encode_tool_call, encode_tool_result
from ..sdk.foreground import CompositionDraft, ForegroundContext
from ..sdk.hooks import StopCause, is_stop_cause
from ..sdk.invocation import ToolContext
from ..sdk.json_values import own_json_object
from ..sdk.services import ArtifactPage, BudgetExhaustion, PluginBudget, PluginServices, ToolAwaitResult, ToolInvocationReceipt
from ..sdk.tools import ConfirmedStop, ExecutionObservation, ToolFailure, ToolResult, ToolSuccess, UnconfirmedStop
from ._snapshot_contracts import ToolVisibilitySnapshot
from .activation_coordinator import ActivationFenced
from .background_actions import BackgroundActionRegistry
from .cancellation import _EventAbortSignal
from .coverage import read_artifact_content
from .events import EventType
from .execution import wire_object
from .storage.store import (
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    ObserverReceiptRecord,
    SequenceConflict,
    SessionRecord,
    SqliteStore,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
    StagedWakeup,
    StagedWakeupCancel,
    StoreConflict,
    StoredEvent,
)

_CancellationStatus = Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"]


def _is_cancellation_status(value: object) -> TypeGuard[_CancellationStatus]:
    return value in ("cancelled", "interrupted", "core_lost", "budget_exhausted")


class BackgroundSnapshot(ToolVisibilitySnapshot, Protocol):
    """One capability generation the executor may run under."""

    @property
    def revision_id(self) -> str: ...


class BackgroundToolContext(Protocol):
    """The driver handle facts this module may read; the engine owns construction."""

    @property
    def action_id(self) -> str: ...

    @property
    def abort_signal(self) -> threading.Event: ...

    @property
    def owner(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def revision_id(self) -> str: ...


class BackgroundExecutionHost(Protocol):
    """The core capabilities the background executor may use, stated explicitly."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def closed(self) -> bool: ...

    @property
    def activation_requested(self) -> threading.Event: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def admits_fresh_work(self, session: SessionRecord) -> bool: ...

    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

    def adopt_foreground_composition(self, composition_id: str) -> None: ...

    def settle_foreground_composition(
        self,
        composition_id: str,
        reason: str,
        *,
        status: Literal["cancelled", "interrupted", "failed"],
    ) -> bool: ...

    def cancel_foreground_service_process(
        self,
        process_id: str,
        *,
        owner: str,
        session_id: str,
        revision_id: str,
    ) -> None: ...

    def drain_deferred_requests(
        self,
        session_id: str,
        *,
        background_action_id: str | None = None,
        foreground_composition_id: str | None = None,
        action_abort: threading.Event | None = None,
    ) -> None: ...
    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage: ...

    @property
    def snapshot(self) -> BackgroundSnapshot | None: ...

    def dispatch(self, description: str) -> AbstractContextManager[BackgroundSnapshot]: ...

    def check_session(self, session: SessionRecord) -> None: ...

    def visible_tool_names_for_session(self, session_id: str, snapshot: BackgroundSnapshot) -> tuple[str, ...]: ...

    def session_read_only(self, session_id: str) -> bool: ...

    def notify_commit(self) -> None: ...

    def commit_public_staged(
        self,
        session_id: str,
        *,
        events: Sequence[EventDraft],
        revision_id: str,
        staged_state: Sequence[StagedStateUpdate] = (),
        staged_continuations: Sequence[StagedContinuationDraft] = (),
        staged_cancellations: Sequence[StagedCancellation] = (),
        staged_wakeups: Sequence[StagedWakeup] = (),
        staged_wakeup_cancels: Sequence[StagedWakeupCancel] = (),
        staged_budgets: Sequence[StagedBudgetUpdate] = (),
        observer_receipts: Sequence[ObserverReceiptRecord] = (),
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
    ) -> SessionRecord: ...

    def owner_cancel_claimed_work(
        self,
        session_id: str,
        cancellations: Sequence[StagedCancellation],
        reason: str,
    ) -> None: ...

    def assert_background_wait_unleased(self) -> None: ...


def _execution_from_payload(value: object) -> ExecutionObservation | None:
    if not isinstance(value, Mapping):
        return None
    signalled = value.get("cancellation_signalled")
    stopped = value.get("execution_stopped")
    side_effect_state = value.get("side_effect_state")
    if type(signalled) is not bool or type(stopped) is not bool:
        raise ValueError("tool wait contains malformed execution metadata")
    if side_effect_state == "settled" and stopped:
        return ConfirmedStop(cancellation_signalled=signalled)
    if side_effect_state == "unknown" and not stopped:
        return UnconfirmedStop(cancellation_signalled=signalled)
    raise ValueError("tool wait contains inconsistent execution metadata")


class BackgroundContext:
    """The long-lived driver handle for one claimed background action.

    The driver keeps only this object across its whole run. Each `invoke` opens a fresh
    owner/revision-bound lease, runs the callback, and commits its staged work atomically —
    so progress is durable invoke by invoke, never at the end of the run. Commits never
    take the session run lock: the driver must not block (or be blocked by) model turns.
    """

    def __init__(
        self,
        execution: BackgroundExecution,
        *,
        action_id: str,
        owner: str,
        session_id: str,
        action: Mapping[str, object],
        revision_id: str,
        root_action_id: str,
        initial_root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
        abort: threading.Event,
        activation_requested: threading.Event,
    ) -> None:
        self._execution = execution
        self._action_id = action_id
        self._owner = owner
        self._session_id = session_id
        self._action = own_json_object(action)
        self._revision_id = revision_id
        self._root_action_id = root_action_id
        self._initial_root_budget = initial_root_budget
        self._origin_visible_tools = origin_visible_tools
        self._origin_readonly = origin_readonly
        self._abort = abort
        self._activation_requested = activation_requested

    @property
    def action_id(self) -> str:
        return self._action_id

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def revision_id(self) -> str:
        return self._revision_id

    @property
    def payload(self) -> Mapping[str, object]:
        return self._action

    @property
    def abort_signal(self) -> threading.Event:
        return self._abort

    @property
    def activation_requested(self) -> threading.Event:
        return self._activation_requested

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        return self._execution.invoke(self, callback)

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        self._execution.assert_wait_unleased()
        return self._execution.await_tool(self, receipt)


class _ForegroundCompositionContext(ForegroundContext):
    """Driver handle for one claimed, owner-bound foreground composition."""

    def __init__(
        self,
        execution: BackgroundExecution,
        *,
        composition_id: str,
        owner: str,
        session_id: str,
        draft: CompositionDraft,
        tool_name: str,
        revision_id: str,
        root_action_id: str,
        initial_root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
        abort: threading.Event,
        tool_allowlist: tuple[str, ...] | None,
    ) -> None:
        self._execution = execution
        self._composition_id = composition_id
        self._owner = owner
        self._session_id = session_id
        self._payload = own_json_object(draft.as_payload())
        self._tool_name = tool_name
        self._revision_id = revision_id
        self._root_action_id = root_action_id
        self._initial_root_budget = initial_root_budget
        self._origin_visible_tools = origin_visible_tools
        self._tool_allowlist = tool_allowlist
        self._origin_readonly = origin_readonly
        self._abort = abort
        self._terminal: ToolResult | None = None

    @property
    def composition_id(self) -> str:
        return self._composition_id

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def payload(self) -> Mapping[str, object]:
        return self._payload

    @property
    def abort_signal(self) -> threading.Event:
        return self._abort

    @property
    def revision_id(self) -> str:
        return self._revision_id

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        return self._execution.invoke(self, callback)

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        self._execution.assert_wait_unleased()
        return self._execution.await_tool(self, receipt)

    def cancel_service_process(self, process_id: str) -> None:
        self._execution.cancel_foreground_service_process(self, process_id)

    def stage_terminal(self, result: ToolResult, *, for_tool: str) -> None:
        if self._terminal is not None:
            raise RuntimeError("foreground composition terminal result was already staged")
        if for_tool != self._tool_name or not isinstance(result, (ToolSuccess, ToolFailure)) or result.tool_name != self._tool_name:
            raise ValueError("foreground composition terminal result does not match its parked tool")
        self._terminal = result


class BackgroundExecution:
    """Reconcile, drain, and await background tool requests over durable events."""

    def __init__(self, host: BackgroundExecutionHost, background: BackgroundActionRegistry) -> None:
        self._host = host
        self._background = background

    def assert_wait_unleased(self) -> None:
        """Refuse waits from any active plugin lease or Core dispatch on this thread."""
        self._host.assert_background_wait_unleased()

    def cancel_foreground_service_process(self, context: _ForegroundCompositionContext, process_id: str) -> None:
        if not isinstance(process_id, str) or not process_id:
            raise ValueError("foreground process cancellation requires a non-empty process id")
        self._host.cancel_foreground_service_process(
            process_id,
            owner=context.owner,
            session_id=context.session_id,
            revision_id=context.revision_id,
        )

    def drive(self, claimed: ContinuationRecord, abort: threading.Event) -> None:
        """Run one claimed action's owner driver, then settle the row terminally."""
        action_id = claimed.continuation_id
        terminal = ContinuationStatus.COMPLETED
        failure: str | None = None
        foreground = False
        stop_cause: StopCause | None = None
        terminal_event_committed = False
        try:
            if abort.is_set() or self._host.closed:
                raise InterruptedError(f"background action {action_id!r} was cancelled before dispatch")
            action = wire_object(claimed.payload.get("action"), f"background action {action_id!r} envelope")
            root_action_id = claimed.root_id
            root_budget = claimed.payload.get("root_action_budget")
            if not isinstance(root_action_id, str) or not root_action_id:
                raise StoreConflict(f"background action {action_id!r} has no captured root authorization")
            if root_budget is not None and (type(root_budget) is not int or root_budget < 0):
                raise StoreConflict(f"background action {action_id!r} has an invalid captured root budget")
            raw_authority = claimed.payload.get("tool_wait_authority")
            origin_visible_tools: tuple[str, ...] | None = None
            origin_readonly: bool | None = None
            if isinstance(raw_authority, Mapping):
                raw_tools = raw_authority.get("visible_tools")
                raw_readonly = raw_authority.get("readonly")
                if (
                    not isinstance(raw_tools, (list, tuple))
                    or not all(isinstance(name, str) and name for name in raw_tools)
                    or type(raw_readonly) is not bool
                    or raw_authority.get("revision_id") != claimed.revision_id
                ):
                    raise StoreConflict(f"background action {action_id!r} has malformed captured tool-wait authority")
                origin_visible_tools = tuple(raw_tools)
                origin_readonly = raw_readonly
            elif raw_authority is not None:
                raise StoreConflict(f"background action {action_id!r} has malformed captured tool-wait authority")
            if action.get("kind") == "foreground_composition":
                foreground = True
                terminal, failure, terminal_event_committed = self._drive_foreground_composition(
                    claimed,
                    action,
                    abort,
                    root_action_id,
                    root_budget,
                    origin_visible_tools,
                    origin_readonly,
                )
            else:
                context = BackgroundContext(
                    self,
                    action_id=action_id,
                    owner=claimed.owner,
                    session_id=claimed.session_id,
                    action=action,
                    revision_id=claimed.revision_id,
                    root_action_id=root_action_id,
                    initial_root_budget=root_budget,
                    origin_visible_tools=origin_visible_tools,
                    origin_readonly=origin_readonly,
                    abort=abort,
                    activation_requested=self._host.activation_requested,
                )
                snapshot = self._host.snapshot
                if snapshot is None:
                    raise RuntimeError("core has no capability generation")
                driver = snapshot.plugin_runtime.background_driver(claimed.owner)
                if driver is None:
                    raise RuntimeError(f"owner {claimed.owner!r} registers no background driver")
                driver(context)
                terminal = ContinuationStatus.CANCELLED if abort.is_set() else ContinuationStatus.COMPLETED
        except InterruptedError:
            terminal = ContinuationStatus.CANCELLED
            failure = None
        except BaseException as exc:
            # Any driver exit — including SystemExit or an asyncio cancellation escaping
            # the script — settles failed with its real type recorded. This runs on the
            # worker thread only, so it can never swallow the main thread's Ctrl-C, and
            # the live registries below always clear in `finally`.
            terminal = ContinuationStatus.FAILED
            failure = f"{type(exc).__name__}: {exc}"
        if foreground and abort.is_set():
            stop_cause = self._background.abort_cause(action_id)
        try:
            self._host.store.complete_background_action(action_id, status=terminal, error=failure)
        except StoreConflict:
            # The only provable race: a concurrent cancel settled the row first, so the
            # driver's outcome is moot against an already-terminal row. Anything else
            # propagates visibly out of the worker; cleanup still runs in `finally`.
            pass
        finally:
            self._background.settle_driver(action_id)
        if foreground:
            try:
                if self._host.closed:
                    return
                if not terminal_event_committed:
                    status: Literal["cancelled", "interrupted", "failed"]
                    status = "interrupted" if stop_cause == "shutdown" else ("cancelled" if terminal is ContinuationStatus.CANCELLED else "failed")
                    reason = failure or "foreground composition stopped before staging a terminal result"
                    terminal_event_committed = self._host.settle_foreground_composition(action_id, reason, status=status)
                if terminal_event_committed:
                    self._host.adopt_foreground_composition(action_id)
            except RuntimeError as exc:
                if not self._host.closed or str(exc) != "engine is closed":
                    raise

    def _drive_foreground_composition(
        self,
        claimed: ContinuationRecord,
        action: Mapping[str, object],
        abort: threading.Event,
        root_action_id: str,
        root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
    ) -> tuple[ContinuationStatus, str | None, bool]:
        action_id = claimed.continuation_id
        if (
            action.get("composition_id") != action_id
            or action.get("owner") != claimed.owner
            or action.get("revision_id") != claimed.revision_id
            or action.get("root_action_id") != root_action_id
        ):
            raise StoreConflict(f"foreground composition {action_id!r} changed its captured owner or generation")
        raw_tool = action.get("tool_name")
        raw_call = action.get("call")
        raw_intent_sequence = action.get("intent_sequence")
        if not isinstance(raw_tool, str) or not raw_tool or type(raw_intent_sequence) is not int or raw_intent_sequence < 1:
            raise StoreConflict(f"foreground composition {action_id!r} has a malformed parked tool binding")
        call = decode_tool_call(wire_object(raw_call, f"foreground composition {action_id!r} parked call"))
        if call.tool_name != raw_tool:
            raise StoreConflict(f"foreground composition {action_id!r} changed its parked tool identity")
        draft = CompositionDraft.from_payload(wire_object(action.get("draft"), f"foreground composition {action_id!r} draft"))
        events = self._host.store.events(claimed.session_id)
        request = next(
            (event for event in events if event.event_type == EventType.COMPOSITION_REQUESTED and event.payload.get("composition_id") == action_id),
            None,
        )
        intent = next(
            (event for event in events if event.sequence == raw_intent_sequence and event.event_type == EventType.TOOL_INTENT),
            None,
        )
        if (
            request is None
            or request.payload.get("owner") != claimed.owner
            or request.payload.get("revision_id") != claimed.revision_id
            or request.payload.get("tool_name") != raw_tool
            or wire_object(request.payload.get("draft"), f"foreground composition {action_id!r} request draft") != draft.as_payload()
            or intent is None
            or wire_object(intent.payload, "foreground composition tool intent").get("call") != encode_tool_call(call)
        ):
            raise StoreConflict(f"foreground composition {action_id!r} does not match its durable request and tool intent")
        session = self._host.store.session(claimed.session_id)
        if session.run_id != action.get("run_id"):
            raise StoreConflict(f"foreground composition {action_id!r} belongs to a retired run")
        checkpoint = self._host.store.checkpoint(claimed.session_id)
        if (
            checkpoint is None
            or checkpoint.revision_id != claimed.revision_id
            or checkpoint.run_id != session.run_id
            or checkpoint.payload.get("composition_id") != action_id
            or checkpoint.payload.get("composition_owner") != claimed.owner
            or checkpoint.payload.get("composition_sequence") != request.sequence
        ):
            raise StoreConflict(f"foreground composition {action_id!r} is no longer bound by the session checkpoint")
        root_state = self._host.store.root_budget_state(root_action_id)
        if root_budget is None and root_state is not None:
            raise StoreConflict(f"foreground composition {action_id!r} captured an uncapped root with a finite budget row")
        if root_budget is not None and (root_state is None or root_state[0] < root_budget):
            raise StoreConflict(f"foreground composition {action_id!r} lost its captured finite root authorization")
        if root_budget is not None and (type(root_budget) is not int or root_budget < 0):
            raise StoreConflict(f"foreground composition {action_id!r} has an invalid captured root budget")
        if origin_visible_tools is None or origin_readonly is None:
            raise StoreConflict(f"foreground composition {action_id!r} has no captured tool-wait authority")
        snapshot = self._host.snapshot
        if snapshot is None or snapshot.revision_id != claimed.revision_id:
            raise InterruptedError(f"foreground composition {action_id!r} belongs to a retired revision")
        driver = snapshot.plugin_runtime.foreground_composition_driver(claimed.owner)
        if driver is None:
            raise StoreConflict(f"owner {claimed.owner!r} registers no foreground composition driver")
        context = _ForegroundCompositionContext(
            self,
            composition_id=action_id,
            owner=claimed.owner,
            session_id=claimed.session_id,
            draft=draft,
            tool_name=raw_tool,
            revision_id=claimed.revision_id,
            root_action_id=root_action_id,
            initial_root_budget=root_budget,
            origin_visible_tools=origin_visible_tools,
            origin_readonly=origin_readonly,
            abort=abort,
            tool_allowlist=draft.tool_allowlist,
        )
        failure: str | None = None
        terminal_status = "completed"
        try:
            driver(context)
            if abort.is_set():
                stop_cause = self._background.abort_cause(action_id)
                if stop_cause == "owner_cancel":
                    return ContinuationStatus.CANCELLED, None, False
                failure = "foreground composition interrupted by Core shutdown; the active Python frame will not be replayed"
                terminal_status = "interrupted"
            elif context._terminal is None:
                failure = "foreground composition driver returned without staging a terminal result"
                context._terminal = ToolFailure(raw_tool, failure)
                terminal_status = "failed"
            elif isinstance(context._terminal, ToolFailure):
                terminal_status = "failed"
        except BaseException as exc:
            if abort.is_set() and self._background.abort_cause(action_id) == "owner_cancel":
                return ContinuationStatus.CANCELLED, None, False
            failure = f"{type(exc).__name__}: {exc}"
            context._terminal = ToolFailure(raw_tool, f"foreground composition failed: {failure}")
            terminal_status = "interrupted" if abort.is_set() else "failed"
        result = context._terminal
        if result is None:
            raise StoreConflict(f"foreground composition {action_id!r} has no terminal result")
        payload = {
            "composition_id": action_id,
            "owner": claimed.owner,
            "revision_id": claimed.revision_id,
            "tool_name": raw_tool,
            "status": terminal_status,
            "result": encode_tool_result(result),
        }
        self._host.commit_public_staged(
            claimed.session_id,
            revision_id=claimed.revision_id,
            events=(EventDraft(EventType.COMPOSITION_SETTLED, "core", "plugin", payload),),
            root_action_id=root_action_id,
            initial_root_budget=root_budget,
        )
        return (ContinuationStatus.FAILED if failure is not None and terminal_status == "failed" else ContinuationStatus.COMPLETED), failure, True

    def invoke[T](self, context: BackgroundContext | _ForegroundCompositionContext, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        """Run one background or foreground driver step under a fresh owner-bound lease."""
        from .services import RuntimeServices

        host = self._host
        foreground = isinstance(context, _ForegroundCompositionContext)
        action_id = context.composition_id if foreground else context.action_id
        action_key = "foreground_composition_id" if foreground else "background_action_id"
        owner = context.owner
        session_id = context.session_id
        revision_id = context.revision_id
        abort = context.abort_signal
        if abort.is_set() or host.closed:
            raise InterruptedError(f"driver action {action_id!r} was cancelled")
        staged_cancels: tuple[StagedCancellation, ...] = ()
        staged_events: tuple[EventDraft, ...] = ()
        try:
            with host.dispatch(f"{'foreground_composition' if foreground else 'background'}:{owner}") as snapshot:
                if snapshot.revision_id != revision_id:
                    raise InterruptedError(f"driver action {action_id!r} belongs to a retired revision")
                runtime = snapshot.plugin_runtime
                session = host.store.session(session_id)
                host.check_session(session)
                root_state = host.store.root_budget_state(context._root_action_id)
                if not context._root_action_id or (
                    context._initial_root_budget is not None and (root_state is None or root_state[0] < context._initial_root_budget)
                ):
                    raise StoreConflict(f"driver action {action_id!r} lost its captured finite root authorization")
                if context._initial_root_budget is None and root_state is not None:
                    raise StoreConflict(f"driver action {action_id!r} captured an uncapped root with a finite budget row")
                captured_tools = context._origin_visible_tools
                if captured_tools is None:
                    effective_origin_tools = None
                else:
                    current_visible = set(host.visible_tool_names_for_session(session_id, snapshot))
                    allowed = set(captured_tools) & current_visible
                    if foreground and context._tool_allowlist is not None:
                        allowed.intersection_update(context._tool_allowlist)
                    effective_origin_tools = tuple(name for name in captured_tools if name in allowed)
                captured_readonly = context._origin_readonly
                if captured_readonly is None:
                    effective_origin_readonly = None
                else:
                    effective_origin_readonly = captured_readonly or host.session_read_only(session_id)
                signal = _EventAbortSignal(abort)
                tool_context = ToolContext(
                    workspace=host.workspace,
                    session_id=session_id,
                    run_id=action_id,
                    invocation_id=uuid4().hex,
                    revision_id=snapshot.revision_id,
                    actor="plugin",
                    logical_turn=action_id,
                    root_action_id=context._root_action_id,
                    initial_root_budget=context._initial_root_budget,
                    origin_visible_tools=effective_origin_tools,
                    origin_readonly=effective_origin_readonly,
                    background_action_id=None if foreground else action_id,
                    foreground_composition_id=action_id if foreground else None,
                    abort_signal=signal,
                )
                lease = runtime._open_lease(  # noqa: SLF001 - the core owns lease lifecycles
                    owner=owner,
                    session_id=session_id,
                    run_id=action_id,
                    invocation_id=tool_context.invocation_id,
                    readonly=host.session_read_only(session_id) or effective_origin_readonly is True,
                    actor="plugin",
                    internal_work=True,
                    root_action_id=context._root_action_id,
                    initial_root_budget=context._initial_root_budget,
                    origin_visible_tools=effective_origin_tools,
                    origin_readonly=effective_origin_readonly,
                    background_action_id=None if foreground else action_id,
                    foreground_composition_id=action_id if foreground else None,
                    abort_signal=signal,
                )
                progress = runtime.progress_callback
                if progress is not None:
                    tool_context = replace(
                        tool_context,
                        emit_tool_progress=lambda payload, _lease=lease, _progress=progress: _progress(_lease, own_json_object(payload)),
                    )
                progress = runtime.progress_callback
                if progress is not None:
                    tool_context = replace(
                        tool_context,
                        emit_tool_progress=lambda payload, _lease=lease, _progress=progress: _progress(_lease, own_json_object(payload)),
                    )
                services = RuntimeServices(runtime, lease)
                try:
                    result = callback(tool_context, services)
                except BaseException:
                    runtime._revoke_lease(lease)  # noqa: SLF001 - the core owns lease lifecycles
                    raise
                staged = runtime._staged_changes(lease)  # noqa: SLF001 - the core owns lease lifecycles
                runtime._revoke_lease(lease)  # noqa: SLF001 - the core owns lease lifecycles
                if abort.is_set() or host.closed:
                    raise InterruptedError(f"driver action {action_id!r} was cancelled")
                (
                    staged_state,
                    staged_events,
                    staged_conts,
                    staged_cancels,
                    staged_receipts,
                    staged_budget,
                    staged_wakeups,
                    staged_wakeup_cancels,
                ) = staged
                staged_budget_updates: list[StagedBudgetUpdate] = []
                if staged_budget == "clear":
                    staged_budget_updates.append(StagedBudgetUpdate(owner=owner, action="clear"))
                elif isinstance(staged_budget, PluginBudget):
                    staged_budget_updates.append(StagedBudgetUpdate(owner=staged_budget.owner, action="set", budget=staged_budget))
                committed = False
                for _attempt in range(8):
                    if abort.is_set() or host.closed:
                        raise InterruptedError(f"driver action {action_id!r} was cancelled")
                    try:
                        host.commit_public_staged(
                            session_id,
                            revision_id=snapshot.revision_id,
                            events=staged_events,
                            staged_state=staged_state,
                            staged_continuations=staged_conts,
                            staged_cancellations=staged_cancels,
                            staged_wakeups=staged_wakeups,
                            staged_wakeup_cancels=staged_wakeup_cancels,
                            staged_budgets=tuple(staged_budget_updates),
                            observer_receipts=staged_receipts,
                            root_action_id=context._root_action_id,
                            initial_root_budget=context._initial_root_budget,
                        )
                    except SequenceConflict:
                        continue
                    committed = True
                    break
                if not committed:
                    raise SequenceConflict(f"driver action {action_id!r} could not commit its staged work")
        except ActivationFenced as exc:
            raise InterruptedError(f"driver action {action_id!r} interrupted by capability activation") from exc
        self._background.notify_tool_waiters()
        if staged_cancels:
            host.owner_cancel_claimed_work(
                session_id,
                staged_cancels,
                f"owner {owner} cancelled its durable work",
            )
        if any(event.event_type == EventType.TOOL_DEFERRED and event.payload.get(action_key) == action_id for event in staged_events):
            host.drain_deferred_requests(
                session_id,
                background_action_id=None if foreground else action_id,
                foreground_composition_id=action_id if foreground else None,
                action_abort=abort,
            )
        return result

    @staticmethod
    def terminal_request_ids(events: Sequence[StoredEvent]) -> set[str]:
        stop_keys = {
            (event.payload.get("background_action_id") or event.payload.get("foreground_composition_id"), event.payload.get("deferred_request_id"))
            for event in events
            if event.event_type == EventType.RUN_INTERRUPTED
        }
        stop_causes = {"completed", "error", "user_stop", "owner_cancel", "limit_reached", "shutdown"}
        terminal: set[str] = set()
        for event in events:
            request_id = event.payload.get("request_id")
            if not isinstance(request_id, str):
                continue
            if event.event_type == EventType.TOOL_DEFERRED_CANCELLED:
                terminal.add(request_id)
            elif event.event_type == EventType.TOOL_COMPLETED and event.payload.get("deferred") is True:
                terminal.add(request_id)
            elif (
                event.event_type == EventType.TOOL_INTERRUPTED
                and event.payload.get("deferred") is True
                and (
                    event.payload.get("stop_cause") in stop_causes
                    or (event.payload.get("background_action_id") or event.payload.get("foreground_composition_id"), request_id) in stop_keys
                )
            ):
                terminal.add(request_id)
        return terminal

    def reconcile_lost(self, session_id: str) -> None:
        events = list(self._host.store.events(session_id))
        terminal_ids = self.terminal_request_ids(events)
        action_ids: set[tuple[Literal["background_action_id", "foreground_composition_id"], str]] = set()
        for event in events:
            if (
                event.event_type != EventType.TOOL_DEFERRED
                or event.payload.get("result_delivery") != "requester"
                or event.payload.get("request_id") in terminal_ids
            ):
                continue
            background_id = event.payload.get("background_action_id")
            foreground_id = event.payload.get("foreground_composition_id")
            if isinstance(background_id, str):
                action_ids.add(("background_action_id", background_id))
            if isinstance(foreground_id, str):
                action_ids.add(("foreground_composition_id", foreground_id))
        for action_key, action_id in action_ids:
            record = self._host.store.background_action(action_id)
            if action_key == "foreground_composition_id":
                if record is not None and record.status is ContinuationStatus.CLAIMED and self._background.claim_live(record):
                    continue
                if record is not None and record.status is ContinuationStatus.CANCELLED:
                    status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"] = "cancelled"
                    stop_cause: StopCause | None = "owner_cancel"
                    reason = "foreground composition was cancelled before its deferred tool request completed"
                elif record is not None and record.status in (ContinuationStatus.FAILED, ContinuationStatus.COMPLETED):
                    status = "interrupted"
                    stop_cause = "error"
                    reason = "foreground driver settled before its deferred tool request reached a terminal result"
                else:
                    status = "core_lost"
                    stop_cause = None
                    reason = "foreground composition was lost before its deferred tool request was dispatched"
                self._host.cancel_foreground_tool_requests(
                    session_id,
                    action_id,
                    status=status,
                    stop_cause=stop_cause,
                    reason=reason,
                )
                continue
            if record is not None and record.status is ContinuationStatus.PENDING:
                continue
            if record is not None and record.status is ContinuationStatus.CLAIMED and self._background.claim_live(record):
                continue
            if record is None or record.status is ContinuationStatus.CLAIMED:
                status = "core_lost"
                stop_cause = None
                reason = "background script was lost before its tool request reached a terminal result"
            elif record.status is ContinuationStatus.CANCELLED:
                status = "cancelled"
                stop_cause = "owner_cancel"
                reason = "background action was cancelled before its tool request completed"
            elif record.status in (ContinuationStatus.FAILED, ContinuationStatus.COMPLETED):
                status = "interrupted"
                stop_cause = "error"
                reason = "background driver settled before its tool request reached a terminal result"
            else:
                raise StoreConflict(f"background action {action_id!r} has unknown status {record.status.value!r}")
            self._host.cancel_background_tool_requests(
                session_id,
                action_id,
                status=status,
                stop_cause=stop_cause,
                reason=reason,
            )

    def drain_pending(self, session_id: str) -> None:
        self.reconcile_lost(session_id)
        while self._host.admits_fresh_work(self._host.store.session(session_id)):
            events = list(self._host.store.events(session_id))
            terminal_ids = self.terminal_request_ids(events)
            request = next(
                (
                    event
                    for event in events
                    if event.event_type == EventType.TOOL_DEFERRED
                    and event.payload.get("result_delivery") == "requester"
                    and event.payload.get("request_id") not in terminal_ids
                    and isinstance(event.payload.get("background_action_id"), str)
                ),
                None,
            )
            if request is None:
                return
            action_id = str(request.payload["background_action_id"])
            record = self._host.store.background_action(action_id)
            action_abort = self._background.abort_event(action_id)
            live = self._background.is_live(action_id)
            if record is None or record.status is not ContinuationStatus.CLAIMED or not live:
                self.reconcile_lost(session_id)
                record = self._host.store.background_action(action_id)
                action_abort = self._background.abort_event(action_id)
                live = self._background.is_live(action_id)
                if record is None or record.status is not ContinuationStatus.CLAIMED or not live:
                    return
            if action_abort is None:
                raise StoreConflict(f"live background action {action_id!r} has no cancellation binding")
            before = self._host.store.session(session_id).last_event_sequence
            self._host.drain_deferred_requests(session_id, background_action_id=action_id, action_abort=action_abort)
            current = self._host.store.session(session_id)
            if current.last_event_sequence <= before or not self._host.admits_fresh_work(current):
                return

    def await_tool(self, context: BackgroundToolContext | _ForegroundCompositionContext, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        host = self._host
        if not isinstance(receipt, ToolInvocationReceipt):
            raise TypeError("driver tool wait requires a ToolInvocationReceipt")
        foreground = isinstance(context, _ForegroundCompositionContext)
        action_id = context.composition_id if foreground else context.action_id
        action_key = "foreground_composition_id" if foreground else "background_action_id"
        other_key = "background_action_id" if foreground else "foreground_composition_id"
        events = host.store.events(context.session_id)
        request = next(
            (event for event in events if event.event_type == EventType.TOOL_DEFERRED and event.payload.get("request_id") == receipt.request_id),
            None,
        )
        if request is None:
            raise ValueError(f"tool request {receipt.request_id!r} was not committed by this driver")
        call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
        if (
            request.payload.get(action_key) != action_id
            or request.payload.get(other_key) is not None
            or request.payload.get("requester") != context.owner
            or request.payload.get("expected_revision") != context.revision_id
            or request.payload.get("result_delivery") != "requester"
            or call.tool_call_id != receipt.request_id
            or call.tool_name != receipt.tool_name
            or request.payload.get("depth") != receipt.depth
        ):
            raise ValueError("tool request receipt does not match this driver's captured identity")
        cancel_requests = host.cancel_foreground_tool_requests if foreground else host.cancel_background_tool_requests
        while True:
            outcome = self._tool_outcome(context, request, action_id=action_id, action_key=action_key)
            if outcome is not None:
                return outcome
            record = host.store.background_action(action_id)
            if record is None:
                raise ValueError(f"driver action {action_id!r} no longer exists")
            if record.owner != context.owner or record.session_id != context.session_id:
                raise ValueError("driver action identity changed while awaiting its tool request")
            if host.closed:
                cancel_requests(
                    context.session_id,
                    action_id,
                    status="interrupted",
                    stop_cause="shutdown",
                    reason="core shutdown interrupted the tool wait",
                )
            elif context.abort_signal.is_set():
                stop_cause = self._background.abort_cause(action_id)
                status = "cancelled" if stop_cause == "owner_cancel" else "interrupted"
                cancel_requests(
                    context.session_id,
                    action_id,
                    status=status,
                    stop_cause=stop_cause,
                    reason="driver action stopped",
                )
            elif record.status is ContinuationStatus.FAILED:
                cancel_requests(
                    context.session_id,
                    action_id,
                    status="interrupted",
                    stop_cause="error",
                    reason="driver action failed before completing its deferred tool wait",
                )
            elif record.status is ContinuationStatus.CANCELLED:
                cancel_requests(
                    context.session_id,
                    action_id,
                    status="cancelled",
                    stop_cause="owner_cancel",
                    reason="driver action was cancelled",
                )
            elif record.status is ContinuationStatus.COMPLETED:
                cancel_requests(
                    context.session_id,
                    action_id,
                    status="interrupted",
                    stop_cause="error",
                    reason="driver action completed without a terminal result for its deferred tool wait",
                )
            outcome = self._background.wait_for_tool_outcome(lambda: self._tool_outcome(context, request, action_id=action_id, action_key=action_key))
            if outcome is not None:
                return outcome

    def _tool_outcome(
        self,
        context: BackgroundToolContext | _ForegroundCompositionContext,
        request: StoredEvent,
        *,
        action_id: str,
        action_key: str,
    ) -> ToolAwaitResult | None:
        host = self._host
        request_id = str(request.payload["request_id"])
        request_call = decode_tool_call(wire_object(request.payload["call"], "deferred tool call"))
        events = host.store.events(context.session_id, after_sequence=request.sequence)
        tool_event = next(
            (
                event
                for event in events
                if event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}
                and event.payload.get("deferred") is True
                and event.payload.get("request_id") == request_id
                and event.payload.get(action_key) == action_id
            ),
            None,
        )
        cancellation = next(
            (
                event
                for event in events
                if event.event_type == EventType.TOOL_DEFERRED_CANCELLED
                and event.payload.get("request_id") == request_id
                and event.payload.get(action_key) == action_id
            ),
            None,
        )
        if (
            tool_event is not None
            and tool_event.event_type == EventType.TOOL_INTERRUPTED
            and tool_event.payload.get("stop_cause") is None
            and cancellation is not None
            and not any(
                event.event_type == EventType.RUN_INTERRUPTED
                and event.payload.get("deferred_request_id") == request_id
                and event.payload.get(action_key) == action_id
                for event in events
            )
        ):
            tool_event = None
        if tool_event is not None:
            if wire_object(tool_event.payload["call"], "deferred result call") != wire_object(request.payload["call"], "deferred request call"):
                raise ValueError("deferred terminal result changed its request call")
            if tool_event.event_type == EventType.TOOL_INTERRUPTED:
                stop_event = next(
                    (
                        event
                        for event in events
                        if event.event_type == EventType.RUN_INTERRUPTED
                        and event.payload.get("deferred_request_id") == request_id
                        and event.payload.get(action_key) == action_id
                    ),
                    None,
                )
                stop_cause_value = tool_event.payload.get("stop_cause")
                stop_event_cause = stop_event.payload.get("stop_cause") if stop_event is not None else None
                if is_stop_cause(stop_cause_value):
                    stop_cause: StopCause | None = stop_cause_value
                elif is_stop_cause(stop_event_cause):
                    stop_cause = stop_event_cause
                else:
                    return None
                budget_value = tool_event.payload.get("budget_exhaustion")
                if budget_value is None and stop_event is not None:
                    budget_value = stop_event.payload.get("budget_exhaustion")
                terminal_sequence = tool_event.sequence if stop_event is None else stop_event.sequence
            else:
                stop_cause = None
                budget_value = None
                terminal_sequence = tool_event.sequence
            raw_result = wire_object(tool_event.payload["result"], "deferred tool result")
            result = decode_tool_result(raw_result)
            if result.tool_name != request_call.tool_name:
                raise ValueError("deferred terminal result changed its tool identity")
            reference = result.result_reference
            if reference is not None:
                try:
                    canonical = read_artifact_content(reference, host.artifact_page)
                    complete = decode_tool_result(wire_object(json.loads(canonical), "canonical tool result"))
                    if complete.tool_name != request_call.tool_name:
                        raise ValueError("canonical tool result changed tool identity")
                    result = replace(complete, result_reference=reference)
                except Exception as exc:
                    raise RuntimeError(f"complete result for tool request {request_id!r} could not be hydrated: {exc}") from exc
            budget = BudgetExhaustion.from_payload(budget_value)
            if tool_event.event_type == EventType.TOOL_COMPLETED:
                status: Literal["completed", "interrupted", "cancelled", "core_lost", "budget_exhausted"] = "completed"
            elif stop_cause == "limit_reached" and budget is not None:
                status = "budget_exhausted"
            elif stop_cause in {"user_stop", "owner_cancel"}:
                status = "cancelled"
            else:
                status = "interrupted"
            return ToolAwaitResult(
                request_id=request_id,
                owner=context.owner,
                action_id=action_id,
                session_id=context.session_id,
                revision_id=context.revision_id,
                tool_name=result.tool_name,
                status=status,
                result=result,
                terminal_sequence=terminal_sequence,
                stop_cause=stop_cause,
                budget_exhaustion=budget,
                execution=result.execution if isinstance(result, ToolFailure) else None,
            )
        if cancellation is None:
            return None
        payload = cancellation.payload
        if (
            payload.get(action_key) != action_id
            or payload.get("owner") != context.owner
            or payload.get("revision_id") != context.revision_id
            or payload.get("tool_name") != request_call.tool_name
        ):
            raise ValueError("deferred tool cancellation changed its owner, revision, or driver identity")
        status_value = payload.get("status")
        if not _is_cancellation_status(status_value):
            raise ValueError("deferred tool cancellation event has an unknown terminal status")
        raw_stop_cause = payload.get("stop_cause")
        stop_cause = raw_stop_cause if is_stop_cause(raw_stop_cause) else None
        return ToolAwaitResult(
            request_id=request_id,
            owner=context.owner,
            action_id=action_id,
            session_id=context.session_id,
            revision_id=context.revision_id,
            tool_name=request_call.tool_name,
            status=status_value,
            result=None,
            terminal_sequence=cancellation.sequence,
            stop_cause=stop_cause,
            budget_exhaustion=BudgetExhaustion.from_payload(payload.get("budget_exhaustion")),
            execution=_execution_from_payload(payload.get("execution")),
        )
