"""Typed client ingress specs, receipts, session/health envelopes, and stream event models.

Extracted from :mod:`voidcode.sdk.client` to keep wire DTOs and the ``SessionClient``
Protocol cleanly separated; public callers continue importing from ``voidcode.sdk.client``.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Final, Literal, Self

from pydantic import Base64Bytes, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from .hooks import StopCause
from .json_values import json_wire_object, own_json_object
from .provider import ImageAttachment
from .services import ArtifactPage, ArtifactReference, BudgetExhaustion
from .transcript import TranscriptEntry


def _decode[T](adapter: TypeAdapter[T], payload: Mapping[str, object], label: str) -> T:
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} payload must be an object")
    return adapter.validate_json(json.dumps(json_wire_object(payload), allow_nan=False), strict=True, extra="forbid")


SESSION_ID_PATTERN: Final = r"^[^/\x00]+$"
SESSION_ID_MAX_LENGTH: Final = 128
type SessionId = Annotated[str, Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH, pattern=SESSION_ID_PATTERN)]
_SESSION_ID_ADAPTER: TypeAdapter[SessionId] = TypeAdapter(SessionId)


def validated_session_id(value: str) -> str:
    """Validate the session token shared by CLI, RPC, local, and Core ingresses."""
    return _SESSION_ID_ADAPTER.validate_python(value)


class ArtifactPageWire(BaseModel):
    """JSON-RPC artifact page; ``data`` is base64 on the wire and bytes in Python."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    artifact: ArtifactReference
    offset: int = Field(ge=0)
    data: Base64Bytes
    eof: bool

    @field_validator("data", mode="before")
    @classmethod
    def validate_base64(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("artifact page data must be a base64 string")
        try:
            base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("artifact page data is not valid base64") from exc
        return value.encode("ascii")

    @model_validator(mode="after")
    def validate_page(self) -> ArtifactPageWire:
        reference = self.artifact
        if len(reference.sha256) != 64 or any(char not in "0123456789abcdef" for char in reference.sha256):
            raise ValueError("artifact page has an invalid sha256 digest")
        if type(reference.bytes) is not int or reference.bytes < 0:
            raise ValueError("artifact page has an invalid total byte count")
        end = self.offset + len(self.data)
        if self.data and end > reference.bytes:
            raise ValueError("artifact page exceeds the source byte range")
        if self.offset < reference.bytes and not self.data:
            raise ValueError("non-final artifact page must make positive progress")
        if self.eof is not (end >= reference.bytes):
            raise ValueError("artifact page eof does not match the source byte range")
        return self

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ArtifactPageWire:
        return _decode(_ARTIFACT_PAGE_WIRE_ADAPTER, payload, "artifact page")

    @classmethod
    def from_page(cls, page: ArtifactPage) -> ArtifactPageWire:
        return cls(
            artifact=page.artifact,
            offset=page.offset,
            data=base64.b64encode(page.data).decode("ascii"),
            eof=page.eof,
        )

    def as_page(self) -> ArtifactPage:
        return ArtifactPage(artifact=self.artifact, offset=self.offset, data=bytes(self.data), eof=self.eof)


_ARTIFACT_PAGE_WIRE_ADAPTER: TypeAdapter[ArtifactPageWire] = TypeAdapter(ArtifactPageWire)


@dataclass(frozen=True, slots=True)
class SessionRow:
    """One workspace session as clients list it."""

    session_id: str
    workspace: str
    status: str
    active_revision_id: str
    run_id: str | None
    turn: int
    last_event_sequence: int
    summary: str | None = None
    created_at: int | None = None
    updated_at: int | None = None
    forked_from_session_id: str | None = None
    forked_through_sequence: int | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> SessionRow:
        return _decode(_SESSION_ROW_ADAPTER, payload, "session")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "status": self.status,
            "active_revision_id": self.active_revision_id,
            "run_id": self.run_id,
            "turn": self.turn,
            "last_event_sequence": self.last_event_sequence,
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.created_at is not None:
            payload["created_at"] = self.created_at
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at
        if self.forked_from_session_id is not None:
            payload["forked_from_session_id"] = self.forked_from_session_id
        if self.forked_through_sequence is not None:
            payload["forked_through_sequence"] = self.forked_through_sequence
        return payload


_SESSION_ROW_ADAPTER: TypeAdapter[SessionRow] = TypeAdapter(SessionRow)


@dataclass(frozen=True, slots=True)
class HealthModel:
    """Admitted model identity plus supported thinking levels for the footer."""

    raw: str | None
    provider: str | None
    model: str | None
    reasoning_effort: str | None
    reasoning_levels: tuple[str, ...]
    context_window: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasoning_levels", tuple(self.reasoning_levels))
        if self.context_window is not None and (type(self.context_window) is not int or self.context_window <= 0):
            raise ValueError("health model context_window must be a positive integer or null")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HealthModel:
        return _decode(_HEALTH_MODEL_ADAPTER, payload, "health model")


_HEALTH_MODEL_ADAPTER: TypeAdapter[HealthModel] = TypeAdapter(HealthModel)


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Core health and identity: the stable surface clients poll."""

    status: str
    stage: str
    pid: int
    workspace: str
    revision_id: str
    launch_protocol: int
    core_version: str
    generation: int
    active_upgrade: Mapping[str, object] | None
    model: HealthModel | None = None

    def __post_init__(self) -> None:
        if self.active_upgrade is not None:
            object.__setattr__(self, "active_upgrade", own_json_object(self.active_upgrade))

    @property
    def fenced(self) -> bool:
        """Whether business writes are refused while an upgrade drains."""
        return self.stage != "serving"

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HealthStatus:
        return _decode(_HEALTH_ADAPTER, payload, "health")


_HEALTH_ADAPTER: TypeAdapter[HealthStatus] = TypeAdapter(HealthStatus)


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """One transport refusal: message plus optional machine code."""

    error: str
    code: str | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ErrorEnvelope:
        return _decode(_ERROR_ADAPTER, payload, "error")


_ERROR_ADAPTER: TypeAdapter[ErrorEnvelope] = TypeAdapter(ErrorEnvelope)


class CoreClientError(ValueError):
    """One failed client call: the decoded official refusal plus its HTTP status.

    ``str(exc)`` is the server's message verbatim; ``code`` is its machine
    code (``stale_revision``, ``invalid_params``, ``upgrade_pending``, ...),
    ``status_code`` the HTTP status. A refusal body that is not the official
    ``{"error", "code?"}`` shape raises ``ValueError`` naming the malformation
    instead of hiding it.
    """

    def __init__(self, message: str, *, status_code: int = 0, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    @staticmethod
    def from_refusal(payload: object, *, status_code: int) -> CoreClientError:
        """Decode one official refusal body; malformed bodies fail visibly."""
        if not isinstance(payload, Mapping):
            raise ValueError(f"refusal body must be an object, got {type(payload).__name__}")
        envelope = ErrorEnvelope.from_payload(payload)
        return CoreClientError(envelope.error, status_code=status_code, code=envelope.code)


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
    if budget is not None and (type(budget) is not int or not 0 <= budget <= 9_223_372_036_854_775_807):
        raise ValueError("root_action_budget must fit a non-negative SQLite INTEGER or be null")


MAX_SQLITE_INTEGER: Final = 9_223_372_036_854_775_807


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """The validated approval fields Core applies to a parked request."""

    request_id: str
    decision: Literal["allow", "deny"]
    reason: str | None
    grant_session_policy: bool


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

    def __post_init__(self) -> None:
        _validated_prompt(self.prompt)
        _validated_steps(self.max_steps)
        _validated_root_action_budget(self.root_action_budget)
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
        return _decode(_APPROVAL_POLICY_RULE_ADAPTER, payload, "approval policy rule")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "rule_id": self.rule_id,
            "tool_name": self.tool_name,
            "created_at": self.created_at,
        }
        if self.pattern is not None:
            payload["pattern"] = self.pattern
        return payload


_APPROVAL_POLICY_RULE_ADAPTER: TypeAdapter[ApprovalPolicyRule] = TypeAdapter(ApprovalPolicyRule)


@dataclass(frozen=True, slots=True)
class ApprovalPolicyListReceipt:
    policies: tuple[ApprovalPolicyRule, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "policies", tuple(self.policies))

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ApprovalPolicyListReceipt:
        return _decode(_APPROVAL_POLICY_LIST_RECEIPT_ADAPTER, payload, "approval policy list receipt")

    def as_payload(self) -> dict[str, object]:
        return {"policies": [p.as_payload() for p in self.policies]}


_APPROVAL_POLICY_LIST_RECEIPT_ADAPTER: TypeAdapter[ApprovalPolicyListReceipt] = TypeAdapter(ApprovalPolicyListReceipt)


@dataclass(frozen=True, slots=True)
class ApprovalPolicyRevokeReceipt:
    revoked: bool

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ApprovalPolicyRevokeReceipt:
        return _decode(_APPROVAL_POLICY_REVOKE_RECEIPT_ADAPTER, payload, "approval policy revoke receipt")

    def as_payload(self) -> dict[str, object]:
        return {"revoked": self.revoked}


_APPROVAL_POLICY_REVOKE_RECEIPT_ADAPTER: TypeAdapter[ApprovalPolicyRevokeReceipt] = TypeAdapter(ApprovalPolicyRevokeReceipt)


@dataclass(frozen=True, slots=True)
class RunResult:
    """Outcome of one run/resume call: terminal facts, never a live handle."""

    session_id: str
    run_id: str
    revision_id: str
    status: Literal["completed", "waiting", "failed", "interrupted", "queued"]
    output: str | None = None
    error: str | None = None
    pending_approval: Mapping[str, object] | None = None
    pending_ask: Mapping[str, object] | None = None
    pending_composition: Mapping[str, object] | None = None
    stop_cause: StopCause | None = None
    budget_exhaustion: BudgetExhaustion | None = None

    def __post_init__(self) -> None:
        if self.pending_approval is not None:
            object.__setattr__(self, "pending_approval", own_json_object(self.pending_approval))
        if self.pending_ask is not None:
            object.__setattr__(self, "pending_ask", own_json_object(self.pending_ask))
        if self.pending_composition is not None:
            object.__setattr__(self, "pending_composition", own_json_object(self.pending_composition))

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RunResult:
        return _decode(_RUN_RESULT_ADAPTER, payload, "run result")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "revision_id": self.revision_id,
            "status": self.status,
            "output": self.output,
            "error": self.error,
            "pending_approval": None if self.pending_approval is None else json_wire_object(self.pending_approval),
        }
        if self.pending_ask is not None:
            payload["pending_ask"] = json_wire_object(self.pending_ask)
        if self.pending_composition is not None:
            payload["pending_composition"] = json_wire_object(self.pending_composition)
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
        return payload


_RUN_RESULT_ADAPTER: TypeAdapter[RunResult] = TypeAdapter(RunResult)


@dataclass(frozen=True, slots=True)
class CancelReceipt:
    """One cancellation request outcome."""

    session_id: str
    cancellation_requested: bool

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CancelReceipt:
        return _decode(_CANCEL_ADAPTER, payload, "cancel receipt")


_CANCEL_ADAPTER: TypeAdapter[CancelReceipt] = TypeAdapter(CancelReceipt)


@dataclass(frozen=True, slots=True)
class QueuedFollowup:
    """One queued user follow-up continuation awaiting a turn boundary."""

    continuation_id: str
    prompt: str
    revision_id: str
    created_at: int
    max_steps: int | None = None
    image_count: int = 0

    def as_payload(self) -> dict[str, object]:
        return {
            "continuation_id": self.continuation_id,
            "prompt": self.prompt,
            "revision_id": self.revision_id,
            "created_at": self.created_at,
            "max_steps": self.max_steps,
            "image_count": self.image_count,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> QueuedFollowup:
        return _decode(_QUEUED_FOLLOWUP_ADAPTER, payload, "queued follow-up")


_QUEUED_FOLLOWUP_ADAPTER: TypeAdapter[QueuedFollowup] = TypeAdapter(QueuedFollowup)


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
        return _decode(_FOLLOWUP_LIST_ADAPTER, payload, "follow-up list")


_FOLLOWUP_LIST_ADAPTER: TypeAdapter[FollowupListReceipt] = TypeAdapter(FollowupListReceipt)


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

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "continuation_id": self.continuation_id,
            "revision_id": self.revision_id,
            "prompt": self.prompt,
            "max_steps": self.max_steps,
            "image_count": self.image_count,
            "withdrawn": self.withdrawn,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> FollowupWithdrawReceipt:
        return _decode(_FOLLOWUP_WITHDRAW_ADAPTER, payload, "follow-up withdrawal")


_FOLLOWUP_WITHDRAW_ADAPTER: TypeAdapter[FollowupWithdrawReceipt] = TypeAdapter(FollowupWithdrawReceipt)


@dataclass(frozen=True, slots=True)
class RewindPoint:
    """One committed user turn where a session may fork backward."""

    sequence: int
    through_sequence: int
    turn_index: int
    prompt: str
    images: tuple[ImageAttachment, ...] = ()

    def __post_init__(self) -> None:
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("rewind point sequence must be an integer >= 1")
        if type(self.through_sequence) is not int or self.through_sequence != self.sequence - 1:
            raise ValueError("rewind point through_sequence must equal sequence - 1")
        if type(self.turn_index) is not int or self.turn_index < 1:
            raise ValueError("rewind point turn_index must be an integer >= 1")
        if not isinstance(self.prompt, str):
            raise ValueError("rewind point prompt must be a string")
        object.__setattr__(self, "images", tuple(self.images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "sequence": self.sequence,
            "through_sequence": self.through_sequence,
            "turn_index": self.turn_index,
            "prompt": self.prompt,
        }
        if self.images:
            payload["images"] = [image.as_payload() for image in self.images]
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindPoint:
        return _decode(_REWIND_POINT_ADAPTER, payload, "rewind point")


_REWIND_POINT_ADAPTER: TypeAdapter[RewindPoint] = TypeAdapter(RewindPoint)


@dataclass(frozen=True, slots=True)
class ForkedChildReceipt:
    """One surviving delegated child session cascaded alongside its rewound parent."""

    logical_child_id: str
    physical_child_id: str
    source_child_id: str
    parent_session_id: str
    through_sequence: int
    status: str

    def __post_init__(self) -> None:
        for name in ("logical_child_id", "physical_child_id", "source_child_id", "parent_session_id", "status"):
            val = getattr(self, name)
            if not isinstance(val, str) or not val:
                raise ValueError(f"forked child {name} must be a non-empty string")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("forked child through_sequence must be an integer >= 0")

    def as_payload(self) -> dict[str, object]:
        return {
            "logical_child_id": self.logical_child_id,
            "physical_child_id": self.physical_child_id,
            "source_child_id": self.source_child_id,
            "parent_session_id": self.parent_session_id,
            "through_sequence": self.through_sequence,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class RewindStateAction:
    """Disposition of one session-scoped plugin state snapshot across a rewind fork."""

    owner: str
    action: Literal["restored", "transformed", "omitted"]
    session_id: str
    version: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "owner": self.owner,
            "action": self.action,
            "session_id": self.session_id,
        }
        if self.version is not None:
            payload["version"] = self.version
        return payload


@dataclass(frozen=True, slots=True)
class IrreversibleEffectSummary:
    """Committed external execution or network effects occurring past the rewind cut."""

    session_id: str
    tool_name: str
    effects: tuple[str, ...]
    count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "effects", tuple(self.effects))

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "effects": list(self.effects),
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class RewindEffectSummary:
    """Managed effect breakdown for a rewind plan or committed derived-session fork."""

    forked_children: tuple[ForkedChildReceipt, ...] = ()
    pruned_children: tuple[str, ...] = ()
    cancelled_children: tuple[str, ...] = ()
    cancelled_processes: tuple[str, ...] = ()
    state_actions: tuple[RewindStateAction, ...] = ()
    irreversible_effects: tuple[IrreversibleEffectSummary, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "forked_children", tuple(self.forked_children))
        object.__setattr__(self, "pruned_children", tuple(self.pruned_children))
        object.__setattr__(self, "cancelled_children", tuple(self.cancelled_children))
        object.__setattr__(self, "cancelled_processes", tuple(self.cancelled_processes))
        object.__setattr__(self, "state_actions", tuple(self.state_actions))
        object.__setattr__(self, "irreversible_effects", tuple(self.irreversible_effects))

    def has_side_effects(self) -> bool:
        return bool(
            self.forked_children
            or self.pruned_children
            or self.cancelled_children
            or self.cancelled_processes
            or self.state_actions
            or self.irreversible_effects
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "forked_children": [child.as_payload() for child in self.forked_children],
            "pruned_children": list(self.pruned_children),
            "cancelled_children": list(self.cancelled_children),
            "cancelled_processes": list(self.cancelled_processes),
            "state_actions": [action.as_payload() for action in self.state_actions],
            "irreversible_effects": [item.as_payload() for item in self.irreversible_effects],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindEffectSummary:
        return _decode(_REWIND_EFFECT_SUMMARY_ADAPTER, payload, "rewind effect summary")


_REWIND_EFFECT_SUMMARY_ADAPTER: TypeAdapter[RewindEffectSummary] = TypeAdapter(RewindEffectSummary)


@dataclass(frozen=True, slots=True)
class RewindPlanReceipt:
    """Read-only dry-run plan of conversation, subagent, state, and external effects for rewind."""

    session_id: str
    through_sequence: int
    rewound_user_sequence: int | None = None
    restored_prompt: str | None = None
    restored_images: tuple[ImageAttachment, ...] = ()
    effects: RewindEffectSummary = RewindEffectSummary()

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("rewind plan session_id must be a non-empty string")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("rewind plan through_sequence must be an integer >= 0")
        object.__setattr__(self, "restored_images", tuple(self.restored_images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "through_sequence": self.through_sequence,
            "rewound_user_sequence": self.rewound_user_sequence,
            "restored_prompt": self.restored_prompt,
            "effects": self.effects.as_payload(),
        }
        if self.restored_images:
            payload["restored_images"] = [image.as_payload() for image in self.restored_images]
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindPlanReceipt:
        return _decode(_REWIND_PLAN_ADAPTER, payload, "rewind plan")


_REWIND_PLAN_ADAPTER: TypeAdapter[RewindPlanReceipt] = TypeAdapter(RewindPlanReceipt)


@dataclass(frozen=True, slots=True)
class RewindReceipt:
    """Durable derived-session fork created by rewinding a source session."""

    session: SessionRow
    source_session_id: str
    through_sequence: int
    rewound_user_sequence: int | None = None
    restored_prompt: str | None = None
    restored_images: tuple[ImageAttachment, ...] = ()
    effects: RewindEffectSummary | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source_session_id, str) or not self.source_session_id:
            raise ValueError("rewind receipt requires a non-empty source_session_id")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("rewind receipt through_sequence must be an integer >= 0")
        if self.rewound_user_sequence is not None and (type(self.rewound_user_sequence) is not int or self.rewound_user_sequence < 1):
            raise ValueError("rewind receipt rewound_user_sequence must be an integer >= 1 or null")
        if self.restored_prompt is not None and not isinstance(self.restored_prompt, str):
            raise ValueError("rewind receipt restored_prompt must be a string or null")
        object.__setattr__(self, "restored_images", tuple(self.restored_images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session": self.session.as_payload(),
            "source_session_id": self.source_session_id,
            "through_sequence": self.through_sequence,
            "rewound_user_sequence": self.rewound_user_sequence,
            "restored_prompt": self.restored_prompt,
        }
        if self.restored_images:
            payload["restored_images"] = [image.as_payload() for image in self.restored_images]
        if self.effects is not None:
            payload["effects"] = self.effects.as_payload()
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindReceipt:
        return _decode(_REWIND_RECEIPT_ADAPTER, payload, "rewind receipt")


_REWIND_RECEIPT_ADAPTER: TypeAdapter[RewindReceipt] = TypeAdapter(RewindReceipt)


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One stored session event as session event frames carry it.

    ``transcript`` preserves the server's conversation projection as a typed
    ``TranscriptEntry`` (``None`` for bookkeeping events); the wire shape is
    ``StreamEventWire``, always discriminated — this module knows no event vocabulary.
    """

    session_id: str
    sequence: int
    type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload: Mapping[str, object]
    transcript: TranscriptEntry | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", own_json_object(self.payload))

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> StreamEvent:
        from .transcript import decode_transcript_entry

        if not isinstance(payload, Mapping):
            raise ValueError("stream event payload must be an object")
        raw_transcript = payload.get("transcript")
        entry: TranscriptEntry | None = None
        if raw_transcript is not None:
            if not isinstance(raw_transcript, Mapping):
                raise ValueError("stream event transcript must be an object or null")
            entry = decode_transcript_entry(raw_transcript)
        body = {key: value for key, value in payload.items() if key != "transcript"}
        decoded = _decode(_STREAM_EVENT_ADAPTER, body, "stream event")
        object.__setattr__(decoded, "transcript", entry)
        return decoded


_STREAM_EVENT_ADAPTER: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)
