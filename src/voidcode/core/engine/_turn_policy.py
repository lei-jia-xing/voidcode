"""Turn policy: tool approvals, budgets, abort checks, deferred calls, and readonly batch eligibility."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from ...sdk.tools import ToolCall, ToolEffect
from ..cancellation import Cancellation
from ..execution import _Execution, find_pending_deferred_request
from ..storage.store import StoredEvent
from ..usage import budget_block
from ._turn_contracts import CoreResult, TurnExecutionSnapshot
from ._turn_terminal import TurnTerminalMixin


class ToolApprovalAction(Enum):
    """Action selected by the tool approval gate."""

    INVOKE = "invoke"
    REQUEST = "request"
    REFUSE_UNATTENDED = "refuse_unattended"


@dataclass(frozen=True, slots=True)
class ToolApprovalState:
    """Typed facts needed to decide whether a tool may be invoked."""

    approval_required: bool
    policy_satisfied: bool
    interaction: Literal["interactive", "unattended"] | None


def decide_tool_approval(state: ToolApprovalState) -> ToolApprovalAction:
    """Select invoke, request, or unattended refusal without performing governance I/O."""
    if not state.approval_required or state.policy_satisfied:
        return ToolApprovalAction.INVOKE
    if state.interaction == "unattended":
        return ToolApprovalAction.REFUSE_UNATTENDED
    return ToolApprovalAction.REQUEST


class TurnPolicyMixin(TurnTerminalMixin):
    """Turn policy: owner budgets, abort checks, deferred calls, readonly batches."""

    def budget_admission(self, execution: _Execution) -> CoreResult | None:
        """Refuse dispatch when an active owner budget is already satisfied.

        Each metric is checked independently with its own unknown flag: a known
        input total with an unknown output total must still obey an input cap,
        and only the caps whose metric is genuinely unknown fail visibly.
        """
        for budget in self._host.session_budgets(execution.session.session_id):
            report = self._host.get_session_usage(
                execution.session.session_id,
                since_sequence=budget.since_sequence,
                session=execution.session,
            )
            block = budget_block(report, budget)
            if block is None:
                continue
            if block.unknown or block.exhaustion is None:
                return self.fail(execution, block.message)
            return self.stop(execution, block.message, stop_cause="limit_reached", budget_exhaustion=block.exhaustion)
        return None

    def abort_stop(self, execution: _Execution, session_abort: Cancellation | None) -> CoreResult | None:
        """Stop the run when the core or its session was cancelled."""
        if session_abort is not None and session_abort.cancelled:
            return self.stop(execution, session_abort.reason or "cancelled", stop_cause=session_abort.stop_cause or "user_stop")
        default_abort = self._host.default_abort
        if default_abort.cancelled:
            return self.stop(execution, default_abort.reason or "cancelled", stop_cause=default_abort.stop_cause or "shutdown")
        return None

    def next_deferred(self, execution: _Execution) -> StoredEvent | None:
        """Unsettled requests of this chain, in commit order; no synthetic provider turns."""
        pending = find_pending_deferred_request(
            execution.events,
            root_id=execution.cursor.root_id,
            background_action_id=execution.cursor.deferred_action_id,
            foreground_composition_id=execution.cursor.composition_id,
        )
        return None if pending is None else pending.event

    def _is_concurrent_readonly_call(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        call: ToolCall,
        *,
        scope: frozenset[str] | set[str] | tuple[str, ...] | None,
        effective_read_only: bool,
    ) -> bool:
        if scope is not None and call.tool_name not in scope:
            return False
        if execution.cursor.deferred_origin_tools is not None and call.tool_name not in execution.cursor.deferred_origin_tools:
            return False
        effective = self._host.catalog_tool(execution, snapshot, call.tool_name)
        if effective is None:
            return False
        definition = effective.definition
        if not frozenset(definition.effects).issubset({ToolEffect.READ}):
            return False
        if call.tool_name in snapshot.native_tools:
            return False
        if self._host.denial(call, definition, read_only=effective_read_only) is not None:
            return False
        matcher = getattr(snapshot.plugin_runtime, "pre_tool_hooks_for", None)
        if matcher is not None:
            if matcher(call.tool_name, frozenset(definition.effects)):
                return False
        elif any(call.tool_name in hook[1] or "*" in hook[1] for hook in snapshot.plugin_runtime.pre_tool_hooks):
            return False
        if self._host.needs_approval(definition) and not self._host.has_approval_policy(
            execution.session.session_id,
            call.tool_name,
            call.arguments,
            definition_digest=effective.digest,
            target_id=effective.target_id,
        ):
            return False
        return True

    def _concurrent_readonly_prefix(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        calls: Sequence[ToolCall],
    ) -> tuple[ToolCall, ...]:
        """Return the contiguous leading prefix of approval-free ``READ`` calls before any barrier."""
        scope = execution.session.tool_allowlist
        effective_read_only = self._host.session_read_only(execution.session.session_id) or execution.cursor.deferred_origin_readonly is True
        prefix: list[ToolCall] = []
        for call in calls:
            if not self._is_concurrent_readonly_call(
                execution,
                snapshot,
                call,
                scope=scope,
                effective_read_only=effective_read_only,
            ):
                break
            prefix.append(call)
        return tuple(prefix)

    def _can_run_concurrent_readonly(
        self,
        execution: _Execution,
        snapshot: TurnExecutionSnapshot,
        calls: Sequence[ToolCall],
    ) -> bool:
        return len(self._concurrent_readonly_prefix(execution, snapshot, calls)) == len(calls)
