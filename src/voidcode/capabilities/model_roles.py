"""Optional model-role routing query contract, independent of implementing plugins.

``QueryUnavailable`` means no admitted provider-role plugin answers the query; ``None`` means
no target model is configured for that role. Malformed answers raise ``QueryContractError``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from voidcode.sdk.plugin import PluginQuery, PluginQueryCaller
from voidcode.sdk.services import QueryContractError, QueryUnavailable, ToolServices

MODEL_ROLE_QUERY = "workspace.model_role"

type ModelRoleName = Literal["smol", "slow", "plan", "compaction", "judge"]
VALID_MODEL_ROLES: Final[tuple[ModelRoleName, ...]] = ("smol", "slow", "plan", "compaction", "judge")
VALID_MODEL_ROLE_MAP: Final[Mapping[str, ModelRoleName]] = {role: role for role in VALID_MODEL_ROLES}


@dataclass(frozen=True, slots=True)
class ModelRoleAnswer:
    """Resolved model target for one declared role."""

    role: ModelRoleName
    model: str

    @classmethod
    def from_query(cls, value: Mapping[str, object], *, role: ModelRoleName) -> ModelRoleAnswer | None:
        answered_role = value.get("role")
        model = value.get("model")
        if answered_role != role or not isinstance(model, str) or not model or "/" not in model:
            return None
        return cls(role=role, model=model)

    def as_payload(self) -> dict[str, object]:
        return {"role": self.role, "model": self.model}


class ModelRoleRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: ModelRoleName


class _ModelRoleQuery:
    name: str = MODEL_ROLE_QUERY

    def ask(self, services: ToolServices, request: ModelRoleRequest) -> ModelRoleAnswer | None:
        value = services.query(self.name, request.model_dump())
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise QueryContractError(f"query {self.name!r} must answer with a JSON object")
        answer = ModelRoleAnswer.from_query(value, role=request.role)
        if answer is None:
            raise QueryContractError(f"query {self.name!r} answered outside its request/answer contract")
        return answer

    def bind(self, handler: Callable[[ModelRoleRequest, PluginQueryCaller], ModelRoleAnswer | None]) -> PluginQuery:
        def invoke(arguments: Mapping[str, object], caller: PluginQueryCaller) -> Mapping[str, object] | None:
            req = ModelRoleRequest.model_validate(arguments)
            ans = handler(req, caller)
            return None if ans is None else ans.as_payload()

        return PluginQuery(name=self.name, handler=invoke)


MODEL_ROLES = _ModelRoleQuery()


def resolve_role_model(services: ToolServices, *preferred_roles: ModelRoleName) -> str | None:
    """Resolve the first configured target model among ``preferred_roles``, or ``None``.

    Falls back to ``None`` when the query provider is unavailable or roles are unset; lets
    ``QueryContractError`` propagate loudly.
    """
    for role in preferred_roles:
        try:
            answer = MODEL_ROLES.ask(services, ModelRoleRequest(role=role))
        except QueryUnavailable:
            return None
        if answer is not None:
            return answer.model
    return None


__all__ = [
    "MODEL_ROLES",
    "MODEL_ROLE_QUERY",
    "VALID_MODEL_ROLES",
    "VALID_MODEL_ROLE_MAP",
    "ModelRoleAnswer",
    "ModelRoleName",
    "ModelRoleRequest",
    "resolve_role_model",
]
