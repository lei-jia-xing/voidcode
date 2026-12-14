"""Lifecycle hooks, tool gates, context contributions, and generation retirement."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from types import TracebackType
from typing import TYPE_CHECKING, Literal, Self
from uuid import uuid4

from voidcode.sdk.hooks import (
    ContextContribution,
    ContextOverflowContext,
    DynamicContextSegment,
    PostToolDecision,
    PreToolDecision,
    RunLifecycle,
    ToolIntent,
    ToolOutcome,
    ToolOutputReplacement,
    ToolPolicyAllow,
    ToolPolicyAsk,
    ToolPolicyDecision,
    ToolPolicyDeny,
    ToolPolicyIntent,
    ToolRewrite,
    TurnAbort,
    TurnGuardDecision,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import (
    BackgroundActionStatus,
    ContextContributionFailed,
    ContextTransformFailed,
)
from voidcode.sdk.tools import Change, ToolOutput

from ..services import RuntimeServices
from ..storage.store import (
    ContinuationRecord,
    ContinuationStatus,
)
from ._contracts import CallbackChanges
from ._facts import PluginFacts

if TYPE_CHECKING:
    from . import PluginRuntime


class PluginLifecycle(PluginFacts):
    """Lifecycle hooks, tool gates, context contributions, and generation retirement."""

    def notify_background_action(self) -> None:
        """Wake the background driver loop; the default no-op keeps callback-free runtimes working."""
        callback = self.background_action_notify_callback
        if callback is not None:
            callback()

    def background_action_status(self, record: ContinuationRecord) -> BackgroundActionStatus:
        """Project one background action row to its owner-visible status; the core sets liveness.

        `interrupted` is reported when the row is claimed but its claim identity no longer
        verifies live. The verification callback is core-owned; without it a claimed row
        reports `interrupted`.
        """
        error_value = record.payload.get("error")
        error = error_value if isinstance(error_value, str) and error_value else None
        claimed = record.status
        if claimed in (ContinuationStatus.COMPLETED, ContinuationStatus.FAILED, ContinuationStatus.CANCELLED):
            return BackgroundActionStatus(action_id=record.continuation_id, status=claimed.value, error=error)
        if claimed is ContinuationStatus.PENDING:
            return BackgroundActionStatus(action_id=record.continuation_id, status=ContinuationStatus.PENDING.value)
        live = False
        verify = self.background_claim_live_callback
        if verify is not None:
            try:
                live = bool(verify(record))
            except Exception:
                live = False
        return BackgroundActionStatus(
            action_id=record.continuation_id,
            status="running" if live else "interrupted",
            error=error,
        )

    def run_lifecycle(
        self: PluginRuntime,
        owner: str,
        kind: Literal["session_start", "session_end"],
        *,
        session_id: str,
        run_id: str,
        logical_turn: str = "",
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
        readonly: bool = True,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> str | None:
        """Notify one owner's lifecycle hook; returns its note (never a decision)."""
        callback = self._lifecycle_hooks.get((owner, kind))
        if callback is None:
            return None
        lifecycle = RunLifecycle(
            phase="start" if kind == "session_start" else "end",
            session_id=session_id,
            run_id=run_id,
            logical_turn=logical_turn,
            status=status,
            error=error if isinstance(error, str) and error else None,
        )
        lease = self._open_lease(
            owner=owner,
            session_id=session_id,
            run_id=run_id,
            invocation_id=uuid4().hex,
            readonly=readonly,
            actor="plugin",
            hook=True,
            abort_signal=abort_signal,
        )
        context = ToolContext(
            workspace=self.workspace,
            session_id=session_id,
            run_id=run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=self.revision_id,
            actor="plugin",
            logical_turn=logical_turn,
            abort_signal=abort_signal,
        )
        services = RuntimeServices(self, lease)
        try:
            note = callback(lifecycle, context, services)
        except Exception as exc:
            raise RuntimeError(f"Lifecycle hook failed: {type(exc).__name__}: {exc}") from exc
        finally:
            self._revoke_lease(lease)
        if note is not None and not isinstance(note, str):
            raise ValueError(f"{kind} hook of {owner} must return str or None")
        return note

    def pre_tool(
        self: PluginRuntime,
        owner: str,
        *,
        session_id: str,
        run_id: str,
        tool_name: str,
        tool_call_id: str | None,
        arguments: Mapping[str, object],
        readonly: bool,
        logical_turn: str = "",
        abort_signal: ProviderAbortSignal | None = None,
    ) -> PreToolDecision:
        """Ask one owner's pre-tool gate whether this call may run.

        Returns a denial reason, a :class:`ToolRewrite` replacing the arguments, or
        None to allow unchanged. A failure on this path is the caller's to treat as a
        refusal (fail-closed).
        """
        lease = self._open_lease(
            owner=owner,
            session_id=session_id,
            run_id=run_id,
            invocation_id=uuid4().hex,
            readonly=readonly,
            actor="plugin",
            hook=True,
            abort_signal=abort_signal,
        )
        intent = ToolIntent(tool_name=tool_name, tool_call_id=tool_call_id, arguments=json_wire_object(arguments))
        context = ToolContext(
            workspace=self.workspace,
            session_id=session_id,
            run_id=run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=self.revision_id,
            actor="plugin",
            logical_turn=logical_turn,
            abort_signal=abort_signal,
        )
        services = RuntimeServices(self, lease)
        try:
            for entry in self._pre_tool_hooks:
                if entry.owner != owner:
                    continue
                try:
                    decision = entry.callback(intent, context, services)
                except Exception as exc:
                    raise RuntimeError(f"Gate failed: {type(exc).__name__}: {exc}") from exc
                if decision is None:
                    continue
                if isinstance(decision, ToolRewrite):
                    return decision
                if not isinstance(decision, str) or not decision.strip():
                    raise ValueError(f"pre_tool gate of {entry.owner} must return a non-empty reason, a ToolRewrite, or None")
                return decision
            return None
        finally:
            self._revoke_lease(lease)

    def tool_policy(
        self: PluginRuntime,
        owner: str,
        intent: ToolPolicyIntent,
        *,
        session_id: str,
        run_id: str,
        readonly: bool,
        logical_turn: str = "",
        abort_signal: ProviderAbortSignal | None = None,
    ) -> ToolPolicyDecision:
        """Ask the generation's tool policy to rule on one effective call.

        Runs under a hook lease (observe-only, like a pre-tool gate). The caller
        is responsible for treating a failure here as a refusal (fail-closed).
        """
        lease = self._open_lease(
            owner=owner,
            session_id=session_id,
            run_id=run_id,
            invocation_id=uuid4().hex,
            readonly=readonly,
            actor="plugin",
            hook=True,
            abort_signal=abort_signal,
        )
        context = ToolContext(
            workspace=self.workspace,
            session_id=session_id,
            run_id=run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=self.revision_id,
            actor="plugin",
            logical_turn=logical_turn,
            abort_signal=abort_signal,
        )
        services = RuntimeServices(self, lease)
        try:
            if self._tool_policy is None or self._tool_policy.owner != owner:
                raise ValueError(f"tool policy of {owner} is not admitted in this generation")
            callback = self._tool_policy.callback
            try:
                decision = callback(intent, context, services)
            except Exception as exc:
                raise RuntimeError(f"Tool policy failed: {type(exc).__name__}: {exc}") from exc
            if not isinstance(decision, (ToolPolicyAllow, ToolPolicyAsk, ToolPolicyDeny)):
                raise ValueError(f"tool policy of {owner} must return a ToolPolicyAllow, ToolPolicyAsk, or ToolPolicyDeny")
            return decision
        finally:
            self._revoke_lease(lease)

    def post_tool(
        self: PluginRuntime,
        owner: str,
        *,
        session_id: str,
        run_id: str,
        tool_name: str,
        tool_call_id: str | None,
        status: Literal["ok", "error", "cancelled"],
        text: str,
        arguments: Mapping[str, object],
        readonly: bool,
        logical_turn: str = "",
        changes: tuple[Change, ...] = (),
        output: ToolOutput | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> PostToolDecision:
        """Run one owner's post-tool hook inside the governed invocation.

        The hook observes a settled result under its own lease: it cannot start nested
        governed work. Its failure is the caller's to record. A returned
        :class:`ToolOutputReplacement` is handed back verbatim; the governance layer
        owns the bounds/schema checks before anything is applied.
        """
        lease = self._open_lease(
            owner=owner,
            session_id=session_id,
            run_id=run_id,
            invocation_id=uuid4().hex,
            readonly=readonly,
            actor="plugin",
            hook=True,
            abort_signal=abort_signal,
        )
        outcome = ToolOutcome(
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            status=status,
            text=text,
            arguments=json_wire_object(arguments),
            changes=changes,
            output=output,
        )
        context = ToolContext(
            workspace=self.workspace,
            session_id=session_id,
            run_id=run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=self.revision_id,
            actor="plugin",
            logical_turn=logical_turn,
            abort_signal=abort_signal,
        )
        services = RuntimeServices(self, lease)
        try:
            decision: PostToolDecision = None
            for entry in self._post_tool_hooks:
                if entry.owner != owner:
                    continue
                try:
                    returned = entry.callback(outcome, context, services)
                except Exception as exc:
                    raise RuntimeError(f"Hook failed: {type(exc).__name__}: {exc}") from exc
                if returned is None:
                    continue
                if isinstance(returned, ToolOutputReplacement):
                    decision = returned
                    continue
                if not isinstance(returned, str):
                    raise ValueError(f"post_tool hook of {entry.owner} must return str, a ToolOutputReplacement, or None")
                decision = returned
            return decision
        finally:
            self._revoke_lease(lease)

    def collect_context_segments(
        self: PluginRuntime,
        session_id: str,
        *,
        run_id: str = "",
        logical_turn: str = "",
    ) -> tuple[tuple[DynamicContextSegment, ...], tuple[DynamicContextSegment, ...]]:
        """Collect contributed context as (static, dynamic) segments, in callback order."""
        static: list[DynamicContextSegment] = []
        dynamic: list[DynamicContextSegment] = []
        for plugin_id, callback in self._context_callbacks.items():
            lease = self._open_lease(owner=plugin_id, session_id=session_id, run_id=run_id, invocation_id=uuid4().hex, readonly=True, actor="plugin")
            context = ToolContext(
                workspace=self.workspace,
                session_id=session_id,
                run_id=run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=self.revision_id,
                actor="plugin",
                logical_turn=logical_turn,
            )
            services = RuntimeServices(self, lease)
            try:
                contribution = callback(context, services)
            except Exception as exc:
                raise ContextContributionFailed(f"Context provider {plugin_id} failed: {type(exc).__name__}: {exc}") from exc
            finally:
                self._revoke_lease(lease)
            if isinstance(contribution, ContextContribution):
                segment = DynamicContextSegment(owner=plugin_id, content=contribution.content, role=contribution.role)
                (static if contribution.cache_scope == "static" else dynamic).append(segment)
        return tuple(static), tuple(dynamic)

    def contribute_context(
        self: PluginRuntime,
        session_id: str,
        *,
        run_id: str = "",
        logical_turn: str = "",
    ) -> tuple[dict[str, object], ...]:
        static, dynamic = self.collect_context_segments(session_id, run_id=run_id, logical_turn=logical_turn)
        return tuple(
            {"type": "text", "content": segment.content, "owner": segment.owner, "role": segment.role, "cache_scope": scope}
            for scope, segments in (("static", static), ("dynamic", dynamic))
            for segment in segments
        )

    def transform_context(
        self: PluginRuntime,
        segments: tuple[DynamicContextSegment, ...],
        *,
        session_id: str,
        run_id: str = "",
        logical_turn: str = "",
    ) -> tuple[DynamicContextSegment, ...]:
        """Chain registered dynamic-context transforms over ``segments``.

        Each transform sees the previous replacement. A failure or malformed return
        raises :class:`ContextTransformFailed` naming the owner; the caller owns the
        fail-closed fallback (the untransformed window stands).
        """
        current = tuple(segments)
        for plugin_id, callback in self._context_transform_callbacks.items():
            lease = self._open_lease(
                owner=plugin_id, session_id=session_id, run_id=run_id, invocation_id=uuid4().hex, readonly=True, actor="plugin", hook=True
            )
            context = ToolContext(
                workspace=self.workspace,
                session_id=session_id,
                run_id=run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=self.revision_id,
                actor="plugin",
                logical_turn=logical_turn,
            )
            services = RuntimeServices(self, lease)
            try:
                result = callback(current, context, services)
            except Exception as exc:
                raise ContextTransformFailed(f"Context transform by {plugin_id} failed: {type(exc).__name__}: {exc}", owner=plugin_id) from exc
            finally:
                self._revoke_lease(lease)
            if result is None:
                continue
            if not isinstance(result, tuple) or any(not isinstance(segment, DynamicContextSegment) for segment in result):
                raise ContextTransformFailed(
                    f"Context transform by {plugin_id} must return a tuple of DynamicContextSegment or None",
                    owner=plugin_id,
                )
            current = result
        return current

    @property
    def has_before_turn_hooks(self) -> bool:
        """Whether any admitted plugin registered a ``before_turn`` guard hook."""
        return bool(self._before_turn_callbacks)

    def run_before_turn(
        self: PluginRuntime,
        *,
        session_id: str,
        run_id: str,
        logical_turn: str = "",
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[tuple[str, TurnGuardDecision], ...]:
        """Run admitted ``before_turn`` guard hooks in sorted owner order under read-only leases."""
        decisions: list[tuple[str, TurnGuardDecision]] = []
        for plugin_id in sorted(self._before_turn_callbacks):
            callback = self._before_turn_callbacks[plugin_id]
            lease = self._open_lease(
                owner=plugin_id,
                session_id=session_id,
                run_id=run_id,
                invocation_id=uuid4().hex,
                readonly=True,
                actor="plugin",
                internal_work=False,
                abort_signal=abort_signal,
            )
            context = ToolContext(
                workspace=self.workspace,
                session_id=session_id,
                run_id=run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=self.revision_id,
                actor="plugin",
                logical_turn=logical_turn,
                abort_signal=abort_signal,
            )
            services = RuntimeServices(self, lease)
            try:
                decision = callback(context, services)
                if decision is not None and not isinstance(decision, (ContextContribution, TurnAbort)):
                    raise ValueError(f"before_turn hook of {plugin_id} must return ContextContribution, TurnAbort, or None")
            except Exception as exc:
                decisions.append((plugin_id, TurnAbort(f"before_turn hook {plugin_id} failed: {type(exc).__name__}: {exc}")))
                break
            finally:
                self._revoke_lease(lease)
            if decision is not None:
                decisions.append((plugin_id, decision))
                if isinstance(decision, TurnAbort):
                    break
        return tuple(decisions)

    @property
    def has_context_overflow_handlers(self) -> bool:
        """Whether any admitted plugin registered a ``context_overflow`` recovery hook."""
        return bool(self._context_overflow_callbacks)

    def handle_context_overflow(
        self: PluginRuntime,
        *,
        session_id: str,
        run_id: str,
        provider: str,
        model: str,
        error: str,
        attempt: int = 1,
        logical_turn: str = "",
        root_action_id: str | None = None,
        initial_root_budget: int | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[bool, str | None, CallbackChanges]:
        """Run admitted ``context_overflow`` handlers in sorted owner order until one recovers."""
        overflow = ContextOverflowContext(provider=provider, model=model, error=error, attempt=attempt)
        errors: list[dict[str, str]] = []
        for plugin_id in sorted(self._context_overflow_callbacks):
            callback = self._context_overflow_callbacks[plugin_id]
            lease = self._open_lease(
                owner=plugin_id,
                session_id=session_id,
                run_id=run_id,
                invocation_id=uuid4().hex,
                readonly=False,
                actor="plugin",
                internal_work=True,
                root_action_id=root_action_id,
                initial_root_budget=initial_root_budget,
                abort_signal=abort_signal,
            )
            context = ToolContext(
                workspace=self.workspace,
                session_id=session_id,
                run_id=run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=self.revision_id,
                actor="plugin",
                logical_turn=logical_turn,
                abort_signal=abort_signal,
            )
            services = RuntimeServices(self, lease)
            try:
                recovered = callback(overflow, context, services)
                if type(recovered) is not bool:
                    raise ValueError(f"context_overflow hook of {plugin_id} must return bool")
                if recovered:
                    frozen = self.freeze_staged(lease)
                    return (
                        True,
                        plugin_id,
                        CallbackChanges(
                            staged_state=frozen.state,
                            staged_events=frozen.events,
                            staged_continuations=frozen.continuations,
                            staged_cancellations=frozen.cancellations,
                            staged_wakeups=frozen.wakeups,
                            staged_wakeup_cancels=frozen.wakeup_cancels,
                            staged_budgets=frozen.budget_updates(default_owner=lease.identity.owner),
                            errors=tuple(errors),
                        ),
                    )
            except Exception as exc:
                errors.append({"owner": plugin_id, "error": f"context_overflow failed: {type(exc).__name__}: {exc}"})
            finally:
                self._revoke_lease(lease)
        return (False, None, CallbackChanges(errors=tuple(errors)))

    def _forget_module(self, name: str) -> None:
        sys.modules.pop(name, None)

    def close(self) -> None:
        """Retire this generation: stop its services, run close callbacks, unimport its modules."""
        if self._closed:
            return
        self._closed = True
        with self._lease_lock:
            for lease in self._active_leases.values():
                lease.revoked = True
            self._active_leases.clear()
            self._claimed_services.clear()
            self._cancel_events.clear()
        # Child and service processes started by this generation stop with it. Detached
        # background jobs live in the core-owned ProcessHost and survive a generation swap;
        # Core.close() is the owner shutdown that stops them.
        try:
            self.processes.reap_all()
        finally:
            self.processes.stop_services()
        # Run close callbacks for loaded plugins, propagating first error after unimport.
        # A hung callback blocks retire until core restart — there is no kill isolation.
        first_error: BaseException | None = None
        for plugin in self._plugins.values():
            if plugin.close is not None and callable(plugin.close):
                try:
                    plugin.close()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
        # Unimport generation namespaces so reloaded generations avoid stale modules.
        try:
            for name in self._modules:
                self._forget_module(name)
            self._modules.clear()
        finally:
            if first_error is not None:
                raise first_error

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
