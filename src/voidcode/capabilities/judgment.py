"""Declarative structured judgment helpers (choice, noul, score) over ``model_query_structured``."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from voidcode.sdk.provider import ProviderDoneReason
from voidcode.sdk.services import StructuredModelResult, StructuredQueryParseError

NoulLabel = Literal["yes", "no", "unknown"]
_NOUL_LABELS: tuple[NoulLabel, ...] = ("yes", "no", "unknown")
_NOUL_TO_BOOL: Mapping[NoulLabel, bool | None] = {
    "yes": True,
    "no": False,
    "unknown": None,
}


class ModelQueryClient(Protocol):
    """Minimal capability slice required for structured judgments."""

    def model_query_structured(
        self,
        prompt: str,
        *,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
    ) -> StructuredModelResult: ...


@dataclass(frozen=True, slots=True)
class ChoiceVerdict:
    """Validated discrete-choice judgment."""

    choice: str
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class NoulVerdict:
    """Validated tri-state (nullable boolean) judgment: ``yes``/``no``/``unknown``."""

    value: bool | None
    label: NoulLabel
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class ScoreVerdict:
    """Validated bounded numeric score judgment."""

    score: float
    min_score: float
    max_score: float
    integer: bool
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class JudgmentResult[VerdictT]:
    """Unified typed judgment envelope preserving raw text and structured errors."""

    verdict: VerdictT | None
    parse_error: StructuredQueryParseError | None = None
    raw_text: str = ""
    done_reason: ProviderDoneReason = "completed"

    @property
    def ok(self) -> bool:
        return self.verdict is not None


def _unique_options(options: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(options, Sequence) or isinstance(options, (str, bytes)) or not options:
        raise ValueError("choice judgment requires a non-empty sequence of string options")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in options:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("choice judgment options must be non-empty strings")
        if item in seen:
            raise ValueError(f"duplicate choice option: {item!r}")
        seen.add(item)
        cleaned.append(item)
    return tuple(cleaned)


def _validate_score_bounds(min_score: float, max_score: float, *, integer: bool) -> None:
    if isinstance(min_score, bool) or isinstance(max_score, bool):
        raise ValueError("score bounds must be numbers, not booleans")
    if not (math.isfinite(min_score) and math.isfinite(max_score)):
        raise ValueError("score bounds must be finite numbers")
    if min_score >= max_score:
        raise ValueError("score min_score must be strictly less than max_score")
    if integer and (int(min_score) != min_score or int(max_score) != max_score):
        raise ValueError("integer score judgment requires integer min_score and max_score")


def choice_schema(options: Sequence[str], *, require_rationale: bool = True) -> dict[str, object]:
    """Draft 2020-12 strict schema for selecting one option from ``options``."""
    unique = _unique_options(options)
    properties: dict[str, object] = {
        "choice": {"type": "string", "enum": list(unique)},
    }
    required = ["choice"]
    if require_rationale:
        properties["rationale"] = {"type": "string", "minLength": 1}
        required.append("rationale")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def noul_schema(*, require_rationale: bool = True) -> dict[str, object]:
    """Draft 2020-12 strict schema for nullable boolean (``yes`` / ``no`` / ``unknown``)."""
    properties: dict[str, object] = {
        "verdict": {"type": "string", "enum": list(_NOUL_LABELS)},
    }
    required = ["verdict"]
    if require_rationale:
        properties["rationale"] = {"type": "string", "minLength": 1}
        required.append("rationale")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def score_schema(
    *,
    min_score: float = 0,
    max_score: float = 10,
    integer: bool = True,
    require_rationale: bool = True,
) -> dict[str, object]:
    """Draft 2020-12 strict schema for a bounded numeric rating."""
    _validate_score_bounds(min_score, max_score, integer=integer)
    score_prop: dict[str, object] = {
        "type": "integer" if integer else "number",
        "minimum": int(min_score) if integer else min_score,
        "maximum": int(max_score) if integer else max_score,
    }
    properties: dict[str, object] = {"score": score_prop}
    required = ["score"]
    if require_rationale:
        properties["rationale"] = {"type": "string", "minLength": 1}
        required.append("rationale")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _extract_rationale(data: Mapping[str, object], *, required: bool) -> tuple[str | None, str | None]:
    if not required and "rationale" not in data:
        return "", None
    raw = data.get("rationale")
    if not isinstance(raw, str) or not raw.strip():
        return None, "missing or empty rationale string"
    return raw.strip(), None


def _schema_error(raw_text: str, done_reason: ProviderDoneReason, message: str, *, path: str) -> StructuredQueryParseError:
    _ = (raw_text, done_reason)
    return StructuredQueryParseError(kind="schema_violation", message=message, path=path)


def judge_choice(
    services: ModelQueryClient,
    prompt: str,
    *,
    options: Sequence[str],
    require_rationale: bool = True,
    model: str | None = None,
    max_output_tokens: int | None = None,
    include_context: bool = False,
) -> JudgmentResult[ChoiceVerdict]:
    """Run one structured discrete-choice model judgment."""
    unique = _unique_options(options)
    schema = choice_schema(unique, require_rationale=require_rationale)
    result = services.model_query_structured(
        prompt,
        result_schema=schema,
        model=model,
        max_output_tokens=max_output_tokens,
        include_context=include_context,
    )
    if result.parse_error is not None or result.data is None:
        return JudgmentResult(verdict=None, parse_error=result.parse_error, raw_text=result.raw_text, done_reason=result.done_reason)
    raw_choice = result.data.get("choice")
    if not isinstance(raw_choice, str) or raw_choice not in unique:
        err = _schema_error(result.raw_text, result.done_reason, f"choice must be one of {', '.join(unique)}", path="$.choice")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    rationale, err_msg = _extract_rationale(result.data, required=require_rationale)
    if err_msg is not None or rationale is None:
        err = _schema_error(result.raw_text, result.done_reason, err_msg or "invalid rationale", path="$.rationale")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    return JudgmentResult(
        verdict=ChoiceVerdict(choice=raw_choice, rationale=rationale),
        parse_error=None,
        raw_text=result.raw_text,
        done_reason=result.done_reason,
    )


def judge_noul(
    services: ModelQueryClient,
    prompt: str,
    *,
    require_rationale: bool = True,
    model: str | None = None,
    max_output_tokens: int | None = None,
    include_context: bool = False,
) -> JudgmentResult[NoulVerdict]:
    """Run one structured tri-state (nullable boolean) judgment."""
    schema = noul_schema(require_rationale=require_rationale)
    result = services.model_query_structured(
        prompt,
        result_schema=schema,
        model=model,
        max_output_tokens=max_output_tokens,
        include_context=include_context,
    )
    if result.parse_error is not None or result.data is None:
        return JudgmentResult(verdict=None, parse_error=result.parse_error, raw_text=result.raw_text, done_reason=result.done_reason)
    raw_verdict = result.data.get("verdict")
    if raw_verdict == "yes":
        label: NoulLabel = "yes"
    elif raw_verdict == "no":
        label = "no"
    elif raw_verdict == "unknown":
        label = "unknown"
    else:
        err = _schema_error(result.raw_text, result.done_reason, "verdict must be yes, no, or unknown", path="$.verdict")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    rationale, err_msg = _extract_rationale(result.data, required=require_rationale)
    if err_msg is not None or rationale is None:
        err = _schema_error(result.raw_text, result.done_reason, err_msg or "invalid rationale", path="$.rationale")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    return JudgmentResult(
        verdict=NoulVerdict(value=_NOUL_TO_BOOL[label], label=label, rationale=rationale),
        parse_error=None,
        raw_text=result.raw_text,
        done_reason=result.done_reason,
    )


def judge_score(
    services: ModelQueryClient,
    prompt: str,
    *,
    min_score: float = 0,
    max_score: float = 10,
    integer: bool = True,
    require_rationale: bool = True,
    model: str | None = None,
    max_output_tokens: int | None = None,
    include_context: bool = False,
) -> JudgmentResult[ScoreVerdict]:
    """Run one structured bounded numeric score judgment."""
    schema = score_schema(min_score=min_score, max_score=max_score, integer=integer, require_rationale=require_rationale)
    result = services.model_query_structured(
        prompt,
        result_schema=schema,
        model=model,
        max_output_tokens=max_output_tokens,
        include_context=include_context,
    )
    if result.parse_error is not None or result.data is None:
        return JudgmentResult(verdict=None, parse_error=result.parse_error, raw_text=result.raw_text, done_reason=result.done_reason)
    raw_score = result.data.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        err = _schema_error(result.raw_text, result.done_reason, "score must be a finite number", path="$.score")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    if integer and type(raw_score) is not int:
        err = _schema_error(result.raw_text, result.done_reason, "score must be an integer", path="$.score")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    numeric = float(raw_score)
    if not math.isfinite(numeric) or numeric < min_score or numeric > max_score:
        err = _schema_error(
            result.raw_text,
            result.done_reason,
            f"score {numeric} falls outside [{min_score}, {max_score}]",
            path="$.score",
        )
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    rationale, err_msg = _extract_rationale(result.data, required=require_rationale)
    if err_msg is not None or rationale is None:
        err = _schema_error(result.raw_text, result.done_reason, err_msg or "invalid rationale", path="$.rationale")
        return JudgmentResult(verdict=None, parse_error=err, raw_text=result.raw_text, done_reason=result.done_reason)
    return JudgmentResult(
        verdict=ScoreVerdict(score=numeric, min_score=float(min_score), max_score=float(max_score), integer=integer, rationale=rationale),
        parse_error=None,
        raw_text=result.raw_text,
        done_reason=result.done_reason,
    )
