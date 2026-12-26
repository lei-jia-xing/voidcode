"""Exact receipts for an admitted user turn or an atomically queued follow-up."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from .json_values import decode_payload


@dataclass(frozen=True, slots=True)
class RunAdmission:
    session_id: str
    run_id: str
    revision_id: str
    sequence: int
    kind: Literal["run"] = "run"

    def __post_init__(self) -> None:
        for value in (self.session_id, self.run_id, self.revision_id):
            if not isinstance(value, str) or not value:
                raise ValueError("run admission requires non-empty identities")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("run admission requires a positive committed sequence")

    def as_payload(self) -> dict[str, object]:
        return asdict(self)

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RunAdmission:
        receipt = decode_admission(payload)
        if not isinstance(receipt, RunAdmission):
            raise ValueError("expected a run admission")
        return receipt


@dataclass(frozen=True, slots=True)
class QueuedAdmission:
    session_id: str
    continuation_id: str
    revision_id: str
    sequence: int
    kind: Literal["queued"] = "queued"

    def __post_init__(self) -> None:
        for value in (self.session_id, self.continuation_id, self.revision_id):
            if not isinstance(value, str) or not value:
                raise ValueError("queued admission requires non-empty identities")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("queued admission requires a positive committed sequence")

    def as_payload(self) -> dict[str, object]:
        return asdict(self)

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> QueuedAdmission:
        receipt = decode_admission(payload)
        if not isinstance(receipt, QueuedAdmission):
            raise ValueError("expected a queued admission")
        return receipt


type AdmissionReceipt = Annotated[RunAdmission | QueuedAdmission, Field(discriminator="kind")]


def decode_admission(payload: Mapping[str, object]) -> AdmissionReceipt:
    return decode_payload(TypeAdapter(AdmissionReceipt), payload, "run admission")
