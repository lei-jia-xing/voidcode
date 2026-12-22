"""Strict Pydantic argument declarations shared by tools and commands."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, ValidationError


class Arguments(BaseModel):
    """Base for JSON object arguments validated without coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class NoArguments(Arguments):
    """An explicitly empty argument object."""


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


__all__ = ["Arguments", "NoArguments", "validation_error_message"]
