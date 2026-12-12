"""Background driver dispatch, foreground composition execution, and lease commits."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from ..sdk.codec import decode_tool_call, encode_tool_call, encode_tool_result
from ..sdk.foreground import CompositionDraft
from ..sdk.hooks import StopCause
from ..sdk.invocation import ToolContext
from ..sdk.json_values import own_json_object
from ..sdk.services import PluginBudget, PluginServices
from ..sdk.tools import ToolFailure
from ._background_contexts import BackgroundContext, _ForegroundCompositionContext
from ._background_contracts import BackgroundExecutionHost
from .activation_coordinator import ActivationFenced
from .background_actions import BackgroundActionRegistry
from .cancellation import _EventAbortSignal
from .events import EventType
from .execution import wire_object
from .storage.store import (
    ContinuationRecord,
    ContinuationStatus,
    EventDraft,
    SequenceConflict,
    StagedBudgetUpdate,
    StagedCancellation,
    StoreConflict,
)

if TYPE_CHECKING:
    from .background_execution import BackgroundExecution


def cancel_foreground_service_process(
    host: BackgroundExecutionHost,
    context: _ForegroundCompositionContext,
    process_id: str,
) -> None:
    """Validate and forward foreground composition service-process cancellation."""
    if not isinstance(process_id, str) or not process_id:
        raise ValueError("foreground process cancellation requires a non-empty process id")
    host.cancel_foreground_service_process(
        process_id,
        owner=context.owner,
        session_id=context.session_id,
        revision_id=context.revision_id,
    )


def drive_background_action(
    execution: BackgroundExecution,
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    claimed: ContinuationRecord,
    abort: threading.Event,
) -> None:
    """Run one claimed action's owner driver, then settle the row terminally."""
    action_id = claimed.continuation_id
    terminal = ContinuationStatus.COMPLETED
    failure: str | None = None
    foreground = False
    stop_cause: StopCause | None = None
    terminal_event_committed = False
    try:
        if abort.is_set() or host.closed:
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
            terminal, failure, terminal_event_committed = drive_foreground_composition(
                execution,
                host,
                background,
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
                execution,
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
                activation_requested=host.activation_requested,
            )
            snapshot = host.snapshot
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
        stop_cause = background.abort_cause(action_id)
    try:
        host.store.complete_background_action(action_id, status=terminal, error=failure)
    except StoreConflict:
        # The only provable race: a concurrent cancel settled the row first, so the
        # driver's outcome is moot against an already-terminal row. Anything else
        # propagates visibly out of the worker; cleanup still runs in `finally`.
        pass
    finally:
        background.settle_driver(action_id)
    if foreground:
        try:
            if host.closed:
                return
            if not terminal_event_committed:
                status: Literal["cancelled", "interrupted", "failed"]
                status = "interrupted" if stop_cause == "shutdown" else ("cancelled" if terminal is ContinuationStatus.CANCELLED else "failed")
                reason = failure or "foreground composition stopped before staging a terminal result"
                terminal_event_committed = host.settle_foreground_composition(action_id, reason, status=status)
            if terminal_event_committed:
                host.adopt_foreground_composition(action_id)
        except RuntimeError as exc:
            if not host.closed or str(exc) != "engine is closed":
                raise


def drive_foreground_composition(
    execution: BackgroundExecution,
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    claimed: ContinuationRecord,
    action: Mapping[str, object],
    abort: threading.Event,
    root_action_id: str,
    root_budget: int | None,
    origin_visible_tools: tuple[str, ...] | None,
    origin_readonly: bool | None,
) -> tuple[ContinuationStatus, str | None, bool]:
    """Validate durable bindings for one parked foreground composition, execute its driver, and settle it."""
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
    events = host.store.events(claimed.session_id)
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
    session = host.store.session(claimed.session_id)
    if session.run_id != action.get("run_id"):
        raise StoreConflict(f"foreground composition {action_id!r} belongs to a retired run")
    checkpoint = host.store.checkpoint(claimed.session_id)
    if (
        checkpoint is None
        or checkpoint.revision_id != claimed.revision_id
        or checkpoint.run_id != session.run_id
        or checkpoint.payload.get("composition_id") != action_id
        or checkpoint.payload.get("composition_owner") != claimed.owner
        or checkpoint.payload.get("composition_sequence") != request.sequence
    ):
        raise StoreConflict(f"foreground composition {action_id!r} is no longer bound by the session checkpoint")
    root_state = host.store.root_budget_state(root_action_id)
    if root_budget is None and root_state is not None:
        raise StoreConflict(f"foreground composition {action_id!r} captured an uncapped root with a finite budget row")
    if root_budget is not None and (root_state is None or root_state[0] < root_budget):
        raise StoreConflict(f"foreground composition {action_id!r} lost its captured finite root authorization")
    if root_budget is not None and (type(root_budget) is not int or root_budget < 0):
        raise StoreConflict(f"foreground composition {action_id!r} has an invalid captured root budget")
    if origin_visible_tools is None or origin_readonly is None:
        raise StoreConflict(f"foreground composition {action_id!r} has no captured tool-wait authority")
    snapshot = host.snapshot
    if snapshot is None or snapshot.revision_id != claimed.revision_id:
        raise InterruptedError(f"foreground composition {action_id!r} belongs to a retired revision")
    driver = snapshot.plugin_runtime.foreground_composition_driver(claimed.owner)
    if driver is None:
        raise StoreConflict(f"owner {claimed.owner!r} registers no foreground composition driver")
    context = _ForegroundCompositionContext(
        execution,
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
            stop_cause = background.abort_cause(action_id)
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
        if abort.is_set() and background.abort_cause(action_id) == "owner_cancel":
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
    host.commit_pipeline.commit_public_staged(
        claimed.session_id,
        revision_id=claimed.revision_id,
        events=(EventDraft(EventType.COMPOSITION_SETTLED, "core", "plugin", payload),),
        root_action_id=root_action_id,
        initial_root_budget=root_budget,
    )
    return (ContinuationStatus.FAILED if failure is not None and terminal_status == "failed" else ContinuationStatus.COMPLETED), failure, True


def invoke_driver_callback[T](
    host: BackgroundExecutionHost,
    background: BackgroundActionRegistry,
    context: BackgroundContext | _ForegroundCompositionContext,
    callback: Callable[[ToolContext, PluginServices], T],
) -> T:
    """Run one background or foreground driver step under a fresh owner-bound lease."""
    from .services import RuntimeServices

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
                interactive=foreground,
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
                    host.commit_pipeline.commit_public_staged(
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
    background.notify_tool_waiters()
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
