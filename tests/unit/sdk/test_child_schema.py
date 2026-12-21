"""Consumer-side child delivery schemas: declaration, hint, and validation."""

from __future__ import annotations

import pytest

from voidcode.sdk.child_schema import DELIVERY_SENTENCE, compose_child_prompt
from voidcode.sdk.result_schema import canonical_result_schema, parse_structured_output
from voidcode.sdk.services import StructuredQueryParseError

_SCHEMA = {
    "type": "object",
    "required": ["files", "ok"],
    "properties": {"files": {"type": "array", "items": {"type": "string"}}, "ok": {"type": "boolean"}},
    "additionalProperties": False,
}


def test_canonical_schema_returns_owned_wire_dict() -> None:
    canonical = canonical_result_schema(dict(_SCHEMA))
    assert canonical == _SCHEMA
    assert type(canonical) is dict


def test_non_json_declaration_is_refused() -> None:
    with pytest.raises(ValueError, match="result_schema must be a JSON object"):
        canonical_result_schema({"files": object()})


def test_invalid_json_schema_is_refused() -> None:
    with pytest.raises(ValueError, match="not a valid JSON schema"):
        canonical_result_schema({"type": "nonsense"})


def test_undeclared_hint_leaves_prompt_unchanged() -> None:
    assert compose_child_prompt("do the thing", None) == "do the thing"


def test_declared_hint_appends_fixed_sentence_and_schema() -> None:
    composed = compose_child_prompt("do the thing", dict(_SCHEMA))
    assert composed.startswith("do the thing\n\n" + DELIVERY_SENTENCE + "\n")
    assert '"files"' in composed and '"ok"' in composed


def test_valid_delivery_returns_owned_data_only() -> None:
    result = parse_structured_output(_SCHEMA, '{"files": ["a"], "ok": true}', source="child output")
    assert result == {"files": ["a"], "ok": True}


@pytest.mark.parametrize(
    "text",
    [
        "   ",
        "I cannot answer that.",
        '```json\n{"files": [], "ok": true}\n```',
        '{"x": NaN}',
        '{"x": Infinity}',
        '{"x": -1e999}',
        '{"x": 1} {}',
    ],
)
def test_invalid_json_is_not_repaired(text: str) -> None:
    error = parse_structured_output({}, text, source="child output")
    assert isinstance(error, StructuredQueryParseError)
    assert error.kind == "invalid_json" and error.path is None
    assert error.message.startswith("child output")


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ('["files"]', None),
        ('{"files": []}', "$"),
        ('{"files": [42], "ok": true}', "$.files[0]"),
    ],
)
def test_schema_violation_reports_location(text: str, path: str | None) -> None:
    error = parse_structured_output(_SCHEMA, text, source="child output")
    assert isinstance(error, StructuredQueryParseError)
    assert error.kind == "schema_violation" and error.path == path and error.message
