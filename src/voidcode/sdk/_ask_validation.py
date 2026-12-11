"""Ask answer shapes, errors, and the shared answer validator."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ._ask_models import AskMultiSelect, AskRequest, AskRequestDraft
from .json_values import json_wire_object, own_json_object
from .suspend import SuspendPark
from .views import INTEGER_LITERAL_PATTERN, NUMBER_LITERAL_PATTERN, FormField

AskAnswerStatus = Literal["answered", "cancelled", "expired"]


@dataclass(frozen=True, slots=True)
class AskAnswer:
    request_id: str
    values: Mapping[str, object]
    status: AskAnswerStatus
    terminal_sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, str) or not self.request_id:
            raise ValueError("ask answer requires a non-empty request_id")
        if not isinstance(self.values, Mapping):
            raise ValueError("ask answer values must be an object")
        object.__setattr__(self, "values", own_json_object(self.values))
        if self.status not in ("answered", "cancelled", "expired"):
            raise ValueError(f"unknown ask answer status {self.status!r}")
        if type(self.terminal_sequence) is not int or self.terminal_sequence < 1:
            raise ValueError("ask answer terminal sequence must be a positive integer")

    def as_payload(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "values": json_wire_object(self.values),
            "status": self.status,
            "terminal_sequence": self.terminal_sequence,
        }


@dataclass(frozen=True, slots=True)
class AskResultBody:
    """Typed tool-result body for the adopted ask success (validated by consumers via
    try_validate_tool_body against the ask tool's output_schema)."""

    answers: Mapping[str, object]
    status: Literal["answered"] = "answered"

    def __post_init__(self) -> None:
        if not isinstance(self.answers, Mapping):
            raise ValueError("ask result body answers must be an object")
        object.__setattr__(self, "answers", own_json_object(self.answers))
        if self.status != "answered":
            raise ValueError("ask result body status is always 'answered'")

    def as_payload(self) -> dict[str, object]:
        return {"answers": json_wire_object(self.answers), "status": self.status}


class AskError(ValueError):
    """An ask is unknown, not pending, already answered, or already parked.

    Already-parked is the one-park-per-cursor rule (D1): a second suspend
    while the session holds a live park is refused visibly rather than
    queued; sequential asks are the supported shape.
    """


class AskAlreadyParked(AskError):
    """A second suspend was attempted while the session holds a live park.

    One-park-per-cursor rule (D1): the second ask fails visibly rather than
    queueing; sequential asks are the supported shape.
    """


class AskValidationError(ValueError):
    """One ask answer failed validation, carrying the failing field plus its reason."""

    def __init__(self, field: str, reason: str) -> None:
        if not isinstance(field, str):
            raise ValueError("ask validation error requires a field name")
        if not isinstance(reason, str) or not reason:
            raise ValueError("ask validation error requires a reason")
        self._field = field
        self._reason = reason
        super().__init__(f"ask answer invalid for field {field!r}: {reason}")

    @property
    def field(self) -> str:
        return self._field

    @property
    def reason(self) -> str:
        return self._reason


def _validate_field(
    field: FormField,
    name: str,
    label: str,
    raw: object,
    present: bool,
    validated: dict[str, object],
) -> None:
    if field.options is not None and raw not in (None, ""):
        if not isinstance(raw, str) or raw not in {option.id for option in field.options}:
            raise AskValidationError(field=name, reason=f"Field '{label}' must be one of the available choices.")
    if field.field_type == "boolean":
        if raw is True or raw is False:
            validated[name] = raw
            return
        if present and raw is not None and not isinstance(raw, bool) and not (isinstance(raw, str) and not raw.strip()):
            raise AskValidationError(field=name, reason=f"Field '{label}' must be a boolean.")
        if field.required:
            raise AskValidationError(field=name, reason=f"Field '{label}' is required.")
        return
    if field.field_type == "integer" and isinstance(raw, int) and not isinstance(raw, bool):
        validated[name] = raw
        return
    if field.field_type == "number" and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if not math.isfinite(float(raw)):
            raise AskValidationError(field=name, reason=f"Field '{label}' must be a finite number.")
        validated[name] = raw
        return
    if present and raw is not None and not isinstance(raw, str):
        raise AskValidationError(field=name, reason=f"Field '{label}' must be text.")
    text = "" if raw is None else str(raw)
    if not text.strip():
        if field.required:
            raise AskValidationError(field=name, reason=f"Field '{label}' is required.")
        return
    candidate = text.strip()
    if field.field_type == "integer":
        if not INTEGER_LITERAL_PATTERN.match(candidate):
            raise AskValidationError(field=name, reason=f"Field '{label}' must be an integer.")
        validated[name] = int(candidate)
    elif field.field_type == "number":
        if not NUMBER_LITERAL_PATTERN.match(candidate):
            raise AskValidationError(field=name, reason=f"Field '{label}' must be a number.")
        value = float(candidate)
        if not math.isfinite(value):
            raise AskValidationError(field=name, reason=f"Field '{label}' must be a finite number.")
        validated[name] = value
    else:
        validated[name] = text


def _validate_multi(
    question: AskMultiSelect,
    name: str,
    label: str,
    raw: object,
    present: bool,
    validated: dict[str, object],
) -> None:
    if not present or raw is None:
        if question.required:
            raise AskValidationError(field=name, reason=f"Field '{label}' is required.")
        return
    if not isinstance(raw, (list, tuple)):
        raise AskValidationError(field=name, reason=f"Field '{label}' must be a list of choice ids.")
    option_ids = {option.id for option in question.options}
    selections = list(raw)
    for selection in selections:
        if not isinstance(selection, str) or selection not in option_ids:
            raise AskValidationError(field=name, reason=f"Field '{label}' must be one of the available choices.")
    if len(set(selections)) != len(selections):
        raise AskValidationError(field=name, reason=f"Field '{label}' must not repeat choices.")
    if not selections:
        if question.required:
            raise AskValidationError(field=name, reason=f"Field '{label}' is required.")
        return
    if len(selections) < question.min_selections:
        raise AskValidationError(field=name, reason=f"Field '{label}' must select at least {question.min_selections} choice(s).")
    if question.max_selections is not None and len(selections) > question.max_selections:
        raise AskValidationError(field=name, reason=f"Field '{label}' must select at most {question.max_selections} choice(s).")
    validated[name] = tuple(selections)


def validate_ask_answer(request: AskRequest, values: Mapping[str, object]) -> dict[str, object]:
    """Strict shared validator used by BOTH clients and Core (single implementation, no drift).

    Mirrors validate_form_submission (sdk/views.py:481-556): absent-vs-blank
    tri-state, strict integer/number literals (sdk/views.py:454-455), boolean
    tri-state, options membership, text verbatim (sdk/views.py:553-555),
    omit-rather-than-fabricate (sdk/views.py:538); plus multi membership +
    min/max_selections, plus unknown-extra rejection. Raises
    AskValidationError visibly; no coercion, no default filling.
    """
    if not isinstance(request, AskRequest):
        raise ValueError("ask answer validation requires an AskRequest")
    if not isinstance(values, Mapping):
        raise ValueError("ask answer values must be an object")
    known = {question.name for question in request.questions}
    for key in values:
        if key not in known:
            raise AskValidationError(field=key if isinstance(key, str) else str(key), reason="unknown question.")
    validated: dict[str, object] = {}
    for question in request.questions:
        name = question.name
        label = question.label or name
        raw = values.get(name)
        present = name in values
        if isinstance(question, AskMultiSelect):
            _validate_multi(question, name, label, raw, present, validated)
        else:
            _validate_field(question, name, label, raw, present, validated)
    return validated


class SuspendAsk(SuspendPark):
    """Unwind a tool callback to park it for a user ask."""

    def __init__(self, draft: AskRequestDraft, *, idempotency_key: str | None = None) -> None:
        if not isinstance(draft, AskRequestDraft):
            raise ValueError("suspend ask requires an AskRequestDraft")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise ValueError("ask idempotency key must be non-empty text or null")
        self._draft = draft
        self._idempotency_key = idempotency_key
        intent: dict[str, object] = {"draft": draft.as_payload()}
        if idempotency_key is not None:
            intent["idempotency_key"] = idempotency_key
        super().__init__("ask", intent)

    @property
    def draft(self) -> AskRequestDraft:
        return self._draft

    @property
    def idempotency_key(self) -> str | None:
        return self._idempotency_key
