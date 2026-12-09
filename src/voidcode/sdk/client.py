"""Typed client contracts: stream frames, capabilities, and the ``SessionClient`` Protocol.

Data and ingress DTOs live in :mod:`voidcode.sdk._client_models` and are re-exported
here so all client callers continue importing from ``voidcode.sdk.client``.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ._client_models import (
    CLIENT_PROMPT_MAX_BYTES as CLIENT_PROMPT_MAX_BYTES,
)
from ._client_models import (
    MAX_PROMPT_BYTES as MAX_PROMPT_BYTES,
)
from ._client_models import (
    MAX_PROMPT_CHARS as MAX_PROMPT_CHARS,
)
from ._client_models import (
    MAX_SQLITE_INTEGER as MAX_SQLITE_INTEGER,
)
from ._client_models import (
    SESSION_ID_MAX_LENGTH as SESSION_ID_MAX_LENGTH,
)
from ._client_models import (
    SESSION_ID_PATTERN as SESSION_ID_PATTERN,
)
from ._client_models import (
    ApprovalDecision as ApprovalDecision,
)
from ._client_models import (
    ApprovalPolicyListReceipt as ApprovalPolicyListReceipt,
)
from ._client_models import (
    ApprovalPolicyRevokeReceipt as ApprovalPolicyRevokeReceipt,
)
from ._client_models import (
    ApprovalPolicyRule as ApprovalPolicyRule,
)
from ._client_models import (
    ArtifactPageWire as ArtifactPageWire,
)
from ._client_models import (
    CancelReceipt as CancelReceipt,
)
from ._client_models import (
    CoreClientError as CoreClientError,
)
from ._client_models import (
    ErrorEnvelope as ErrorEnvelope,
)
from ._client_models import (
    FollowupListReceipt as FollowupListReceipt,
)
from ._client_models import (
    FollowupWithdrawReceipt as FollowupWithdrawReceipt,
)
from ._client_models import (
    ForkedChildReceipt as ForkedChildReceipt,
)
from ._client_models import (
    HealthModel as HealthModel,
)
from ._client_models import (
    HealthStatus as HealthStatus,
)
from ._client_models import (
    IrreversibleEffectSummary as IrreversibleEffectSummary,
)
from ._client_models import (
    QueuedFollowup as QueuedFollowup,
)
from ._client_models import (
    ResumeRequest as ResumeRequest,
)
from ._client_models import (
    ResumeSpec as ResumeSpec,
)
from ._client_models import (
    RewindEffectSummary as RewindEffectSummary,
)
from ._client_models import (
    RewindPlanReceipt as RewindPlanReceipt,
)
from ._client_models import (
    RewindPoint as RewindPoint,
)
from ._client_models import (
    RewindReceipt as RewindReceipt,
)
from ._client_models import (
    RewindStateAction as RewindStateAction,
)
from ._client_models import (
    RootActionExtension as RootActionExtension,
)
from ._client_models import (
    RunResult as RunResult,
)
from ._client_models import (
    RunSpec as RunSpec,
)
from ._client_models import (
    SessionId as SessionId,
)
from ._client_models import (
    SessionRow as SessionRow,
)
from ._client_models import (
    StreamEvent as StreamEvent,
)
from ._client_models import (
    _decode,
)
from ._client_models import (
    validated_session_id as validated_session_id,
)
from .commands import CommandCatalog, CommandInputSnapshot, CommandResult
from .json_values import own_json_object
from .maintenance import PrunePlan, StateGcPlan
from .provider import ImageAttachment as ImageAttachment
from .services import ArtifactPage, BudgetExhaustion, ContinuationResult, SessionUsageReport
from .trace import SessionTraceReport, TraceSpan, TraceSpanKind, TraceSpanStatus, TruncationMetrics
from .transcript import ContextHistory, TranscriptEntryWire, TranscriptPage
from .views import ViewsSnapshot

DEFAULT_HEAD_TAIL_LIMIT: Final[int] = 200


@dataclass(frozen=True, slots=True)
class HeadHydration:
    """Summary metadata when a stream ``HeadFrame`` begins past sequence 0 via ``tail_limit``."""

    through_sequence: int
    skipped_events: int = 0
    prefix_usage: SessionUsageReport | None = None
    latest_input_tokens: int | None = None
    latest_output_tps: float | None = None
    recent_prompts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("head hydration through_sequence must be a non-negative integer")
        if type(self.skipped_events) is not int or self.skipped_events < 0:
            raise ValueError("head hydration skipped_events must be a non-negative integer")
        if self.latest_input_tokens is not None and (type(self.latest_input_tokens) is not int or self.latest_input_tokens < 0):
            raise ValueError("head hydration latest_input_tokens must be a non-negative integer or null")
        if self.latest_output_tps is not None:
            if (
                isinstance(self.latest_output_tps, bool)
                or not isinstance(self.latest_output_tps, (int, float))
                or not math.isfinite(self.latest_output_tps)
                or self.latest_output_tps < 0.0
            ):
                raise ValueError("head hydration latest_output_tps must be a finite non-negative number or null")
            object.__setattr__(self, "latest_output_tps", float(self.latest_output_tps))
        prompts = tuple(self.recent_prompts)
        if any(not isinstance(item, str) or not item.strip() for item in prompts):
            raise ValueError("head hydration recent_prompts must hold non-empty text strings")
        object.__setattr__(self, "recent_prompts", prompts)

    def as_payload(self) -> dict[str, object]:
        return {
            "through_sequence": self.through_sequence,
            "skipped_events": self.skipped_events,
            "prefix_usage": None if self.prefix_usage is None else self.prefix_usage.as_payload(),
            "latest_input_tokens": self.latest_input_tokens,
            "latest_output_tps": self.latest_output_tps,
            "recent_prompts": list(self.recent_prompts),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HeadHydration:
        if not isinstance(payload, Mapping):
            raise ValueError("head hydration payload must be an object")
        raw_obj = own_json_object(payload)
        allowed = {"through_sequence", "skipped_events", "prefix_usage", "latest_input_tokens", "latest_output_tps", "recent_prompts"}
        unknown = sorted(set(raw_obj) - allowed)
        if unknown:
            raise ValueError(f"head hydration contains unknown field(s): {', '.join(unknown)}")
        if "through_sequence" not in raw_obj:
            raise ValueError("head hydration is missing required field 'through_sequence'")
        raw_usage = raw_obj.get("prefix_usage")
        usage: SessionUsageReport | None = None
        if raw_usage is not None:
            if not isinstance(raw_usage, Mapping):
                raise ValueError("head hydration prefix_usage must be an object or null")
            usage = SessionUsageReport.from_payload(raw_usage)
        raw_prompts = raw_obj.get("recent_prompts", ())
        if not isinstance(raw_prompts, (list, tuple)) or not all(isinstance(p, str) for p in raw_prompts):
            raise ValueError("head hydration recent_prompts must be a list of strings")
        raw_through = raw_obj["through_sequence"]
        raw_skipped = raw_obj.get("skipped_events", 0)
        raw_in = raw_obj.get("latest_input_tokens")
        raw_tps = raw_obj.get("latest_output_tps")
        if type(raw_through) is not int or type(raw_skipped) is not int:
            raise ValueError("head hydration through_sequence and skipped_events must be integers")
        if raw_in is not None and type(raw_in) is not int:
            raise ValueError("head hydration latest_input_tokens must be an integer or null")
        if raw_tps is not None and (isinstance(raw_tps, bool) or not isinstance(raw_tps, (int, float))):
            raise ValueError("head hydration latest_output_tps must be a number or null")
        return HeadHydration(
            through_sequence=raw_through,
            skipped_events=raw_skipped,
            prefix_usage=usage,
            latest_input_tokens=raw_in,
            latest_output_tps=None if raw_tps is None else float(raw_tps),
            recent_prompts=tuple(raw_prompts),
        )


@dataclass(frozen=True, slots=True)
class HeadFrame:
    """First frame of every stream: the session record plus replayed backlog."""

    session: SessionRow
    events: tuple[StreamEvent, ...]
    hydration: HeadHydration | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HeadFrame:
        if not isinstance(payload, Mapping):
            raise ValueError("head frame payload must be an object")
        raw_events = payload.get("events")
        if not isinstance(raw_events, (list, tuple)):
            raise ValueError("head frame must carry an events array")
        raw_session = payload.get("session")
        if not isinstance(raw_session, Mapping):
            raise ValueError("head frame must carry a session object")
        raw_hydration = payload.get("hydration")
        if raw_hydration is not None and not isinstance(raw_hydration, Mapping):
            raise ValueError("head frame hydration must be an object or null")
        hydration = None if raw_hydration is None else HeadHydration.from_payload(raw_hydration)
        return HeadFrame(
            session=SessionRow.from_payload(raw_session),
            events=tuple(StreamEvent.from_payload(item) for item in raw_events),
            hydration=hydration,
        )


@dataclass(frozen=True, slots=True)
class EventFrame:
    """One live event on a follow stream."""

    session_id: str
    event: StreamEvent

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> EventFrame:
        if not isinstance(payload, Mapping):
            raise ValueError("event frame payload must be an object")
        raw_event = payload.get("event")
        if not isinstance(raw_event, Mapping):
            raise ValueError("event frame must carry an event object")
        raw_session = payload.get("session_id")
        if not isinstance(raw_session, str):
            raise ValueError("event frame must carry a session_id")
        return EventFrame(session_id=raw_session, event=StreamEvent.from_payload(raw_event))


@dataclass(frozen=True, slots=True)
class ErrorFrame:
    """One terminal stream failure; the stream ends after it."""

    session_id: str
    error: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ErrorFrame:
        return _decode(_ERROR_FRAME_ADAPTER, payload, "error frame")


_ERROR_FRAME_ADAPTER: TypeAdapter[ErrorFrame] = TypeAdapter(ErrorFrame)


@dataclass(frozen=True, slots=True)
class RestartFrame:
    """Upgrade-drain watermark; the client reconnects from its own applied cursor."""

    session_id: str
    cursor: int

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RestartFrame:
        return _decode(_RESTART_ADAPTER, payload, "restart frame")


_RESTART_ADAPTER: TypeAdapter[RestartFrame] = TypeAdapter(RestartFrame)


type SessionFrame = HeadFrame | EventFrame | ErrorFrame | RestartFrame


def parse_session_frame(payload: Mapping[str, object]) -> SessionFrame:
    """Decode one raw session event frame into its typed variant, failing visibly."""
    if not isinstance(payload, Mapping):
        raise ValueError("session event frame must be an object")
    if "events" in payload or "session" in payload:
        return HeadFrame.from_payload(payload)
    kind = payload.get("kind")
    body = {key: value for key, value in payload.items() if key != "kind"}
    if kind == "event":
        return EventFrame.from_payload(body)
    if kind == "error":
        return ErrorFrame.from_payload(body)
    if kind == "server_restart":
        return RestartFrame.from_payload(body)
    raise ValueError(f"unknown session event frame kind: {kind!r}")


class ClientWireModel(BaseModel):
    """Strict wire-model base for the client-visible session event/OpenAPI schemas."""

    model_config = ConfigDict(extra="forbid", strict=True)


class StreamEventWire(ClientWireModel):
    """One stored session event as session event frames carry it; payload stays dynamic."""

    session_id: str
    sequence: int
    type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload: dict[str, Any]
    transcript: TranscriptEntryWire | None = None


class HeadHydrationWire(ClientWireModel):
    through_sequence: int
    skipped_events: int = 0
    prefix_usage: SessionUsageReport | None = None
    latest_input_tokens: int | None = None
    latest_output_tps: float | None = None
    recent_prompts: list[str] = Field(default_factory=list)


class HeadFrameWire(ClientWireModel):
    """First frame of every stream; head iff the frame carries events."""

    session: SessionRow
    events: list[StreamEventWire]
    hydration: HeadHydrationWire | None = None


class EventFrameWire(ClientWireModel):
    kind: Literal["event"]
    session_id: str
    event: StreamEventWire


class ErrorFrameWire(ClientWireModel):
    kind: Literal["error"]
    session_id: str
    error: str


class RestartFrameWire(ClientWireModel):
    kind: Literal["server_restart"]
    session_id: str
    cursor: int


SessionFrameWire = Annotated[HeadFrameWire | EventFrameWire | ErrorFrameWire | RestartFrameWire, Field(union_mode="left_to_right")]


class StreamCancellation:
    """Cancels one owned event-stream connection from another thread.

    Neutral stdlib-only handle: the owning stream attaches its running loop +
    task structurally, and any thread (or a newer generation replacing it) may
    close it. No transport or client dependency.
    """

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._loop is not None and self._task is not None and not self._task.done():
                if not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(self._task.cancel)
            self._loop = None
            self._task = None

    def attach(self, loop: asyncio.AbstractEventLoop, task: asyncio.Task[Any]) -> None:
        """Bind the running stream; a pre-closed handle cancels it at once."""
        with self._lock:
            if self._closed:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(task.cancel)
            else:
                self._loop = loop
                self._task = task

    def detach(self) -> None:
        with self._lock:
            self._loop = None
            self._task = None


class ClientCapability(StrEnum):
    """Optional client-arm abilities outside the shared ``SessionClient`` surface."""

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
class SessionClient(Protocol):
    """One typed client surface over a core, local or remote."""

    #: Optional abilities declared by this arm; never inferred from transport identity.
    capabilities: ClientCapabilities

    def close(self) -> None: ...

    def health(self) -> HealthStatus: ...

    def command_catalog(self) -> CommandCatalog: ...

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]: ...

    def create_session(self, session_id: str | None = None) -> SessionRow: ...

    def get_session(self, session_id: str) -> SessionRow: ...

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
        cancel_active: bool = True,
    ) -> RewindReceipt: ...

    def show(self, session_id: str, events: bool = False) -> Mapping[str, Any]: ...

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage: ...

    def run(self, session_id: str, spec: RunSpec) -> RunResult: ...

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

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]: ...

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

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, Any] | None: ...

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


__all__ = [
    "ApprovalPolicyListReceipt",
    "ApprovalPolicyRevokeReceipt",
    "ApprovalPolicyRule",
    "BudgetExhaustion",
    "CancelReceipt",
    "ClientCapabilities",
    "ClientCapability",
    "ClientWireModel",
    "CoreClientError",
    "DEFAULT_HEAD_TAIL_LIMIT",
    "ErrorEnvelope",
    "ErrorFrame",
    "ErrorFrameWire",
    "EventFrame",
    "EventFrameWire",
    "FollowupListReceipt",
    "FollowupWithdrawReceipt",
    "ForkedChildReceipt",
    "HeadFrame",
    "HeadFrameWire",
    "HeadHydration",
    "HeadHydrationWire",
    "HealthModel",
    "HealthStatus",
    "ImageAttachment",
    "IrreversibleEffectSummary",
    "MAX_PROMPT_BYTES",
    "MAX_PROMPT_CHARS",
    "QueuedFollowup",
    "RestartFrame",
    "RestartFrameWire",
    "ResumeSpec",
    "RewindEffectSummary",
    "RewindPlanReceipt",
    "RewindPoint",
    "RewindReceipt",
    "RewindStateAction",
    "RunResult",
    "RunSpec",
    "SessionClient",
    "SessionRow",
    "SessionTraceReport",
    "SessionFrame",
    "SessionFrameWire",
    "StreamCancellation",
    "StreamEvent",
    "StreamEventWire",
    "TraceSpan",
    "TraceSpanKind",
    "TraceSpanStatus",
    "TruncationMetrics",
    "parse_session_frame",
]
