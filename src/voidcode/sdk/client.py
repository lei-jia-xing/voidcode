"""One typed client surface over a core, local or remote.

Definitions live in cohesive internal modules (``_client_common``,
``_client_run_models``, ``_client_rewind_models``, ``_client_frames``,
``_client_stream``, ``_client_protocol``); this facade preserves the
historical ``voidcode.sdk.client`` import surface.
"""

from __future__ import annotations

# ruff: noqa: F401 - compatibility re-exports are the point of this facade.
from ._client_common import (
    ArtifactPageWire,
    CoreClientError,
    ErrorEnvelope,
    HealthModel,
    HealthStatus,
    SessionId,
    SessionRow,
    StreamEvent,
    validated_session_id,
)
from ._client_frames import (
    DEFAULT_HEAD_TAIL_LIMIT,
    ErrorFrame,
    EventFrame,
    HeadFrame,
    HeadHydration,
    RestartFrame,
    SessionFrame,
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
)
from ._client_stream import StreamCancellation
from .commands import CommandCatalog, CommandInputSnapshot, CommandResult
from .json_values import own_json_object
from .provider import ImageAttachment
from .services import ArtifactPage, BudgetExhaustion, ContinuationResult, SessionUsageReport
from .trace import SessionTraceReport, TraceSpan, TraceSpanKind, TraceSpanStatus, TruncationMetrics
from .transcript import ContextHistory, TranscriptPage
from .views import ViewsSnapshot

__all__ = [
    "ApprovalPolicyListReceipt",
    "ApprovalPolicyRevokeReceipt",
    "ApprovalPolicyRule",
    "ArtifactPageWire",
    "BudgetExhaustion",
    "CLIENT_PROMPT_MAX_BYTES",
    "CancelReceipt",
    "ClientCapabilities",
    "ClientCapability",
    "CoreClientError",
    "DEFAULT_HEAD_TAIL_LIMIT",
    "ErrorEnvelope",
    "ErrorFrame",
    "EventFrame",
    "FollowupListReceipt",
    "FollowupWithdrawReceipt",
    "ForkedChildReceipt",
    "HeadFrame",
    "HeadHydration",
    "HealthModel",
    "HealthStatus",
    "ImageAttachment",
    "IrreversibleEffectSummary",
    "MAX_PROMPT_BYTES",
    "MAX_PROMPT_CHARS",
    "QueuedFollowup",
    "RestartFrame",
    "ResumeSpec",
    "RewindEffectSummary",
    "RewindPlanReceipt",
    "RewindPoint",
    "RewindReceipt",
    "RewindStateAction",
    "RunResult",
    "RunSpec",
    "SessionClient",
    "SessionId",
    "SessionRow",
    "SessionTraceReport",
    "SessionFrame",
    "StreamCancellation",
    "StreamEvent",
    "TraceSpan",
    "TraceSpanKind",
    "TraceSpanStatus",
    "TruncationMetrics",
    "parse_session_frame",
    "validated_session_id",
]
