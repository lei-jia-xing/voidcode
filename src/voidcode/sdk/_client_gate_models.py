"""Typed pending gates carried by one client run result and its wire payload."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated

from pydantic import PlainValidator

from ._ask_models import AskRequest
from .codec import encode_tool_call
from .foreground import CompositionDraft
from .hooks import PolicyApprovalContext
from .json_values import decode_payload, json_wire_object
from .tools import ApprovalDiffPreview, ToolCall


@dataclass(frozen=True, slots=True)
class RewriteStep:
    """One recorded mutating gate rewrite, in original-to-effective order."""

    owner: str
    arguments: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError("rewrite step owner must be a non-empty string")
        if not isinstance(self.arguments, Mapping):
            raise ValueError("rewrite step arguments must be a JSON object")
        object.__setattr__(self, "arguments", json_wire_object(self.arguments))

    def as_payload(self) -> dict[str, object]:
        return {"owner": self.owner, "arguments": json_wire_object(self.arguments)}

    @staticmethod
    def from_payload(payload: object) -> RewriteStep:
        if not isinstance(payload, Mapping):
            raise ValueError("rewrite step must be a JSON object")
        owner = payload.get("owner")
        if not isinstance(owner, str) or not owner:
            raise ValueError("rewrite step owner must be a non-empty string")
        arguments = payload.get("arguments")
        if not isinstance(arguments, Mapping):
            raise ValueError("rewrite step arguments must be a JSON object")
        return RewriteStep(owner, arguments)


@dataclass(frozen=True, slots=True)
class PendingApproval:
    """The exact effective tool call awaiting an explicit approval decision."""

    request_id: str
    call: ToolCall
    batch_sequence: int | None = None
    owner: str | None = None
    definition_digest: str | None = None
    target_id: str | None = None
    original_call: ToolCall | None = None
    rewrites: tuple[RewriteStep, ...] = ()
    policy_context: PolicyApprovalContext | None = None
    approval_preview: ApprovalDiffPreview | None = None
    target_revision_id: str | None = None
    eligible_owners: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, str) or not self.request_id:
            raise ValueError("pending approval requires a request identity")
        if not isinstance(self.call, ToolCall) or not self.call.tool_name:
            raise ValueError("pending approval requires a named tool call")
        if self.batch_sequence is not None and (type(self.batch_sequence) is not int or self.batch_sequence < 1):
            raise ValueError("pending approval batch_sequence must be positive")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> PendingApproval:
        policy_context = PolicyApprovalContext.from_payload(payload)
        body = {key: value for key, value in payload.items() if key not in {"policy_owner", "policy_question", "policy_preview"}}
        if "policy_context" in body:
            raise ValueError("pending approval policy_context is not a wire field")
        if policy_context is not None:
            body["policy_context"] = {
                "owner": policy_context.owner,
                "ask": {"question": policy_context.ask.question, "preview": policy_context.ask.preview},
            }
        return decode_payload(PendingApproval, body, "pending approval")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"request_id": self.request_id, "call": encode_tool_call(self.call)}
        for name in (
            "batch_sequence",
            "owner",
            "definition_digest",
            "target_id",
            "target_revision_id",
        ):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.policy_context is not None:
            payload["policy_owner"] = self.policy_context.owner
            payload["policy_question"] = self.policy_context.ask.question
            if self.policy_context.ask.preview is not None:
                payload["policy_preview"] = self.policy_context.ask.preview
        if self.eligible_owners is not None:
            payload["eligible_owners"] = list(self.eligible_owners)
        if self.original_call is not None:
            payload["original_call"] = encode_tool_call(self.original_call)
        if self.rewrites:
            payload["rewrites"] = [step.as_payload() for step in self.rewrites]
        if self.approval_preview is not None:
            payload["approval_preview"] = self.approval_preview.as_payload()
        return payload


def decode_pending_approval(payload: object) -> PendingApproval:
    if not isinstance(payload, Mapping):
        raise ValueError("pending approval must be an object")
    return PendingApproval.from_payload(payload)


def _decode_ask_request(payload: object) -> AskRequest:
    if not isinstance(payload, Mapping):
        raise ValueError("pending ask request must be an object")
    # The ask contract owns the tagged question wire decoder.
    return AskRequest.from_payload(payload)


@dataclass(frozen=True, slots=True)
class PendingAsk:
    """A model-initiated question parked on its durable request identity."""

    request: Annotated[AskRequest, PlainValidator(_decode_ask_request, json_schema_input_type=dict[str, object])]
    parked_at_ms: int
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, AskRequest):
            raise ValueError("pending ask requires a typed request")
        if type(self.parked_at_ms) is not int or self.parked_at_ms < 0:
            raise ValueError("pending ask parked_at_ms must be non-negative")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> PendingAsk:
        return decode_payload(PendingAsk, payload, "pending ask")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"request": self.request.as_payload(), "parked_at_ms": self.parked_at_ms}
        if self.idempotency_key is not None:
            payload["idempotency_key"] = self.idempotency_key
        return payload


@dataclass(frozen=True, slots=True)
class PendingComposition:
    """A foreground composition that may itself be parked on another typed gate."""

    composition_id: str
    tool_name: str
    owner: str
    revision_id: str
    draft: CompositionDraft
    parked_at_ms: int
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        for field in ("composition_id", "tool_name", "owner", "revision_id"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value:
                raise ValueError(f"pending composition requires a non-empty {field}")
        if not isinstance(self.draft, CompositionDraft):
            raise ValueError("pending composition requires a typed draft")
        if type(self.parked_at_ms) is not int or self.parked_at_ms < 0:
            raise ValueError("pending composition parked_at_ms must be non-negative")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> PendingComposition:
        return decode_payload(PendingComposition, payload, "pending composition")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "composition_id": self.composition_id,
            "tool_name": self.tool_name,
            "owner": self.owner,
            "revision_id": self.revision_id,
            "draft": self.draft.as_payload(),
            "parked_at_ms": self.parked_at_ms,
        }
        if self.idempotency_key is not None:
            payload["idempotency_key"] = self.idempotency_key
        return payload
