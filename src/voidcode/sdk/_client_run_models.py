"""Client run, resume, approval policy, cancellation, and follow-up models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PlainValidator, field_validator, model_validator

from ._client_admission import AdmissionReceipt, QueuedAdmission, RunAdmission
from ._client_common import SessionId, _decode
from ._client_gate_models import PendingApproval, PendingAsk, PendingComposition, decode_pending_approval
from .hooks import StopCause
from .json_values import json_wire_object, own_json_object
from .provider import ImageAttachment
from .result_schema import canonical_terminal_schema
from .services import BudgetExhaustion
from .services.common import SQLITE_INT_MAX
from .services.model_query import StructuredQueryParseError

# Shared client ingress bounds: exactly the HTTP transport's. The core ingress
# guard enforces the same byte bound.
CLIENT_PROMPT_MAX_BYTES: Final[int] = 64 * 1024
MAX_PROMPT_CHARS = 65536
MAX_PROMPT_BYTES = CLIENT_PROMPT_MAX_BYTES


def _validated_prompt(prompt: str) -> None:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be nonempty text")
    if len(prompt) > MAX_PROMPT_CHARS or len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError(f"prompt must be within {MAX_PROMPT_CHARS} chars and {MAX_PROMPT_BYTES // 1024} KiB")


def _validated_steps(max_steps: int | None) -> None:
    if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
        raise ValueError("max_steps must be a positive integer or null")


def _validated_root_action_budget(budget: int | None) -> None:
    if budget is not None and (type(budget) is not int or not 0 <= budget <= MAX_SQLITE_INTEGER):
        raise ValueError("root_action_budget must fit a non-negative SQLite INTEGER or be null")


MAX_SQLITE_INTEGER: Final = SQLITE_INT_MAX


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """The validated approval fields Core applies to a parked request."""

    request_id: str
    decision: Literal["allow", "deny"]
    reason: str | None = None
    grant_session_policy: bool = False
    grant_policy_pattern: str | None = None


@dataclass(frozen=True, slots=True)
class RootActionExtension:
    """The validated append-only root-budget extension."""

    actions: int
    grant_id: str


@dataclass(frozen=True, slots=True)
class RunSpec:
    """One agent-turn request."""

    prompt: str
    max_steps: int | None = None
    root_action_budget: int | None = None
    images: tuple[ImageAttachment, ...] = ()
    #: Request-scoped interaction declaration (D3): None means interactive. A run
    #: declaring "unattended" refuses ask and approval parks at the park-commit
    #: site with a typed ToolFailure (the run continues; the model sees explicit
    #: unsupported, never a hang, never a fabricated default). Enforcement is
    #: Core's; this field only declares the mode for this run.
    interaction: Literal["interactive", "unattended"] | None = None
    output_schema: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        _validated_prompt(self.prompt)
        _validated_steps(self.max_steps)
        _validated_root_action_budget(self.root_action_budget)
        if self.output_schema is not None:
            object.__setattr__(self, "output_schema", own_json_object(canonical_terminal_schema(self.output_schema)))
        if not isinstance(self.images, tuple):
            object.__setattr__(self, "images", tuple(self.images))
        for img in self.images:
            if not isinstance(img, ImageAttachment):
                raise ValueError(f"expected ImageAttachment, got {type(img).__name__}")
        if self.interaction is not None and self.interaction not in ("interactive", "unattended"):
            raise ValueError('interaction must be "interactive", "unattended", or null')


class ResumeSpec(BaseModel):
    """One immutable resume request; omitted `max_steps` retains the checkpoint cap."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    approval_request_id: str | None = Field(default=None, min_length=1, max_length=128)
    decision: Literal["allow", "deny"] | None = None
    max_steps: int | None = Field(default=None, ge=1)
    extend_root_actions: int | None = Field(default=None, le=MAX_SQLITE_INTEGER)
    root_action_grant_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[^\x00]+$")
    #: None means interactive for this resume; Core owns enforcement.
    interaction: Literal["interactive", "unattended"] | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=1000)
    grant_session_policy: bool = False
    grant_policy_pattern: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("extend_root_actions")
    @classmethod
    def positive_extension(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("extend_root_actions must be a positive integer")
        return value

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("reason must be a non-empty string or null")
        return value

    @field_validator("grant_policy_pattern")
    @classmethod
    def nonblank_policy_pattern(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("grant_policy_pattern must be a non-empty string or null")
        return value

    @model_validator(mode="after")
    def paired_fields(self) -> Self:
        if (self.approval_request_id is None) != (self.decision is None):
            raise ValueError("approval_request_id and decision travel together or not at all")
        if self.extend_root_actions is None:
            if self.root_action_grant_id is not None:
                raise ValueError("root_action_grant_id requires extend_root_actions")
        elif self.root_action_grant_id is None:
            raise ValueError("root_action_grant_id must be nonempty text")
        if self.reason is not None and self.decision != "deny":
            raise ValueError("reason can only be provided when decision is 'deny'")
        if self.grant_session_policy and self.decision != "allow":
            raise ValueError("grant_session_policy can only be provided when decision is 'allow'")
        if self.grant_policy_pattern is not None and not self.grant_session_policy:
            raise ValueError("grant_policy_pattern requires grant_session_policy=True")
        return self

    @property
    def approval_decision(self) -> ApprovalDecision | None:
        if self.approval_request_id is None or self.decision is None:
            return None
        return ApprovalDecision(
            request_id=self.approval_request_id,
            decision=self.decision,
            reason=self.reason,
            grant_session_policy=self.grant_session_policy,
            grant_policy_pattern=self.grant_policy_pattern,
        )

    @property
    def root_action_extension(self) -> RootActionExtension | None:
        if self.extend_root_actions is None or self.root_action_grant_id is None:
            return None
        return RootActionExtension(actions=self.extend_root_actions, grant_id=self.root_action_grant_id)


class ResumeRequest(ResumeSpec):
    """Flat shared resume ingress used by CLI, RPC, and clients."""

    session_id: SessionId

    @property
    def spec(self) -> ResumeSpec:
        return ResumeSpec.model_validate(self.model_dump(exclude={"session_id"}))


@dataclass(frozen=True, slots=True)
class ApprovalPolicyRule:
    """One session-scoped tool approval policy rule."""

    rule_id: str
    tool_name: str
    pattern: str | None = None
    created_at: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id:
            raise ValueError("approval policy rule requires a non-empty rule_id")
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("approval policy rule requires a non-empty tool_name")
        if self.pattern is not None and (not isinstance(self.pattern, str) or not self.pattern):
            raise ValueError("approval policy rule pattern must be a non-empty string or null")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ApprovalPolicyRule:
        return _decode(ApprovalPolicyRule, payload, "approval policy rule")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "rule_id": self.rule_id,
            "tool_name": self.tool_name,
            "created_at": self.created_at,
        }
        if self.pattern is not None:
            payload["pattern"] = self.pattern
        return payload


@dataclass(frozen=True, slots=True)
class ApprovalPolicyListReceipt:
    policies: tuple[ApprovalPolicyRule, ...] = ()
    approval_mode: Literal["ask", "write", "yolo"] | None = None
    read_only: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "policies", tuple(self.policies))

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ApprovalPolicyListReceipt:
        return _decode(ApprovalPolicyListReceipt, payload, "approval policy list receipt")

    def as_payload(self) -> dict[str, object]:
        return {"policies": [p.as_payload() for p in self.policies], "approval_mode": self.approval_mode, "read_only": self.read_only}


@dataclass(frozen=True, slots=True)
class ApprovalPolicyRevokeReceipt:
    revoked: bool

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ApprovalPolicyRevokeReceipt:
        return _decode(ApprovalPolicyRevokeReceipt, payload, "approval policy revoke receipt")

    def as_payload(self) -> dict[str, object]:
        return {"revoked": self.revoked}


@dataclass(frozen=True, slots=True)
class RunResult:
    """Outcome of one run/resume call: terminal facts, never a live handle."""

    session_id: str
    run_id: str | None
    revision_id: str
    status: Literal["completed", "waiting", "failed", "interrupted", "queued"]
    output: str | None = None
    error: str | None = None
    pending_approval: Annotated[PendingApproval, PlainValidator(decode_pending_approval, json_schema_input_type=dict[str, object])] | None = None
    pending_ask: PendingAsk | None = None
    pending_composition: PendingComposition | None = None
    stop_cause: StopCause | None = None
    budget_exhaustion: BudgetExhaustion | None = None
    admission: AdmissionReceipt | None = None
    settled_sequence: int | None = None
    output_data: Mapping[str, object] | None = None
    output_parse_error: StructuredQueryParseError | None = None

    def __post_init__(self) -> None:
        if self.output_data is not None:
            if self.status != "completed" or self.output_parse_error is not None:
                raise ValueError("structured output data requires a completed result")
            object.__setattr__(self, "output_data", own_json_object(self.output_data))
        if self.output_parse_error is not None and self.status != "failed":
            raise ValueError("structured output parse error requires a failed result")
        if self.status == "queued":
            if self.run_id is not None or not isinstance(self.admission, QueuedAdmission):
                raise ValueError("queued run result requires a queued admission and no run ID")
        elif self.run_id is None or isinstance(self.admission, QueuedAdmission):
            raise ValueError("nonqueued run result requires a run ID and no queued admission")
        if self.admission is not None and self.admission.session_id != self.session_id:
            raise ValueError("run result admission belongs to another session")
        if isinstance(self.admission, RunAdmission) and self.admission.run_id != self.run_id:
            raise ValueError("run result does not match its admission")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RunResult:
        return _decode(RunResult, payload, "run result")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "revision_id": self.revision_id,
            "status": self.status,
            "output": self.output,
            "error": self.error,
            "pending_approval": None if self.pending_approval is None else self.pending_approval.as_payload(),
        }
        if self.pending_ask is not None:
            payload["pending_ask"] = self.pending_ask.as_payload()
        if self.pending_composition is not None:
            payload["pending_composition"] = self.pending_composition.as_payload()
        if self.stop_cause is not None:
            payload["stop_cause"] = self.stop_cause
        if self.budget_exhaustion is not None:
            payload["budget_exhaustion"] = {
                "dimension": self.budget_exhaustion.dimension,
                "source": self.budget_exhaustion.source,
                "limit": self.budget_exhaustion.limit,
                "consumed": self.budget_exhaustion.consumed,
                "remaining": self.budget_exhaustion.remaining,
                "continue_with": self.budget_exhaustion.continue_with,
            }
        if self.admission is not None:
            payload["admission"] = self.admission.as_payload()
        if self.settled_sequence is not None:
            payload["settled_sequence"] = self.settled_sequence
        if self.output_data is not None:
            payload["output_data"] = json_wire_object(self.output_data)
        if self.output_parse_error is not None:
            payload["output_parse_error"] = self.output_parse_error.as_payload()
        return payload


@dataclass(frozen=True, slots=True)
class AdmissionSnapshot:
    """Internal read-only verification of a durable receipt and optional terminal result."""

    matched: bool
    result: RunResult | None = None

    def __post_init__(self) -> None:
        if not self.matched and self.result is not None:
            raise ValueError("an unmatched admission cannot have a result")

    def as_payload(self) -> dict[str, object]:
        return {"matched": self.matched, "result": None if self.result is None else self.result.as_payload()}

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> AdmissionSnapshot:
        return _decode(AdmissionSnapshot, payload, "admission snapshot")


@dataclass(frozen=True, slots=True)
class CancelReceipt:
    """One cancellation request outcome."""

    session_id: str
    cancellation_requested: bool

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CancelReceipt:
        return _decode(CancelReceipt, payload, "cancel receipt")


@dataclass(frozen=True, slots=True)
class RunCancelReceipt:
    session_id: str
    run_id: str
    cancellation_requested: bool

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RunCancelReceipt:
        return _decode(RunCancelReceipt, payload, "run cancellation")


@dataclass(frozen=True, slots=True)
class QueuedFollowup:
    """One queued user follow-up continuation awaiting a turn boundary."""

    continuation_id: str
    prompt: str
    revision_id: str
    created_at: int
    max_steps: int | None = None
    image_count: int = 0
    has_output_schema: bool = False

    def as_payload(self) -> dict[str, object]:
        return {
            "continuation_id": self.continuation_id,
            "prompt": self.prompt,
            "revision_id": self.revision_id,
            "created_at": self.created_at,
            "max_steps": self.max_steps,
            "image_count": self.image_count,
            **({"has_output_schema": True} if self.has_output_schema else {}),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> QueuedFollowup:
        return _decode(QueuedFollowup, payload, "queued follow-up")


@dataclass(frozen=True, slots=True)
class FollowupListReceipt:
    """Server snapshot of pending user follow-ups for one session."""

    session_id: str
    revision_id: str
    followups: tuple[QueuedFollowup, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "followups", tuple(self.followups))

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "revision_id": self.revision_id,
            "followups": [item.as_payload() for item in self.followups],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> FollowupListReceipt:
        return _decode(FollowupListReceipt, payload, "follow-up list")


@dataclass(frozen=True, slots=True)
class FollowupWithdrawReceipt:
    """Durable withdrawal confirmation returning the recalled prompt."""

    session_id: str
    continuation_id: str
    revision_id: str
    prompt: str
    max_steps: int | None = None
    image_count: int = 0
    withdrawn: bool = True
    has_output_schema: bool = False

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "continuation_id": self.continuation_id,
            "revision_id": self.revision_id,
            "prompt": self.prompt,
            "max_steps": self.max_steps,
            "image_count": self.image_count,
            "withdrawn": self.withdrawn,
            **({"has_output_schema": True} if self.has_output_schema else {}),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> FollowupWithdrawReceipt:
        return _decode(FollowupWithdrawReceipt, payload, "follow-up withdrawal")
