"""Optional active-plan query contract shared by ``plan`` and consumers such as ``handoff``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from voidcode.capabilities._query import TypedQuery
from voidcode.sdk.json_values import decode_payload

ACTIVE_PLAN_QUERY: Final[str] = "plan.active"


class ActivePlanRequest(BaseModel):
    """Empty strict request for the caller lease's active plan state."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class ActivePlanAnswer(BaseModel):
    """Active planning session metadata (URI and optional focus)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    plan_uri: str = Field(min_length=1, pattern=r"^local://\S+")
    focus: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {"plan_uri": self.plan_uri, "focus": self.focus}


_ACTIVE_PLAN_ADAPTER: TypeAdapter[ActivePlanAnswer] = TypeAdapter(ActivePlanAnswer)


def _decode_active_plan(raw: Mapping[str, object], _req: ActivePlanRequest) -> ActivePlanAnswer:
    return decode_payload(_ACTIVE_PLAN_ADAPTER, raw, ACTIVE_PLAN_QUERY)


ACTIVE_PLAN = TypedQuery(
    name=ACTIVE_PLAN_QUERY,
    request_model=ActivePlanRequest,
    answer_from=_decode_active_plan,
    nullable=True,
)
