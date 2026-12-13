"""State, child delegation, and scheduled-work service Protocols."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from .artifacts import ArtifactPageReader, BackgroundActionStatus, ToolAwaitResult, ToolInvocationReceipt
from .common import NoticeLevel
from .projections import (
    ActiveOverlayEntry,
    CancelSubtreeReceipt,
    ChildOutcome,
    ChildPublicationDraft,
    ChildSendReceipt,
    DescendantNode,
    OverlayState,
    ParentSendReceipt,
    SessionInfo,
)

if TYPE_CHECKING:
    from ..invocation import ToolContext
    from ..provider import ProviderReasoningEffort
    from .protocols import PluginServices


@runtime_checkable
class BackgroundContext(Protocol):
    """The long-lived handle a background driver keeps across its whole action."""

    @property
    def action_id(self) -> str:
        """The durable continuation identity this driver run was claimed for."""
        ...

    @property
    def payload(self) -> Mapping[str, object]:
        """The immutable JSON object enqueued with the action."""
        ...

    @property
    def session_id(self) -> str:
        """The session whose state and child work this driver acts on."""
        ...

    @property
    def abort_signal(self) -> threading.Event:
        """Set when the owner cancels or the core shuts down; the driver polls it."""
        ...

    @property
    def activation_requested(self) -> threading.Event:
        """Set while a capability activation is trying to take the dispatch fence.

        A long-running driver should stop starting new dispatches (and leave its current
        one promptly) so activation can drain; the signal clears if the attempt is refused.
        """
        ...

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        """Run `callback` under a fresh owner/revision-bound lease and commit its staged work.

        Each invoke is one atomic commit: state, events, and enqueues land durably before it
        returns, so a crash loses at most the in-flight callback. The services object must not
        escape the callback. When the abort signal is set, invoke raises `InterruptedError`
        and commits nothing.
        """
        ...

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        """Wait outside a callback lease for this action's exact deferred tool request.

        The implementation releases the callback/activation guards before waiting. Calling
        this reentrantly from an `invoke` callback is refused rather than deadlocking.
        """
        ...


@runtime_checkable
class StateServices(Protocol):
    """Session and plugin state: lease identity, state CAS, event staging, window projections and overlays."""

    @property
    def owner(self) -> str:
        """The admitted plugin identity bound to this live invocation lease."""
        ...

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        """Fetch current state and version for the bound owner in the given scope."""
        ...

    def replace_state(
        self,
        state: Mapping[str, object],
        expected_version: int,
        scope: Literal["session", "workspace"] = "session",
    ) -> int:
        """Stage optimistic concurrency state replacement for the bound owner."""
        ...

    def stage_event(self, event_type: str, payload: Mapping[str, object]) -> None:
        """Stage a plugin-namespaced event to be committed atomically with this turn."""
        ...

    def emit_notice(
        self,
        message: str,
        *,
        level: NoticeLevel = "info",
        ephemeral: bool = False,
        detail_uri: str | None = None,
    ) -> None:
        """Emit a bounded plugin notice surfaced by clients without entering model history."""
        ...

    def project_window(
        self,
        *,
        covered_from_sequence: int,
        covered_to_sequence: int,
        replacement: str,
    ) -> None:
        """Declare the projection that replaces a committed prefix of this session's window.

        The core verifies the boundary (it must end a completed native batch) and measures the
        accounting itself: the covered bytes are the encoded size of the replaced events, and the
        dropped bytes are what the replacement does not carry. A projection that would grow the
        window is refused. Events are never rewritten; only assembly substitutes the replacement.
        """
        ...

    def window_projection(self) -> Mapping[str, object] | None:
        """The session's current verified projection (coverage, replacement, measured accounting)."""
        ...

    def set_overlay(
        self,
        tier: Literal["read-only"] = "read-only",
        *,
        model: str | None = None,
        reasoning_effort: ProviderReasoningEffort | None = None,
    ) -> None:
        """Tighten the bound session with an owner-owned restrictive overlay.

        Overlays can only restrict; optional model/reasoning_effort overrides only affect
        turns while active (child birth.model takes precedence over overlays). An owner
        revokes exactly its own row, and the core's frozen policy is never affected.
        """
        ...

    def clear_overlay(self) -> bool:
        """Revoke this owner's own overlay; returns whether one was active."""
        ...

    def overlay_active(self) -> bool:
        """Whether this owner's read-only overlay is active on the bound session.

        Reads the same session-overlay truth the core's effective read-only stance uses;
        another owner's overlay and the frozen core policy are not reported here.
        """
        ...

    def overlay_state(self) -> OverlayState | None:
        """Return this owner's active overlay state (tier and optional overrides), or None."""
        ...

    def list_overlays(self) -> tuple[ActiveOverlayEntry, ...]:
        """Return every active restrictive overlay on the bound session, ordered by owner."""
        ...

    def session_read_only(self) -> bool:
        """Effective read-only for the bound session: the frozen core policy or any owner overlay."""
        ...

    def session_local_dir(self, *, create: bool = False) -> Path:
        """Resolved root directory backing ``local://`` URIs for this session."""
        ...


@runtime_checkable
class ToolSourceServices(ArtifactPageReader, Protocol):
    """Narrow passive services available while composing a tool catalog."""

    @property
    def owner(self) -> str: ...

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]: ...

    def session_info(self) -> SessionInfo: ...


@runtime_checkable
class ChildServices(Protocol):
    """Child sessions and deferred work: spawn, send, join, wait, acknowledge, cancel, lookup, and the continuation queue."""

    def enqueue_continuation(
        self,
        payload: Mapping[str, object],
        *,
        idempotency_key: str | None = None,
        role: Literal["system", "user"] = "system",
    ) -> str:
        """Enqueue a durable continuation that the session renders as a message of `role`.

        A `user`-role continuation with a string `text` field is rendered verbatim as a user
        message; any other payload is rendered as its JSON under the core's attribution line.
        """
        ...

    def spawn_child(
        self,
        prompt: str,
        *,
        label: str = "",
        tool_allowlist: tuple[str, ...] | None = None,
        max_steps: int | None = None,
        readonly: bool = False,
        notify_on_completion: bool = False,
        idempotency_key: str | None = None,
        result_schema: Mapping[str, object] | None = None,
        model: str | None = None,
        workspace_override: str | None = None,
    ) -> str:
        """Start a delegated child session under this parent session and return its id.

        A failure after the durable reservation raises ``ChildSpawnIncomplete`` carrying the
        child id: the caller must record that child and report the failure instead of treating
        the spawn as nonexistent. The reservation is recoverable by startup driver recovery.
        """
        ...

    def send_child(
        self,
        child_session_id: str,
        prompt: str,
        *,
        label: str = "",
        notify_on_completion: bool = True,
    ) -> ChildSendReceipt:
        """Send a follow-up prompt to a spawned child session."""
        ...

    def send_parent(
        self,
        prompt: str,
        *,
        progress: bool = False,
        await_reply: bool = False,
    ) -> ParentSendReceipt:
        """Send an attributed message from a delegated child session to its direct parent."""
        ...

    def publish_child_result(self, draft: ChildPublicationDraft) -> None:
        """Stage a typed child deliverable for the active delegated run."""
        ...

    def join_child(self, child_session_id: str, *, timeout_seconds: float = 300.0) -> ChildOutcome:
        """Wait for the child session's current run to reach a terminal state."""
        ...

    def wait_children(self, child_session_ids: Sequence[str]) -> tuple[ChildOutcome, ...]:
        """Wait for undelivered terminal outcomes from owned child sessions."""
        ...

    def acknowledge_child_completion(self, child_session_id: str, run_id: str) -> None:
        """Stage delivery receipt for a completed terminal child run."""
        ...

    def cancel_child(self, child_session_id: str, reason: str = "owner cancellation") -> bool:
        """Cancel a child this session spawned, whether it is running or parked for approval."""
        ...

    def list_descendants(self) -> tuple[DescendantNode, ...]:
        """Every transitive descendant of the bound session, in stable creation order."""
        ...

    def cancel_descendant_subtree(
        self,
        target_session_id: str,
        *,
        expected_run_id: str | None,
        reason: str = "owner cancellation",
    ) -> CancelSubtreeReceipt:
        """Request cancellation of a descendant and its whole subtree under a fenced run binding.

        Refused from read-only preparation leases. The target must still carry
        ``expected_run_id`` (None only when it never started); a newer run is a
        stale-target error with zero side effects. The receipt reports which
        sessions accepted the request and which were already terminal; signals
        are not proof the work stopped.
        """
        ...

    def find_child(self, *, idempotency_key: str) -> str | None:
        """The child this parent spawned under `idempotency_key`, if any; never spawns.

        Owner- and parent-bound: a key another owner used is not visible here. This is the
        read-only recovery path for a crash between spawn and the caller's own bookkeeping.
        """
        ...

    def cancel_continuations(self, *, continuation_id: str | None = None) -> None:
        """Stage cancellation of pending or claimed continuations owned by this plugin."""
        ...


@runtime_checkable
class ScheduledWorkServices(Protocol):
    """Durable future work: wakeups and owner background actions."""

    def schedule_wakeup(
        self,
        payload: Mapping[str, object],
        *,
        due_at_ms: int,
        idempotency_key: str | None = None,
        role: Literal["system", "user"] = "system",
    ) -> str:
        """Schedule a future turn of the bound session; the core claims it atomically.

        With an idempotency key the identity is deterministic, so re-scheduling the same future
        point never creates a second wakeup.
        """
        ...

    def cancel_wakeup(self, wakeup_id: str) -> bool:
        """Cancel a pending wakeup owned by this plugin (claimed wakeups are untouched)."""
        ...

    def stage_wakeup(
        self,
        payload: Mapping[str, object],
        *,
        due_at_ms: int,
        idempotency_key: str | None = None,
        role: Literal["system", "user"] = "system",
    ) -> str:
        """Schedule a future turn atomically with the caller's tool-result state and events.

        The row is inserted in the same transaction that commits the callback's
        staged work, so a rejected/aborted commit leaves no orphan wakeup. With an
        idempotency key the identity is deterministic: an already-committed pending
        or claimed row is named instead of duplicated, while a terminal
        (completed/failed/cancelled) row raises a conflict rather than being silently
        reused for a future turn.
        """
        ...

    def stage_cancel_wakeup(self, wakeup_id: str) -> None:
        """Cancel a pending wakeup in the same transaction as the caller's staged work."""
        ...

    def enqueue_background_action(
        self,
        payload: Mapping[str, object],
        *,
        idempotency_key: str | None = None,
    ) -> str:
        """Stage one owner background action, run by this plugin's driver outside any model turn.

        The row commits atomically with the caller's result. With `idempotency_key` a retry
        returns the existing action id instead of staging a second action. The driver receives
        a `BackgroundContext` (never this lease) and commits per invoke, so progress is durable
        action by action, not at the end of the run.
        """
        ...

    def cancel_background_action(self, action_id: str, reason: str = "owner cancellation") -> bool:
        """Cancel one owner background action: pending rows are marked cancelled, a live driver is signalled.

        Returns False when the id is unknown or already terminal. A claimed-but-unattended
        (stale) row is marked cancelled without touching any live driver.
        """
        ...

    def background_action_status(self, action_id: str) -> BackgroundActionStatus | None:
        """The durable status of one owner background action, or None when unknown.

        Foreign owners' actions are never visible here. `interrupted` means the claim was lost
        (shutdown or reload); resume is an explicit new action, never an automatic replay.
        """
        ...
