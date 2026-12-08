"""Typed client ingress specs, receipts, session/health envelopes, and stream event models.

Definitions live in cohesive internal modules (:mod:`_client_common`,
:mod:`_client_run_models`, :mod:`_client_rewind_models`); this facade preserves the
historical internal import surface for :mod:`voidcode.sdk.client` and siblings.
"""

from __future__ import annotations

# ruff: noqa: F401 - facade re-exports for sibling SDK modules and public callers.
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
