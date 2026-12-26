"""The typed ``SessionTransport`` protocol and client capability declarations."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from ._client_admission import AdmissionReceipt
from ._client_common import HealthStatus, SessionRow, SessionSearchHit
from ._client_frames import SessionFrame
from ._client_rewind_models import RewindPlanReceipt, RewindPoint, RewindReceipt
from ._client_run_models import (
    AdmissionSnapshot,
    ApprovalPolicyListReceipt,
    CancelReceipt,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    ResumeSpec,
    RunCancelReceipt,
    RunResult,
    RunSpec,
)
from ._client_stream import StreamCancellation
from .commands import CommandCatalog, CommandInputSnapshot, CommandResult
from .maintenance import PrunePlan, StateGcPlan
from .services import ArtifactPage, ContinuationResult, SessionUsageReport
from .trace import SessionTraceReport
from .transcript import ContextHistory, TranscriptPage
from .views import ViewsSnapshot


class ClientCapability(StrEnum):
    """Optional client-arm abilities outside the shared ``SessionTransport`` surface."""

    #: The core runs in this process, so the workspace is the client's own filesystem.
    EMBEDDED = "embedded"
    #: The arm may rewrite the workspace model section and reload the core.
    MODEL_SWITCH = "model_switch"
    #: The arm may rewrite the workspace thinking level and reload the core.
    THINKING_SWITCH = "thinking_switch"


@dataclass(frozen=True, slots=True)
class ClientCapabilities:
    """Immutable declaration of the optional abilities one client arm supports.

    Both arms implement the same base contract; callers dispatch on this
    declaration instead of inferring anything from the transport or class.
    """

    supported: frozenset[ClientCapability] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "supported", frozenset(self.supported))

    def supports(self, capability: ClientCapability) -> bool:
        """Whether this arm declared the capability; absence means a visible refusal."""
        return capability in self.supported


@runtime_checkable
class SessionTransport(Protocol):
    """One typed client surface over a core, local or remote."""

    #: Optional abilities declared by this arm; never inferred from transport identity.
    capabilities: ClientCapabilities

    def close(self) -> None: ...

    def health(self) -> HealthStatus: ...

    def model_missing_for(self, _session_id: str, /) -> bool | None:
        """Local session model availability, or unknown when no preflight is available."""
        return None

    def command_catalog(self) -> CommandCatalog: ...

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]: ...

    def search_sessions(self, query: str, *, limit: int = 20, include_archived: bool = False) -> list[SessionSearchHit]: ...

    def create_session(self, session_id: str | None = None) -> SessionRow: ...

    def get_session(self, session_id: str) -> SessionRow: ...

    def resolve_session(self, reference: str, *, include_archived: bool = True) -> SessionRow: ...

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRow: ...

    def session_prune_plan(self, session_id: str) -> PrunePlan: ...

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan: ...

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]: ...

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt: ...

    def rewind(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt: ...

    def show(self, session_id: str, events: bool = False) -> Mapping[str, object]: ...

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage: ...

    def run(self, session_id: str, spec: RunSpec, *, on_update: Callable[[AdmissionReceipt | RunResult], None] | None = None) -> RunResult: ...

    def resume(self, session_id: str, spec: ResumeSpec | None = None) -> RunResult: ...

    def answer_ask(
        self,
        session_id: str,
        request_id: str,
        values: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> RunResult: ...

    def cancel_ask(
        self,
        session_id: str,
        request_id: str,
        *,
        expected_revision: str,
    ) -> RunResult: ...

    def approval_policy_status(self, session_id: str) -> ApprovalPolicyListReceipt: ...

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool: ...

    def command_input(
        self, session_id: str, name: str, expected_revision: str, *, arguments: Mapping[str, object] | None = None
    ) -> CommandInputSnapshot: ...

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult: ...

    def confirm(
        self,
        session_id: str,
        request_id: str,
        decision: Literal["allow", "deny"],
        expected_revision: str = "",
    ) -> CommandResult: ...

    def views(self, session_id: str) -> ViewsSnapshot: ...

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, object] | None: ...

    def complete_resources(self, session_id: str, query: str, *, limit: int = 50) -> Mapping[str, object]: ...

    def preview_resource(self, session_id: str, uri: str) -> Mapping[str, object] | None: ...

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage: ...

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory: ...

    def drain(self, session_id: str, *, limit: int = 10) -> list[ContinuationResult]: ...

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport: ...

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport: ...

    def cancel(self, session_id: str) -> CancelReceipt: ...

    def admission_snapshot(self, session_id: str, receipt: AdmissionReceipt, *, include_result: bool = False) -> AdmissionSnapshot: ...

    def cancel_run(self, session_id: str, run_id: str) -> RunCancelReceipt: ...

    def list_followups(self, session_id: str) -> FollowupListReceipt: ...

    def withdraw_followup(self, session_id: str, continuation_id: str, expected_revision: str = "") -> FollowupWithdrawReceipt: ...

    def events_stream(
        self,
        session_id: str,
        after_sequence: int = 0,
        *,
        follow: bool = True,
        cancel: StreamCancellation | None = None,
        tail_limit: int | None = None,
    ) -> AsyncGenerator[SessionFrame]: ...
