"""One typed client surface over a core, local or remote.

Definitions live in cohesive internal modules (``_client_common``,
``_client_run_models``, ``_client_rewind_models``, ``_client_frames``,
``_client_stream``, ``_client_protocol``); this facade preserves the
historical ``voidcode.sdk.client`` import surface.
"""

from __future__ import annotations

# ruff: noqa: F401 - compatibility re-exports are the point of this facade.
from ._client_common import (
    SESSION_ID_MAX_LENGTH,
    SESSION_ID_PATTERN,
    ArtifactPageWire,
    CoreClientError,
    ErrorEnvelope,
    HealthModel,
    HealthStatus,
    SessionId,
    SessionRow,
    StreamEvent,
    _decode,
    validated_session_id,
)
from ._client_frames import (
    DEFAULT_HEAD_TAIL_LIMIT,
    ClientWireModel,
    ErrorFrame,
    ErrorFrameWire,
    EventFrame,
    EventFrameWire,
    HeadFrame,
    HeadFrameWire,
    HeadHydration,
    HeadHydrationWire,
    RestartFrame,
    RestartFrameWire,
    SessionFrame,
    SessionFrameWire,
    StreamEventWire,
    parse_session_frame,
)
from ._client_protocol import ClientCapabilities, ClientCapability, SessionClient
from ._client_rewind_models import (
    ForkedChildReceipt,
    IrreversibleEffectSummary,
    RewindEffectSummary,
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
    RewindStateAction,
)
from ._client_run_models import (
    CLIENT_PROMPT_MAX_BYTES,
    MAX_PROMPT_BYTES,
    MAX_PROMPT_CHARS,
    MAX_SQLITE_INTEGER,
    ApprovalDecision,
    ApprovalPolicyListReceipt,
    ApprovalPolicyRevokeReceipt,
    ApprovalPolicyRule,
    CancelReceipt,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    QueuedFollowup,
    ResumeRequest,
    ResumeSpec,
    RootActionExtension,
    RunResult,
    RunSpec,
    _validated_prompt,
    _validated_root_action_budget,
    _validated_steps,
)
from ._client_stream import StreamCancellation
from .commands import CommandCatalog, CommandInputSnapshot, CommandResult
from .json_values import own_json_object
from .maintenance import PrunePlan, StateGcPlan
from .provider import ImageAttachment
from .services import ArtifactPage, BudgetExhaustion, ContinuationResult, SessionUsageReport
from .trace import SessionTraceReport, TraceSpan, TraceSpanKind, TraceSpanStatus, TruncationMetrics
from .transcript import ContextHistory, TranscriptEntryWire, TranscriptPage
from .views import ViewsSnapshot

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
