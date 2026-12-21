"""Consumer-side tool-body schema discovery and validation."""

from __future__ import annotations

import urllib.request

import pytest
from referencing.exceptions import Unresolvable

from voidcode.sdk.result_schema import ToolBodyValidationError, schema_validator, try_validate_tool_body, validate_tool_body
from voidcode.sdk.tools import (
    EmptyOutput,
    OpaqueToolBody,
    ToolBody,
    ToolDefinition,
    ToolFailure,
    ToolSuccess,
)

_SCHEMA = {
    "type": "object",
    "required": ["path", "line"],
    "properties": {"path": {"type": "string"}, "line": {"type": "integer", "minimum": 1}},
    "additionalProperties": False,
}


def _definition(schema: dict[str, object] | None) -> ToolDefinition:
    return ToolDefinition(name="finder", description="find things", output_schema=schema)


def _success(body: OpaqueToolBody | None) -> ToolSuccess[OpaqueToolBody]:
    return ToolSuccess(tool_name="finder", output=EmptyOutput(), body=body)


def test_undeclared_schema_is_none_not_valid() -> None:
    # None means "no contract declared": try_validate returns None (unvalidated),
    # never a fabricated success.
    assert _definition(None).output_schema is None
    assert try_validate_tool_body(_definition(None), _success(OpaqueToolBody({"anything": 1}))) is None


def test_validate_accepts_good_body() -> None:
    validated = validate_tool_body(_SCHEMA, _success(OpaqueToolBody({"path": "a.py", "line": 3})))
    assert validated == {"path": "a.py", "line": 3}


def test_validate_rejects_bad_body_with_location() -> None:
    with pytest.raises(ToolBodyValidationError) as caught:
        validate_tool_body(_SCHEMA, _success(OpaqueToolBody({"path": "a.py", "line": 0})))
    assert caught.value.tool_name == "finder"
    assert caught.value.path == "$.line"
    assert caught.value.message
    assert "finder" in str(caught.value)


def test_validate_rejects_missing_body() -> None:
    with pytest.raises(ToolBodyValidationError, match="requires a body"):
        validate_tool_body(_SCHEMA, _success(None))


def test_validate_rejects_failure_results() -> None:
    failure = ToolFailure(tool_name="finder", error="boom", body=OpaqueToolBody({"path": "a.py", "line": 1}))
    with pytest.raises(ToolBodyValidationError, match="failure results"):
        validate_tool_body(_SCHEMA, failure)


def test_validate_rejects_non_json_body() -> None:
    class _Bad(ToolBody):
        def as_payload(self) -> dict[str, object]:
            return {"path": object()}  # type: ignore[dict-item]

    with pytest.raises(ToolBodyValidationError, match="not JSON"):
        validate_tool_body(_SCHEMA, ToolSuccess(tool_name="finder", output=EmptyOutput(), body=_Bad()))


def test_try_validate_none_only_when_undeclared() -> None:
    good = _success(OpaqueToolBody({"path": "a.py", "line": 3}))
    assert try_validate_tool_body(_definition(None), good) is None
    assert try_validate_tool_body(_definition(dict(_SCHEMA)), good) == {"path": "a.py", "line": 3}
    bad = _success(OpaqueToolBody({"path": "a.py"}))
    with pytest.raises(ToolBodyValidationError):
        try_validate_tool_body(_definition(dict(_SCHEMA)), bad)


def test_schema_refs_resolve_locally_without_remote_retrieval(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        pytest.fail("schema validation must stay offline")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    local = schema_validator({"$defs": {"count": {"type": "integer"}}, "$ref": "#/$defs/count"})
    assert local.is_valid(7)
    assert not local.is_valid("7")
    with pytest.raises(Unresolvable):
        schema_validator({"$ref": "https://example.invalid/schema"}).validate({})
