from __future__ import annotations

import pytest
from pydantic import ValidationError

from voidcode.sdk._client_run_models import (
    ApprovalDecision,
    ResumeRequest,
    ResumeSpec,
    RootActionExtension,
)
from voidcode.sdk.services import SQLITE_INT_MAX


def test_resume_defaults_and_typed_groups() -> None:
    spec = ResumeSpec()
    assert spec.model_dump() == {
        "approval_request_id": None,
        "decision": None,
        "max_steps": None,
        "extend_root_actions": None,
        "root_action_grant_id": None,
        "interaction": None,
        "reason": None,
        "grant_session_policy": False,
        "grant_policy_pattern": None,
    }
    assert spec.approval_decision is None
    assert spec.root_action_extension is None


def test_resume_groups_validated_approval_and_budget_fields() -> None:
    spec = ResumeSpec(
        approval_request_id="request-1",
        decision="deny",
        reason="not allowed",
        extend_root_actions=2,
        root_action_grant_id="grant-1",
    )
    assert spec.approval_decision == ApprovalDecision("request-1", "deny", "not allowed", False)
    assert spec.root_action_extension == RootActionExtension(2, "grant-1")


@pytest.mark.parametrize(
    "fields",
    [
        {"approval_request_id": "request-1"},
        {"decision": "allow"},
        {"extend_root_actions": 1},
        {"root_action_grant_id": "grant-1"},
        {"approval_request_id": "request-1", "decision": "allow", "reason": "because"},
        {"approval_request_id": "request-1", "decision": "deny", "grant_session_policy": True},
    ],
)
def test_resume_rejects_mismatched_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ResumeSpec.model_validate(fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"max_steps": True},
        {"max_steps": 0},
        {"extend_root_actions": True},
        {"extend_root_actions": 0},
        {"extend_root_actions": SQLITE_INT_MAX + 1},
        {"grant_session_policy": 1},
        {"decision": "maybe"},
        {"interaction": "automatic"},
        {"reason": "   "},
        {"approval_request_id": ""},
        {"root_action_grant_id": "bad\0id"},
        {"unknown": True},
    ],
)
def test_resume_rejects_invalid_types_values_and_unknown_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ResumeSpec.model_validate(fields)


def test_resume_reason_has_one_shared_length_bound() -> None:
    spec = ResumeSpec(approval_request_id="request-1", decision="deny", reason="x" * 1000)
    assert spec.reason is not None and len(spec.reason) == 1000
    with pytest.raises(ValidationError):
        ResumeSpec(approval_request_id="request-1", decision="deny", reason="x" * 1001)


def test_resume_is_frozen_and_request_reuses_the_same_contract() -> None:
    spec = ResumeSpec(max_steps=2)
    with pytest.raises(ValidationError):
        spec.max_steps = 3  # ty: ignore[invalid-assignment]

    request = ResumeRequest(session_id="session-1", **spec.model_dump())
    assert request.spec == spec
    assert request.model_dump(exclude_none=True, exclude_defaults=True) == {"session_id": "session-1", "max_steps": 2}
    properties = request.model_json_schema()["properties"]
    assert properties["max_steps"]["anyOf"][0]["minimum"] == 1
    assert properties["reason"]["anyOf"][0]["maxLength"] == 1000
    assert request.model_json_schema()["$defs"]["SessionId"]["pattern"] == r"^[^/\x00]+$"


@pytest.mark.parametrize("session_id", ["", "bad/session", "bad\0session", "x" * 129])
def test_resume_request_rejects_invalid_session_ids(session_id: str) -> None:
    with pytest.raises(ValidationError):
        ResumeRequest(session_id=session_id)
