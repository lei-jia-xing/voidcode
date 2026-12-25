"""Provider dispatch setup, turn streaming, and turn settlement for ``TurnDriver``."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

from ...sdk.codec import encode_provider_result
from ...sdk.hooks import ContextContribution, RequestWindow, TurnAbort
from ...sdk.provider import (
    ProviderDoneReason,
    ProviderExecutionError,
    ProviderReasoningEffort,
    ProviderRetryNotice,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from ...sdk.tools import ToolCall
from ..cancellation import Cancellation
from ..coverage import fit_output_tokens_to_context_window
from ..events import EventType
from ..execution import _Execution
from ..storage.store import (
    CheckpointBinding,
    CheckpointKind,
    ContinuationStatus,
    EventDraft,
    SessionOverlayRecord,
    SessionStatus,
)
from ._turn_contracts import MODEL_CONFIGURATION_GUIDANCE, CoreResult, TurnExecutionHost, TurnExecutionSnapshot
from .governance import request_window

MAX_PAUSED_TURN_CONTINUATIONS = 4


def _provider_error_status_code(exc: ProviderExecutionError) -> int | None:
    if isinstance(exc.details, Mapping):
        for key in ("status_code", "status"):
            raw = exc.details.get(key)
            if type(raw) is int:
                return raw
    return None


def _provider_error_hint(exc: ProviderExecutionError) -> str | None:
    provider = exc.provider_name or "<provider>"
    status = _provider_error_status_code(exc)
    if exc.kind == "missing_auth" or status in (401, 403):
        return f"check the API key or run `voidcode auth login {provider}`"
    if exc.kind == "not_configured":
        return f"configure [providers.{provider}] in voidcode.toml or run `voidcode auth login {provider}`"
    if exc.kind == "invalid_model":
        return f"check [model] model in voidcode.toml for provider {provider!r}"
    if exc.kind == "rate_limit":
        return "retry after a short wait or check provider rate limits"
    if exc.kind == "transient_failure":
        return f"verify network connectivity and base_url for provider {provider!r}, or retry"
    return None


def _format_provider_failure(exc: Exception, *, provider_name: str, attempts: int = 1) -> str:
    if isinstance(exc, ProviderExecutionError):
        if exc.kind == "provider_error" and exc.details and exc.details.get("network_failure") is True:
            target = f"{exc.provider_name}/{exc.model_name}"
            count = "1 attempt" if attempts == 1 else f"{attempts} attempts"
            return f"{target}: {exc.message} ({count})"
        hint = _provider_error_hint(exc)
        return f"provider failed: {exc} ({hint})" if hint else f"provider failed: {exc}"
    detail = str(exc) or type(exc).__name__
    return f"provider failed: {provider_name}: {detail}" if provider_name else f"provider failed: {detail}"


def _resolve_overlay_overrides(
    overlays: Sequence[SessionOverlayRecord],
) -> tuple[str | None, ProviderReasoningEffort | None]:
    model_owners = [row for row in overlays if row.model_override is not None]
    effort_owners = [row for row in overlays if row.reasoning_effort_override is not None]
    unique_models = {row.model_override for row in model_owners}
    unique_efforts = {row.reasoning_effort_override for row in effort_owners}
    if len(unique_models) > 1:
        owners = ", ".join(row.owner for row in model_owners)
        raise ValueError(f"conflicting active overlay model overrides from owners: {owners}")
    if len(unique_efforts) > 1:
        owners = ", ".join(row.owner for row in effort_owners)
        raise ValueError(f"conflicting active overlay reasoning_effort overrides from owners: {owners}")
    model_override = model_owners[0].model_override if model_owners else None
    effort_override = effort_owners[0].reasoning_effort_override if effort_owners else None
    return model_override, effort_override


@dataclass(frozen=True, slots=True)
class _ProviderDispatch:
    """One admitted provider dispatch: the request plus its billing identity."""

    request: ProviderTurnRequest
    window: RequestWindow
    catalog_digest: str
    provider_name: str
    model_name: str
    dispatch_id: str
    start_time_ms: int
    effective_abort: Cancellation

    @property
    def identity(self) -> dict[str, str]:
        return {"dispatch_id": self.dispatch_id, "provider": self.provider_name, "model": self.model_name}


def stream_provider_turn(
    host: TurnExecutionHost,
    snapshot: TurnExecutionSnapshot,
    execution: _Execution,
    request: ProviderTurnRequest,
    *,
    provider_name: str,
    dispatch_id: str,
    dispatch_sequence: int,
    first_token_ms: list[int] | None = None,
) -> ProviderTurnResult:
    """Aggregate one provider stream into propose_turn's turn shape, with progress."""
    session_id = execution.session.session_id

    def malformed(message: str) -> ProviderExecutionError:
        return ProviderExecutionError(
            kind="provider_error", provider_name=provider_name, model_name=request.model_name or "unknown", message=message, retryable=False
        )

    numbered = request if request.attempt > 0 else replace(request, attempt=1)
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    calls: dict[int, ToolCall] = {}
    pending: set[int] = set()
    metadata: dict[str, object] = {}
    usage = None
    done_reason: ProviderDoneReason = "unknown"
    finish_reason_reported = False
    saw_done = False
    bytes_flowed = False
    stream_t0 = time.monotonic()

    def _mark_first_byte(started: float = stream_t0) -> None:
        nonlocal bytes_flowed
        if not bytes_flowed:
            bytes_flowed = True
            if first_token_ms is not None and not first_token_ms:
                first_token_ms.append(max(0, int((time.monotonic() - started) * 1000)))

    for event in snapshot.plugin_runtime.stream_turn(numbered, provider=provider_name):
        if saw_done:
            raise malformed("provider stream continued after its terminal event")
        if event.kind == "delta":
            if event.channel not in ("text", "reasoning"):
                raise malformed("provider stream delta requires a text or reasoning channel")
            if not event.text:
                continue
            _mark_first_byte()
            parts = reasoning_parts if event.channel == "reasoning" else text_parts
            parts.append(event.text)
            host.commit_pipeline.report_provider_progress(
                session_id,
                run_id=execution.run_id,
                dispatch_id=dispatch_id,
                dispatch_sequence=dispatch_sequence,
                channel=event.channel,
                text_delta=event.text,
            )
        elif event.kind in ("tool_call_start", "tool_call_delta", "tool_call_end"):
            ordinal = event.tool_call_ordinal
            if type(ordinal) is not int or ordinal < 0:
                raise malformed("provider stream requires a non-negative tool call ordinal")
            if ordinal in calls:
                raise malformed("provider stream continued a completed tool call")
            if event.kind != "tool_call_end":
                pending.add(ordinal)
                if event.arguments_delta:
                    _mark_first_byte()
                continue
            _mark_first_byte()
            name, arguments, call_id = event.tool_name, event.parsed_arguments, event.tool_call_id
            if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
                raise malformed("provider stream ended with an incomplete tool call")
            if call_id is not None and (not isinstance(call_id, str) or not call_id):
                raise malformed("provider stream tool call id was malformed")
            calls[ordinal] = ToolCall(name, arguments, call_id)
            pending.discard(ordinal)
        elif event.kind == "error":
            raise ProviderExecutionError(
                kind=event.error_kind or "provider_error",
                provider_name=provider_name,
                model_name=request.model_name or "unknown",
                message=event.error or "provider stream failed",
                retryable=event.retryable,
                retry_after=event.retry_after,
            )
        elif event.kind == "done":
            saw_done = True
            if event.done_reason is not None:
                done_reason = event.done_reason
            if event.usage is not None:
                usage = event.usage
            if event.metadata:
                metadata.update(event.metadata)
                finish_reason_reported = bool(event.metadata.get("finish_reason_reported", finish_reason_reported))
        else:
            raise malformed(f"unknown provider stream event: {event.kind!r}")
    if not saw_done:
        raise ProviderExecutionError(
            kind="provider_error",
            provider_name=provider_name,
            model_name=request.model_name or "unknown",
            message="provider stream ended without a terminal event",
            retryable=not bytes_flowed,
        )
    if pending:
        raise malformed("provider stream ended with an incomplete tool call")
    return ProviderTurnResult(
        tool_calls=tuple(calls[index] for index in sorted(calls)),
        output="".join(text_parts),
        reasoning="".join(reasoning_parts) or None,
        usage=usage,
        done_reason=done_reason,
        finish_reason_reported=finish_reason_reported,
        metadata=metadata or None,
    )


def setup_provider_dispatch(
    host: TurnExecutionHost,
    execution: _Execution,
    dispatch_snapshot: TurnExecutionSnapshot,
    session_abort: Cancellation | None,
    default_abort: Cancellation,
    *,
    fail_fn: Callable[..., CoreResult],
    abort_stop_fn: Callable[[_Execution, Cancellation | None], CoreResult | None],
    budget_admission_fn: Callable[[_Execution], CoreResult | None],
) -> _ProviderDispatch | CoreResult:
    """Resolve model/context/tools and run final pre-bill admission checks."""
    cursor = execution.cursor
    if not execution.lifecycle_started:
        host.governance.lifecycle_events(execution, dispatch_snapshot, "session_start")
        execution.lifecycle_started = True
    try:
        overlays = host.session_overlay_records(execution.session.session_id)
        overlay_model, overlay_effort = _resolve_overlay_overrides(overlays)
    except ValueError as exc:
        return fail_fn(execution, str(exc))
    if execution.cursor.model_override is not None:
        model = execution.cursor.model_override
        reasoning_effort = dispatch_snapshot.config.reasoning_effort
    else:
        model = overlay_model or dispatch_snapshot.config.model
        reasoning_effort = overlay_effort if overlay_effort is not None else dispatch_snapshot.config.reasoning_effort
    if model is None:
        return fail_fn(execution, MODEL_CONFIGURATION_GUIDANCE)
    try:
        provider_name, model_name = host.validate_model_target(model, snapshot=dispatch_snapshot)
    except ValueError as exc:
        return fail_fn(execution, str(exc))
    # Settle any earlier dispatch of this run that never completed BEFORE
    # context assembly: observers see unknown usage exactly once, and any
    # budget they set (even a zero cap) or cancellation they raise is
    # already durable when the admission checks below read it.
    host.settle_unsettled_dispatches(execution)
    if dispatch_snapshot.plugin_runtime.has_before_turn_hooks:
        for _owner, decision in dispatch_snapshot.plugin_runtime.run_before_turn(
            session_id=execution.session.session_id,
            run_id=execution.run_id,
            logical_turn=execution.cursor.logical_turn,
            abort_signal=session_abort or default_abort,
        ):
            if isinstance(decision, TurnAbort):
                return fail_fn(execution, decision.reason)
            if isinstance(decision, ContextContribution):
                execution.ephemeral_steering.append(decision.content)
    try:
        catalog = host.governance.catalog(execution, dispatch_snapshot, refresh=True)
        visible_tools = host.governance.model_tools(execution, dispatch_snapshot, catalog)
        schema_chars = catalog.tool_schema_characters(visible_tools)
        messages = host.context_projection.messages(
            execution,
            model=model,
            tool_schema_characters=schema_chars,
        )
    except ValueError as exc:
        return fail_fn(execution, str(exc))
    except (OSError, RuntimeError) as exc:
        # Critical context/admission failure: the run finishes durably
        # failed before any intent is committed or provider is billed.
        return fail_fn(execution, f"context assembly failed: {type(exc).__name__}: {exc}")

    limits = dispatch_snapshot.plugin_runtime.provider_model_limits(provider_name, model_name)
    allocation = execution.projection_allocation
    prompt_tokens_est: int | None = None
    if (
        allocation is not None
        and allocation.rate_tokens_per_char is not None
        and allocation.rate_tokens_per_char > 0
        and not any(m.images for m in messages)
    ):
        wire_chars = sum(len(m.content or "") + len(m.reasoning or "") for m in messages) + schema_chars
        prompt_tokens_est = max(1, math.ceil(wire_chars * allocation.rate_tokens_per_char))
    fitted_max_output = fit_output_tokens_to_context_window(
        limits=limits,
        prompt_tokens_estimate=prompt_tokens_est,
    )

    effective_abort = session_abort or default_abort
    request = ProviderTurnRequest(
        messages=messages,
        available_tools=visible_tools,
        raw_model=model,
        provider_name=provider_name,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
        abort_signal=effective_abort,
        metadata={"session_id": execution.session.session_id},
        max_output_tokens=fitted_max_output,
    )

    dispatch_id = uuid4().hex
    start_time_ms = host.now_ms()
    # Final admission: context assembly may have taken a long RPC, so
    # re-check cancellation and budgets immediately before the native
    # call that reserves the root step and bills the provider.
    late_abort = abort_stop_fn(execution, session_abort)
    if late_abort is not None:
        return late_abort
    late_budget = budget_admission_fn(execution)
    if late_budget is not None:
        return late_budget
    # A fresh provider dispatch is a new logical turn. The current
    # native batch keeps this identity (checkpointed), so approvals,
    # tool reports, and resumes all attribute to the same turn.
    cursor.logical_turn = uuid4().hex

    return _ProviderDispatch(
        request=request,
        window=request_window(request, tool_schema_characters=schema_chars),
        catalog_digest=catalog.digest,
        provider_name=provider_name,
        model_name=model_name,
        dispatch_id=dispatch_id,
        start_time_ms=start_time_ms,
        effective_abort=effective_abort,
    )


def execute_provider_call(
    host: TurnExecutionHost,
    dispatch_snapshot: TurnExecutionSnapshot,
    execution: _Execution,
    dispatch: _ProviderDispatch,
    intent_seq: int,
    *,
    stream_fn: Callable[..., ProviderTurnResult],
    stop_fn: Callable[..., CoreResult],
    fail_fn: Callable[..., CoreResult],
    result_fn: Callable[..., CoreResult],
) -> CoreResult | Literal["continue"] | None:
    """Call the admitted provider (streaming or unary) and settle its turn."""
    first_token_ms: list[int] = []
    t0 = time.monotonic()

    attempts = 1

    def _on_retry(notice: ProviderRetryNotice) -> None:
        nonlocal attempts
        attempts = notice.attempt + 1
        host.commit_pipeline.report_provider_retry(
            execution.session.session_id,
            run_id=execution.run_id,
            dispatch_id=dispatch.dispatch_id,
            dispatch_sequence=intent_seq,
            provider=dispatch.provider_name,
            model=dispatch.model_name,
            attempt=notice.attempt,
            max_attempts=notice.max_attempts,
            delay_ms=max(0, int(round(notice.delay_seconds * 1000.0))),
            error_kind=notice.error_kind,
            message=notice.message,
        )

    observed_request = replace(dispatch.request, on_retry=_on_retry)
    try:
        if dispatch_snapshot.plugin_runtime.provider_supports_streaming(dispatch.provider_name):
            turn = stream_fn(
                dispatch_snapshot,
                execution,
                observed_request,
                provider_name=dispatch.provider_name,
                dispatch_id=dispatch.dispatch_id,
                dispatch_sequence=intent_seq,
                first_token_ms=first_token_ms,
            )
        else:
            turn = dispatch_snapshot.plugin_runtime.propose_turn(
                observed_request,
                provider=dispatch.provider_name,
            )
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
    except Exception as exc:
        # A join observing the first interrupted checkpoint must already
        # know why the run stopped. Commit the dispatch and run together.
        interrupted_payload: dict[str, object] = {
            "error": str(exc),
            "unknown_usage": True,
            "dispatch_sequence": intent_seq,
            **dispatch.identity,
            "elapsed_ms": max(0, int((time.monotonic() - t0) * 1000)),
        }
        if isinstance(exc, ProviderExecutionError):
            interrupted_payload["error_kind"] = exc.kind
            status_code = _provider_error_status_code(exc)
            if status_code is not None:
                interrupted_payload["status_code"] = status_code
            if exc.retryable is not None:
                interrupted_payload["retryable"] = exc.retryable
        interrupted = EventDraft(
            EventType.PROVIDER_INTERRUPTED,
            "core",
            "core",
            interrupted_payload,
        )
        if isinstance(exc, ProviderExecutionError) and dispatch.effective_abort.cancelled:
            return stop_fn(execution, str(exc), interrupted, stop_cause=dispatch.effective_abort.stop_cause)
        if (
            isinstance(exc, ProviderExecutionError)
            and exc.kind == "context_limit"
            and not execution.overflow_recovered
            and dispatch_snapshot.plugin_runtime.has_context_overflow_handlers
        ):
            host.commit_pipeline.commit(
                execution,
                SessionStatus.RUNNING,
                CheckpointKind.READY,
                interrupted,
            )
            recovered, _owner, changes = dispatch_snapshot.plugin_runtime.handle_context_overflow(
                session_id=execution.session.session_id,
                run_id=execution.run_id,
                provider=dispatch.provider_name,
                model=dispatch.model_name,
                error=str(exc),
                attempt=1,
                logical_turn=execution.cursor.logical_turn,
                root_action_id=execution.cursor.root_id or None,
                initial_root_budget=execution.cursor.initial_root_budget,
                abort_signal=dispatch.effective_abort,
            )
            error_events = tuple(
                EventDraft(
                    EventType.OBSERVER_ERROR,
                    "core",
                    "core",
                    {"owner": err["owner"], "error": err["error"]},
                )
                for err in changes.errors
            )
            if recovered:
                execution.overflow_recovered = True
                host.commit_pipeline.commit(
                    execution,
                    SessionStatus.RUNNING,
                    CheckpointKind.READY,
                    *error_events,
                    *changes.staged_events,
                    staged_state=changes.staged_state,
                    staged_continuations=changes.staged_continuations,
                    staged_cancellations=changes.staged_cancellations,
                    staged_budgets=changes.staged_budgets,
                )
                return "continue"
            return fail_fn(execution, _format_provider_failure(exc, provider_name=dispatch.provider_name, attempts=attempts), *error_events)
        return fail_fn(execution, _format_provider_failure(exc, provider_name=dispatch.provider_name, attempts=attempts), interrupted)

    return settle_model_turn(
        host,
        execution,
        turn,
        dispatch_snapshot,
        dispatch,
        intent_seq=intent_seq,
        elapsed_ms=elapsed_ms,
        ttft_ms=first_token_ms[0] if first_token_ms else None,
        stop_fn=stop_fn,
        fail_fn=fail_fn,
        result_fn=result_fn,
    )


def settle_model_turn(
    host: TurnExecutionHost,
    execution: _Execution,
    turn: ProviderTurnResult,
    dispatch_snapshot: TurnExecutionSnapshot,
    dispatch: _ProviderDispatch,
    *,
    intent_seq: int,
    elapsed_ms: int,
    ttft_ms: int | None,
    stop_fn: Callable[..., CoreResult],
    fail_fn: Callable[..., CoreResult],
    result_fn: Callable[..., CoreResult],
) -> CoreResult | Literal["continue"] | None:
    """Validate and commit a completed provider turn."""
    execution.overflow_recovered = False
    cursor = execution.cursor
    cursor.step += 1

    ids = [call.tool_call_id for call in turn.tool_calls]
    has_duplicate_or_missing_ids = any(not identity for identity in ids) or len(ids) != len(set(ids))
    invalid_done_reason = turn.done_reason not in {"stop", "tool_calls", "completed", "pause_turn"}

    model_turn_payload: dict[str, object] = {
        "result": encode_provider_result(turn),
        "dispatch_sequence": intent_seq,
        **dispatch.identity,
        "elapsed_ms": elapsed_ms,
        "tool_catalog_digest": dispatch.catalog_digest,
    }
    if ttft_ms is not None:
        model_turn_payload["ttft_ms"] = ttft_ms
    model_turn = EventDraft(EventType.MODEL_TURN, "provider", "model", model_turn_payload)
    if dispatch.effective_abort.cancelled and turn.done_reason == "cancelled":
        return stop_fn(execution, dispatch.effective_abort.reason or "run cancelled", model_turn, stop_cause=dispatch.effective_abort.stop_cause)

    if has_duplicate_or_missing_ids:
        return fail_fn(execution, "provider returned missing/duplicate native call identities", model_turn)

    if invalid_done_reason:
        return fail_fn(execution, f"provider did not complete its turn: {turn.done_reason}", model_turn)

    if turn.done_reason == "tool_calls" and not turn.tool_calls:
        return fail_fn(execution, "provider indicated tool calls but returned none", model_turn)

    if turn.tool_calls:
        # A native batch starts at its first member, and the checkpoint
        # references this exact appended turn in the same transaction:
        # a crash can never leave a batch event without its checkpoint ref.
        execution.paused_turn_continuations = 0
        cursor.next_call = 0
        host.commit_pipeline.commit(
            execution,
            SessionStatus.RUNNING,
            CheckpointKind.READY,
            model_turn,
            checkpoint_bindings=(CheckpointBinding("batch_sequence", EventType.MODEL_TURN),),
        )
    elif turn.done_reason == "pause_turn":
        execution.paused_turn_continuations += 1
        if execution.paused_turn_continuations > MAX_PAUSED_TURN_CONTINUATIONS:
            return fail_fn(execution, "provider exceeded pause_turn continuation limit", model_turn)
        host.commit_pipeline.commit(execution, SessionStatus.RUNNING, CheckpointKind.READY, model_turn)
        return "continue"
    else:
        execution.paused_turn_continuations = 0
        if (cursor.max_steps is None or cursor.step < cursor.max_steps) and host.delegation.remind_parent(execution):
            host.commit_pipeline.commit(execution, SessionStatus.RUNNING, CheckpointKind.READY, model_turn)
            return "continue"
        host.commit_pipeline.commit(
            execution,
            SessionStatus.COMPLETED,
            CheckpointKind.TERMINAL,
            model_turn,
            EventDraft(
                EventType.RUN_COMPLETED,
                "core",
                "core",
                {
                    "logical_turn": execution.cursor.logical_turn,
                    **host.measured_run_elapsed_fields(execution, now_ms=host.now_ms()),
                },
            ),
            *host.governance.lifecycle_events(execution, dispatch_snapshot, "session_end", status="completed"),
            completed_continuation_id=execution.cursor.continuation_id,
            completed_continuation_status=ContinuationStatus.COMPLETED,
        )
        return result_fn(execution, output=turn.output, stop_cause="completed")

    return None
