"""Validation of declared JSON schemas, structured replies and tool results."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Literal

import jsonschema
from jsonschema.protocols import Validator
from jsonschema.validators import SPECIFICATIONS
from referencing import Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from ._schema_cache import check_draft202012_schema
from .json_values import canonical_json_size, json_wire_object, json_wire_value, own_json_object
from .services.model_query import StructuredQueryParseError
from .tools import ToolFailure

if TYPE_CHECKING:
    from .tools import ToolDefinition, ToolResult


def schema_validator(schema: dict[str, object]) -> Validator:
    """Resolve local references and bundled specifications without fetching remote schemas."""
    return jsonschema.Draft202012Validator(schema, registry=SPECIFICATIONS)


def canonical_result_schema(schema: Mapping[str, object]) -> dict[str, object]:
    """Check a dynamic result schema before dispatch and retain an owned JSON copy."""
    if not isinstance(schema, Mapping):
        raise ValueError("result_schema must be an object")
    try:
        wire = json_wire_object(own_json_object(schema))
    except ValueError as exc:
        raise ValueError(f"result_schema must be a JSON object: {exc}") from exc
    try:
        check_draft202012_schema(wire)
    except jsonschema.exceptions.SchemaError as exc:
        raise ValueError(f"result_schema is not a valid JSON schema: {exc.message}") from exc
    # Only walk actual subschemas (not annotations or instance data). The
    # same offline registry and base-URI rules are used for validation.
    root = Resource.from_contents(wire, default_specification=DRAFT202012)
    pending = [(root, SPECIFICATIONS.resolver_with_root(root))]
    visited: set[int] = set()
    while pending:
        resource, resolver = pending.pop()
        current = resource.contents
        if not isinstance(current, dict) or id(current) in visited:
            continue
        visited.add(id(current))
        for keyword in ("$ref", "$dynamicRef"):
            if isinstance(ref := current.get(keyword), str):
                try:
                    target = resolver.lookup(ref)
                except Unresolvable as exc:
                    raise ValueError(f"result_schema contains an unresolved {keyword}: {ref}") from exc
                if not isinstance(target.contents, (dict, bool)):
                    raise ValueError(f"result_schema {keyword} does not reference a schema: {ref}")
                if isinstance(target.contents, dict):
                    try:
                        check_draft202012_schema(target.contents)
                    except jsonschema.exceptions.SchemaError as exc:
                        raise ValueError(f"result_schema {keyword} refers to an invalid schema: {ref}") from exc
                pending.append((Resource.from_contents(target.contents, default_specification=DRAFT202012), target.resolver))
        pending.extend((child, resolver.in_subresource(child)) for child in resource.subresources())
    return wire


TERMINAL_SCHEMA_MAX_BYTES = 64 * 1024
STRUCTURED_JSON_MAX_DEPTH = 64


def _within_structured_json_depth(value: object) -> bool:
    """Iterate one branch at a time, bounding both nested and cyclic input."""
    pending: list[Iterator[object]] = [iter((value,))]
    while pending:
        try:
            item = next(pending[-1])
        except StopIteration:
            pending.pop()
            continue
        if len(pending) > STRUCTURED_JSON_MAX_DEPTH:
            return False
        if isinstance(item, Mapping):
            pending.append(iter(item.values()))
        elif isinstance(item, (list, tuple)):
            pending.append(iter(item))
    return True


def canonical_terminal_schema(schema: Mapping[str, object]) -> dict[str, object]:
    """Bound a run's schema before admission, then use the shared strict validator."""
    if not isinstance(schema, Mapping):
        raise ValueError("output_schema must be a JSON object")
    if not _within_structured_json_depth(schema):
        raise ValueError("output_schema exceeds the nesting limit")
    try:
        if canonical_json_size(schema) > TERMINAL_SCHEMA_MAX_BYTES:
            raise ValueError("output_schema exceeds the 64 KiB limit")
    except (TypeError, RecursionError) as exc:
        raise ValueError("output_schema must be a bounded JSON object") from exc
    return canonical_result_schema(schema)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate object member")
        out[key] = value
    return out


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("JSON values must contain finite numbers")
    return value


def parse_structured_json_object(
    text: str,
    *,
    source: Literal["model reply", "child output", "output schema"],
) -> dict[str, object] | StructuredQueryParseError:
    """Decode one bounded JSON object using the shared strict wire rules."""
    if not text.strip():
        return StructuredQueryParseError(kind="invalid_json", message=f"{source} is empty")
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_object, parse_float=_finite_float, parse_constant=_finite_float)
    except (ValueError, RecursionError) as exc:
        reason = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        return StructuredQueryParseError(kind="invalid_json", message=f"{source} is not JSON: {reason}")
    if not _within_structured_json_depth(parsed):
        return StructuredQueryParseError(
            kind="invalid_json", message=f"{source} exceeds the structured JSON nesting limit of {STRUCTURED_JSON_MAX_DEPTH}"
        )
    # json.loads accepts escaped lone surrogates, but the decoded strings
    # (including object keys) are not UTF-8 encodable and cannot be committed.
    # Reject them before schema validation or a durable output write.
    try:
        canonical_json_size(parsed)
    except UnicodeEncodeError:
        return StructuredQueryParseError(kind="invalid_json", message=f"{source} contains an invalid Unicode scalar")
    except RecursionError:
        return StructuredQueryParseError(kind="invalid_json", message=f"{source} exceeds JSON nesting depth")
    if not isinstance(parsed, dict):
        return StructuredQueryParseError(kind="schema_violation", message="top-level JSON value must be an object")
    return parsed


def parse_structured_output(
    schema: Mapping[str, object],
    text: str,
    *,
    source: Literal["model reply", "child output"],
) -> dict[str, object] | StructuredQueryParseError:
    """Accept exactly one JSON object matching the declared schema."""
    parsed = parse_structured_json_object(text, source=source)
    if isinstance(parsed, StructuredQueryParseError):
        return parsed
    try:
        schema_validator(json_wire_object(schema)).validate(parsed)
    except jsonschema.ValidationError as exc:
        return StructuredQueryParseError(kind="schema_violation", message=exc.message, path=exc.json_path)
    except RecursionError:
        return StructuredQueryParseError(kind="schema_violation", message="schema validation exceeded recursion depth")
    return parsed


class ToolBodyValidationError(ValueError):
    """A peer's success body violated its tool's declared output schema."""

    def __init__(self, tool_name: str, path: str | None, message: str) -> None:
        self.tool_name = tool_name
        self.path = path
        self.message = message
        super().__init__(f"tool {tool_name} body failed validation at {path or '$'}: {message}")


def validate_json_against_schema(schema: Mapping[str, object], payload: object) -> None:
    """Raise jsonschema.ValidationError unless the payload satisfies the schema.

    Each side is wired exactly once; thin per-consumer wrappers map the error.
    """
    schema_validator(json_wire_object(schema)).validate(json_wire_value(payload))


def validate_tool_body(schema: Mapping[str, object], result: ToolResult) -> dict[str, object]:
    """Validate a success result's body against an explicit schema.

    Returns the owned wire dict on success. Raises
    ``ToolBodyValidationError`` when the result is a failure, the body is
    missing, or the body violates the schema. No coercion, no default filling,
    no partial success.
    """
    if isinstance(result, ToolFailure):
        raise ToolBodyValidationError(result.tool_name, None, "failure results carry no validatable success body")
    body = result.body
    if body is None:
        raise ToolBodyValidationError(result.tool_name, None, "declared output schema requires a body, but the result has none")
    try:
        owned = own_json_object(body.as_payload())
    except ValueError as exc:
        raise ToolBodyValidationError(result.tool_name, None, f"body is not JSON: {exc}") from exc
    try:
        validate_json_against_schema(schema, owned)
    except jsonschema.ValidationError as exc:
        raise ToolBodyValidationError(result.tool_name, exc.json_path, exc.message) from exc
    return dict(owned)


def try_validate_tool_body(definition: ToolDefinition, result: ToolResult) -> dict[str, object] | None:
    """Validate against a definition's declared schema, or ``None`` if undeclared.

    ``None`` means only "this tool declares no contract". A declared contract
    that fails still raises ``ToolBodyValidationError`` — never ``None``.
    """
    schema = definition.output_schema
    if schema is None:
        return None
    return validate_tool_body(schema, result)
