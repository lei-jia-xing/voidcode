"""State and child delegation service Protocols."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from .artifacts import ArtifactPageReader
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
    from ..provider import ProviderReasoningEffort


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
