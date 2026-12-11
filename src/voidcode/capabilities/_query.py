"""Shared skeleton for optional typed plugin queries (ask/bind pairs).

One contract shape serves every capabilities query: strict request model in,
correlated answer out. ``QueryUnavailable`` (no admitted answerer, raised by
the runtime transport) and a ``None`` answer (answerer knows no such resource)
stay distinct; a malformed or uncorrelated answer is a ``QueryContractError``,
never a silent ``None``. Contracts whose answer is a list/value that always
exists declare ``nullable=False``: a ``None`` answer there has no meaning and
is a ``QueryContractError``, not absence.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol

from pydantic import BaseModel

from voidcode.sdk.plugin import PluginQuery, PluginQueryCaller
from voidcode.sdk.services import QueryContractError


class QueryTransport(Protocol):
    """The read-only transport a consumer uses to ask a named query."""

    def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None: ...


class _PayloadAnswer(Protocol):
    """Answer shape ``bind`` serializes back onto the wire."""

    def as_payload(self) -> dict[str, object]: ...


class TypedQuery[ReqT: BaseModel, AnsT: _PayloadAnswer]:
    """One named optional query: ``ask`` consumes, ``bind`` provides."""

    def __init__(
        self,
        *,
        name: str,
        request_model: type[ReqT],
        answer_from: Callable[[Mapping[str, object], ReqT], AnsT | None],
        nullable: bool = True,
    ) -> None:
        self._name = name
        self._request_model = request_model
        self._answer_from = answer_from
        self._nullable = nullable

    @property
    def name(self) -> str:
        return self._name

    def ask(self, services: QueryTransport, request: ReqT | None = None) -> AnsT | None:
        req = self._request_model() if request is None else request
        value = services.query(self._name, req.model_dump())
        if value is None:
            if not self._nullable:
                raise QueryContractError(f"query {self._name!r} answered outside its request/answer contract")
            return None
        if not isinstance(value, Mapping):
            raise QueryContractError(f"query {self._name!r} must answer with a JSON object")
        answer = self._answer_from(value, req)
        if answer is None:
            raise QueryContractError(f"query {self._name!r} answered outside its request/answer contract")
        return answer

    def bind(self, handler: Callable[[ReqT, PluginQueryCaller], AnsT | None]) -> PluginQuery:
        def invoke(arguments: Mapping[str, object], caller: PluginQueryCaller) -> Mapping[str, object] | None:
            req = self._request_model.model_validate(arguments)
            ans = handler(req, caller)
            return None if ans is None else ans.as_payload()

        return PluginQuery(name=self._name, handler=invoke)


__all__ = ["QueryTransport", "TypedQuery"]
