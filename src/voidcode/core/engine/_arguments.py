"""Pydantic argument declarations for reserved Core commands and tools."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from ...sdk._client_run_models import ResumeSpec
from ...sdk.arguments import Arguments, NoArguments


class ResumeCommandArgs(Arguments):
    approval_request_id: str | None = Field(default=None, min_length=1, max_length=128)
    decision: Literal["allow", "deny"] | None = None

    @model_validator(mode="after")
    def paired_approval(self) -> ResumeCommandArgs:
        if (self.approval_request_id is None) != (self.decision is None):
            raise ValueError("approval_request_id and decision travel together or not at all")
        return self

    def to_spec(self) -> ResumeSpec:
        return ResumeSpec(approval_request_id=self.approval_request_id, decision=self.decision)


class ReloadToolArgs(Arguments):
    reason: str | None = Field(default=None, max_length=500)


class HelpCommandArgs(Arguments):
    """Reserved help: no name lists the catalog; a canonical name gives its detail."""

    name: str | None = Field(default=None, min_length=1, max_length=128)


__all__ = ["HelpCommandArgs", "NoArguments", "ReloadToolArgs", "ResumeCommandArgs"]
