"""Strict RPC parameter models and transport-owned result envelopes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from voidcode.core.artifacts import MAX_PAGE_BYTES
from voidcode.sdk._client_common import (
    SessionId,
    SessionRow,
    SessionSearchHit,
)
from voidcode.sdk._client_frames import SessionFrame
from voidcode.sdk._client_rewind_models import RewindPoint
from voidcode.sdk._client_run_models import ResumeRequest as ResumeRequest
from voidcode.sdk.services import ContinuationResult
from voidcode.sdk.services.common import SQLITE_INT_MAX
from voidcode.sdk.transcript import TranscriptEntryWire

RPC_SUBPROTOCOL = "voidcode.rpc.v1"
RPC_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
RPC_MAX_PENDING = 32
RPC_MAX_SUBSCRIPTIONS = 16
RPC_EVENT_WINDOW = 64
RPC_QUEUE_MESSAGES = 64
RPC_QUEUE_BYTES = 8 * 1024 * 1024


class RpcModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RpcRequest(RpcModel):
    jsonrpc: Literal["2.0"]
    method: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] | list[Any] = Field(default_factory=dict)
    id: str | int | None = None


class RpcError(RpcModel):
    code: int
    message: str
    data: dict[str, Any] | None = None


class RpcSuccess(RpcModel):
    jsonrpc: Literal["2.0"]
    id: str | int | None
    result: Any


class RpcFailure(RpcModel):
    jsonrpc: Literal["2.0"]
    id: str | int | None
    error: RpcError


class RpcNotification(RpcModel):
    jsonrpc: Literal["2.0"]
    method: str
    params: dict[str, Any]


class EmptyParams(RpcModel):
    pass


class StateGcParams(RpcModel):
    spool_age_days: int | None = Field(default=None, ge=0)


class AuthenticateParams(RpcModel):
    token: str | None = Field(default=None, max_length=4096)


class SessionParams(RpcModel):
    session_id: SessionId


class RunIdentityParams(SessionParams):
    run_id: str = Field(min_length=1, max_length=128)


class SessionReferenceParams(RpcModel):
    reference: SessionId
    include_archived: bool = True


class ArtifactReadParams(RpcModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=65536, ge=1, le=MAX_PAGE_BYTES)


class ListSessionsParams(RpcModel):
    limit: int = Field(default=100, ge=1, le=1000)
    include_archived: bool = False


class SearchSessionsParams(RpcModel):
    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=20, ge=1, le=200)
    include_archived: bool = False


class SessionSearchBody(RpcModel):
    hits: list[SessionSearchHit]


class SessionArchiveParams(SessionParams):
    archived: bool


class CreateSessionRequest(RpcModel):
    session_id: SessionId | None = None


class RewindPlanRequest(SessionParams):
    before_sequence: int | None = Field(default=None, ge=1)
    through_sequence: int | None = Field(default=None, ge=0)


class RewindRequest(SessionParams):
    before_sequence: int | None = Field(default=None, ge=1)
    through_sequence: int | None = Field(default=None, ge=0)
    new_session_id: SessionId | None = None
    carry_summary: bool = False
    branch_summary: str | None = Field(default=None, min_length=1, max_length=4096)


class RewindPointsBody(RpcModel):
    session_id: str
    points: list[RewindPoint]


class ShowParams(SessionParams):
    events: bool = False


class ImageAttachmentPayload(RpcModel):
    media_type: str = Field(min_length=1, max_length=128)
    data: str = Field(min_length=1)
    artifact_id: str | None = None


class RunRequest(SessionParams):
    notify_updates: bool = False
    prompt: str = Field(min_length=1, max_length=65536)
    max_steps: int | None = Field(default=None, ge=1)
    root_action_budget: int | None = Field(default=None, ge=0, le=SQLITE_INT_MAX)
    images: list[ImageAttachmentPayload] = Field(default_factory=list)
    interaction: Literal["interactive", "unattended"] | None = None
    output_schema: dict[str, object] | None = None


class AdmissionSnapshotParams(SessionParams):
    receipt: dict[str, object]
    include_result: bool = False


class ApprovalPolicyRevokeRequest(SessionParams):
    rule_id: str = Field(min_length=1, max_length=128)


class CommandInputRequest(SessionParams):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[^/\x00]+$")
    arguments: dict[str, Any] = Field(default_factory=dict)
    expected_revision: str = Field(min_length=1, max_length=128)


class InvokeRequest(SessionParams):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[^/\x00]+$")
    arguments: dict[str, Any] = Field(default_factory=dict)
    expected_revision: str = Field(min_length=1, max_length=128)


class CompletePathsParams(SessionParams):
    query: str = Field(default="", max_length=1024)
    mode: Literal["prefix", "fuzzy"] = "prefix"
    depth: int = Field(default=1, ge=1, le=16)
    limit: int = Field(default=50, ge=1, le=200)
    include_hidden: bool = False
    respect_gitignore: bool = True


class CompletePathsBody(RpcModel):
    answer: dict[str, Any] | None = None


class CompleteResourcesParams(SessionParams):
    query: str = Field(min_length=1, max_length=1024)
    limit: int = Field(default=50, ge=1, le=200)


class CompleteResourcesBody(RpcModel):
    answer: dict[str, Any]


class PreviewResourceParams(SessionParams):
    uri: str = Field(min_length=1, max_length=4096)


class PreviewResourceBody(RpcModel):
    preview: dict[str, Any] | None = None


class ConfirmRequest(SessionParams):
    request_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=128)
    decision: Literal["allow", "deny"]


class AskAnswerRequest(SessionParams):
    request_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=128)
    values: dict[str, Any]


class AskCancelRequest(SessionParams):
    request_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=128)


class FollowupWithdrawRequest(SessionParams):
    continuation_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=128)


class DrainRequest(SessionParams):
    limit: int = Field(default=10, ge=1, le=100)


class UsageParams(SessionParams):
    since_sequence: int = Field(default=0, ge=0)
    until_sequence: int | None = Field(default=None, ge=0)


class TraceParams(SessionParams):
    since_sequence: int = Field(default=0, ge=0)
    until_sequence: int | None = Field(default=None, ge=0)
    include_children: bool = True


class TranscriptParams(SessionParams):
    after_sequence: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=1000)


class ContextParams(SessionParams):
    limit: int = Field(default=100, ge=1, le=1000)


class SubscribeParams(SessionParams):
    subscription_id: str = Field(min_length=1, max_length=128)
    after_sequence: int = Field(default=0, ge=0)
    follow: bool = True
    tail_limit: int | None = Field(default=None, ge=1)


class UnsubscribeParams(RpcModel):
    subscription_id: str = Field(min_length=1, max_length=128)


class SubscriptionReceipt(RpcModel):
    subscription_id: str


class UnsubscribeReceipt(RpcModel):
    removed: bool


class AuthenticateReceipt(RpcModel):
    protocol_version: Literal[1] = 1


class SessionsBody(RpcModel):
    sessions: list[SessionRow]


class ContinuationsBody(RpcModel):
    continuations: list[ContinuationResult]


class CheckpointBody(RpcModel):
    kind: str
    payload: dict[str, Any]


class StoredEventBody(RpcModel):
    sequence: int
    type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload: dict[str, Any]
    transcript: TranscriptEntryWire | None = None


class ShowBody(RpcModel):
    session_id: str
    status: str
    run_id: str | None
    revision_id: str
    turn: int
    last_event_sequence: int
    checkpoint: CheckpointBody | None
    archived_at: int | None = None
    events: list[StoredEventBody] | None = None


class SessionFrameParams(RpcModel):
    subscription_id: str
    frame: SessionFrame


class SubscriptionClosedParams(RpcModel):
    subscription_id: str


class AckParams(RpcModel):
    subscription_id: str = Field(min_length=1, max_length=128)
    through_sequence: int = Field(ge=0)


class AckReceipt(RpcModel):
    through_sequence: int
