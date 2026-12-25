"""Strict Pydantic argument declarations shared by tools and commands."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from .json_values import json_wire_object, model_adapter, own_json_object


class Arguments(BaseModel):
    """Base for JSON object arguments validated without coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class NoArguments(Arguments):
    """An explicitly empty argument object."""


class _ArgumentSpec[T](ABC):
    """Internal common type for the two concrete argument contract variants."""

    __slots__ = ()

    @property
    @abstractmethod
    def schema(self) -> Mapping[str, object]: ...

    @abstractmethod
    def decode(self, arguments: Mapping[str, object]) -> T: ...


@dataclass(frozen=True, slots=True, init=False)
class ModelArguments[T](_ArgumentSpec[T]):
    """A typed model (or union) with one explicit optional public schema."""

    schema: Mapping[str, object]
    _adapter: TypeAdapter[T]

    def __init__(self, model: type[T] | TypeAdapter[T], *, schema: Mapping[str, object] | None = None) -> None:
        adapter = model_adapter(model) if isinstance(model, type) else model
        object.__setattr__(self, "_adapter", adapter)
        generated = {"type": "object", **adapter.json_schema()} if schema is None else schema
        object.__setattr__(self, "schema", own_json_object(generated))

    def decode(self, arguments: Mapping[str, object]) -> T:
        return self._adapter.validate_python(json_wire_object(arguments))


@dataclass(frozen=True, slots=True)
class JsonArguments(_ArgumentSpec[Mapping[str, object]]):
    """A dynamic public JSON Schema; dispatch validates it before the handler."""

    schema: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema", own_json_object(self.schema))

    def decode(self, arguments: Mapping[str, object]) -> Mapping[str, object]:
        return own_json_object(arguments)


type ArgumentInput[T] = type[T] | TypeAdapter[T] | _ArgumentSpec[T]


def argument_spec[T](args: ArgumentInput[T]) -> _ArgumentSpec[T]:
    if isinstance(args, (type, TypeAdapter)):
        return ModelArguments(cast(type[T] | TypeAdapter[T], args))
    if not isinstance(args, (ModelArguments, JsonArguments)):
        raise TypeError("arguments must declare a model, type adapter, ModelArguments, or JsonArguments")
    return args


def validation_error_message(label: str, error: ValidationError) -> str:
    """Render the first validation failure without echoing argument values."""
    errors = error.errors(include_url=False, include_context=False, include_input=False)
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    raw_msg = str(first.get("msg", "invalid value")).removeprefix("Value error, ")
    detail = f"{location}: {raw_msg}" if location else raw_msg
    message = f"{label} rejected invalid arguments: {detail}"
    if len(errors) > 1:
        message += f" (+{len(errors) - 1} more)"
    return message


__all__ = ["Arguments", "NoArguments", "ModelArguments", "JsonArguments", "validation_error_message"]
