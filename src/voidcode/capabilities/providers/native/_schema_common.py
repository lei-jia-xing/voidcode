"""Shared JSON Schema tables, Draft-07 -> 2020-12 upgrades, and local ``$ref`` dereferencing."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Literal

from voidcode.sdk.json_values import json_wire_object

#: Fields Google Generative AI / ProtoJSON Schema rejects outright.
GOOGLE_UNSUPPORTED_FIELDS: frozenset[str] = frozenset(
    {
        "$schema",
        "$id",
        "$anchor",
        "$ref",
        "$defs",
        "$dynamicRef",
        "$dynamicAnchor",
        "$comment",
        "examples",
        "prefixItems",
        "unevaluatedProperties",
        "unevaluatedItems",
        "patternProperties",
        "additionalProperties",
        "propertyNames",
        "minItems",
        "maxItems",
        "uniqueItems",
        "contains",
        "minContains",
        "maxContains",
        "additionalItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "pattern",
        "format",
        "contentEncoding",
        "contentMediaType",
        "contentSchema",
        "dependencies",
        "dependentSchemas",
        "dependentRequired",
        "x-mcp-header",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)

#: Human-meaningful validation/annotation keywords lifted into ``description`` when stripped.
LIFTABLE_TO_DESCRIPTION_FIELDS: frozenset[str] = frozenset(
    {
        "pattern",
        "format",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "default",
        "examples",
    }
)

#: Non-structural keywords stripped during OpenAI strict mode (and Moonshot minus ``default``).
NON_STRUCTURAL_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "format",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "uniqueItems",
        "multipleOf",
        "$schema",
        "examples",
        "default",
        "title",
        "$comment",
        "if",
        "then",
        "else",
        "not",
        "unevaluatedProperties",
        "unevaluatedItems",
        "patternProperties",
        "propertyNames",
        "contains",
        "minContains",
        "maxContains",
        "dependentRequired",
        "dependentSchemas",
        "contentEncoding",
        "contentMediaType",
        "contentSchema",
        "deprecated",
        "readOnly",
        "writeOnly",
        "minProperties",
        "maxProperties",
        "$dynamicRef",
        "$dynamicAnchor",
    }
)

TYPE_SPECIFIC_SCHEMA_KEYS: dict[str, frozenset[str]] = {
    "array": frozenset(
        {
            "items",
            "prefixItems",
            "contains",
            "minContains",
            "maxContains",
            "minItems",
            "maxItems",
            "uniqueItems",
            "unevaluatedItems",
        }
    ),
    "object": frozenset(
        {
            "properties",
            "required",
            "additionalProperties",
            "patternProperties",
            "propertyNames",
            "minProperties",
            "maxProperties",
            "dependentRequired",
            "dependentSchemas",
            "unevaluatedProperties",
        }
    ),
    "string": frozenset(
        {
            "minLength",
            "maxLength",
            "pattern",
            "format",
            "contentEncoding",
            "contentMediaType",
        }
    ),
    "number": frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}),
    "integer": frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}),
    "boolean": frozenset(),
    "null": frozenset(),
}

ALL_TYPE_SPECIFIC_SCHEMA_KEYS: frozenset[str] = frozenset().union(*TYPE_SPECIFIC_SCHEMA_KEYS.values())

_COMBINATOR_KEYS: tuple[str, ...] = ("anyOf", "allOf", "oneOf")
_JSON_SCHEMA_COMBINERS: tuple[str, ...] = ("anyOf", "oneOf")

_SNAKE_TO_CAMEL_RENAMES: dict[str, str] = {
    "additional_properties": "additionalProperties",
    "any_of": "anyOf",
    "prefix_items": "prefixItems",
    "property_ordering": "propertyOrdering",
}

_SUBSCHEMA_VALUE_KEYS: frozenset[str] = frozenset(
    {
        "items",
        "additionalItems",
        "unevaluatedItems",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "contentSchema",
    }
)
_BOOLEAN_OR_SCHEMA_VALUE_KEYS: frozenset[str] = frozenset({"additionalProperties", "unevaluatedProperties"})
_SUBSCHEMA_ARRAY_KEYS: frozenset[str] = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SUBSCHEMA_MAP_KEYS: frozenset[str] = frozenset(
    {
        "properties",
        "patternProperties",
        "dependencies",
        "dependentSchemas",
        "$defs",
        "definitions",
    }
)
_DRAFT07_MAP_KEYS: frozenset[str] = frozenset({"properties", "patternProperties", "dependentSchemas"})
_NON_SCHEMA_VALUE_KEYS: frozenset[str] = frozenset({"const", "default", "enum", "example", "examples", "required", "dependentRequired", "type"})


def _json_values_equal(left: object, right: object) -> bool:
    """Deep JSON equality treating bools strictly distinct from ints."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, list) or isinstance(right, list):
        return (
            isinstance(left, list)
            and isinstance(right, list)
            and len(left) == len(right)
            and all(_json_values_equal(a, b) for a, b in zip(left, right, strict=True))
        )
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        if not isinstance(left, Mapping) or not isinstance(right, Mapping) or len(left) != len(right):
            return False
        return all(k in right and _json_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return left == right


def _infer_json_type(value: object) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return None


def _strict_primitive_type(value: object) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


def _parse_local_ref(ref: object) -> tuple[str, ...] | None:
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    raw_segments = ref[2:].split("/")
    segments: list[str] = []
    for segment in raw_segments:
        if "%" in segment:
            from urllib.parse import unquote

            segment = unquote(segment)
        segments.append(segment.replace("~1", "/").replace("~0", "~"))
    return tuple(segments)


def _format_local_ref(segments: Sequence[str]) -> str:
    return "#/" + "/".join(seg.replace("~", "~0").replace("/", "~1") for seg in segments)


def _rewrite_draft07_ref(ref: str) -> str:
    pointer = _parse_local_ref(ref)
    if pointer and pointer[0] == "definitions":
        return _format_local_ref(("$defs", *pointer[1:]))
    return ref


def upgrade_json_schema_to_202012(value: object) -> object:
    """Normalize Draft-07 conventions into Draft 2020-12 without mutating input."""
    if not isinstance(value, Mapping):
        return value
    return _upgrade_node(value, set())


def _upgrade_node(value: object, active: set[int]) -> object:
    if isinstance(value, list):
        return [_upgrade_node(item, active) for item in value]
    if not isinstance(value, Mapping):
        return value
    obj_id = id(value)
    if obj_id in active:
        return {}
    active.add(obj_id)
    try:
        out: dict[str, object] = {}
        for key, entry in value.items():
            key_str = str(key)
            if key_str == "$schema":
                continue
            if key_str == "$ref" and isinstance(entry, str):
                out["$ref"] = _rewrite_draft07_ref(entry)
                continue
            if key_str == "definitions" and isinstance(entry, Mapping):
                defs = out.setdefault("$defs", {})
                if isinstance(defs, dict):
                    for name, def_schema in entry.items():
                        defs[str(name)] = _upgrade_node(def_schema, active)
                continue
            if key_str == "$defs" and isinstance(entry, Mapping):
                defs = out.setdefault("$defs", {})
                if isinstance(defs, dict):
                    for name, def_schema in entry.items():
                        defs[str(name)] = _upgrade_node(def_schema, active)
                continue
            if key_str == "dependencies" and isinstance(entry, Mapping):
                dep_req = out.setdefault("dependentRequired", {})
                dep_schemas = out.setdefault("dependentSchemas", {})
                for prop, dep_val in entry.items():
                    if isinstance(dep_val, list) and isinstance(dep_req, dict):
                        dep_req[str(prop)] = list(dep_val)
                    elif isinstance(dep_schemas, dict):
                        dep_schemas[str(prop)] = _upgrade_node(dep_val, active)
                continue
            if key_str == "items" and isinstance(entry, list):
                out["prefixItems"] = [_upgrade_node(item, active) for item in entry]
                continue
            if key_str == "additionalItems":
                out["items"] = _upgrade_node(entry, active)
                continue
            if key_str in _NON_SCHEMA_VALUE_KEYS:
                out[key_str] = list(entry) if isinstance(entry, list) else entry
                continue
            if key_str in _DRAFT07_MAP_KEYS and isinstance(entry, Mapping):
                out[key_str] = {str(name): _upgrade_node(sub, active) for name, sub in entry.items()}
                continue
            if key_str in _SUBSCHEMA_ARRAY_KEYS and isinstance(entry, list):
                out[key_str] = [_upgrade_node(item, active) for item in entry]
                continue
            if key_str in _SUBSCHEMA_VALUE_KEYS or key_str in _BOOLEAN_OR_SCHEMA_VALUE_KEYS:
                out[key_str] = _upgrade_node(entry, active)
                continue
            out[key_str] = entry
        return out
    finally:
        active.remove(obj_id)


def _resolve_local_ref(ref: str, root: Mapping[str, object]) -> Mapping[str, object] | None:
    pointer = _parse_local_ref(ref)
    if pointer is None or not pointer:
        return None
    cursor: object = root
    for segment in pointer:
        if not isinstance(cursor, Mapping) or segment not in cursor:
            return None
        cursor = cursor[segment]
    return cursor if isinstance(cursor, Mapping) else None


def dereference_json_schema(schema: object) -> object:
    """Inline local ``#/$defs/...`` and ``#/definitions/...`` references and strip root defs."""
    if not isinstance(schema, Mapping):
        return schema
    resolved = _dereference_node(schema, schema, set())
    if isinstance(resolved, dict):
        resolved.pop("$defs", None)
        resolved.pop("definitions", None)
    return resolved


def _dereference_node(node: object, root: Mapping[str, object], visiting: set[str]) -> object:
    if isinstance(node, list):
        return [_dereference_node(item, root, visiting) for item in node]
    if not isinstance(node, Mapping):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str):
        if ref in visiting:
            return {}
        target = _resolve_local_ref(ref, root)
        if target is None:
            return dict(node)
        visiting.add(ref)
        try:
            inlined = _dereference_node(target, root, visiting)
        finally:
            visiting.remove(ref)
        if not isinstance(inlined, dict):
            return inlined
        merged = dict(inlined)
        for key, entry in node.items():
            key_str = str(key)
            if key_str in {"$ref", "$defs", "definitions"}:
                continue
            merged[key_str] = _dereference_keyword(key_str, entry, root, visiting)
        return merged

    out: dict[str, object] = {}
    for key, entry in node.items():
        key_str = str(key)
        if key_str in {"$defs", "definitions"}:
            continue
        out[key_str] = _dereference_keyword(key_str, entry, root, visiting)
    return out


def _dereference_keyword(key: str, value: object, root: Mapping[str, object], visiting: set[str]) -> object:
    if key in _SUBSCHEMA_MAP_KEYS and isinstance(value, Mapping):
        return {str(name): _dereference_node(sub, root, visiting) for name, sub in value.items()}
    if (key in _SUBSCHEMA_ARRAY_KEYS or key == "items") and isinstance(value, list):
        return [_dereference_node(item, root, visiting) for item in value]
    if key in _SUBSCHEMA_VALUE_KEYS or (key in _BOOLEAN_OR_SCHEMA_VALUE_KEYS and isinstance(value, Mapping)):
        return _dereference_node(value, root, visiting)
    return value


def spill_to_description(
    node: dict[str, object],
    entries: Sequence[tuple[str, object]],
    *,
    fmt: Literal["spill", "paren"] = "spill",
) -> None:
    """Append stripped JSON Schema constraint hints to ``node['description']``."""
    kept = [(k, v) for k, v in entries if v is not None]
    if not kept:
        return
    existing = node.get("description")
    base = existing if isinstance(existing, str) else ""
    if fmt == "paren":
        suffix = "".join(f" ({key}: {val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)})" for key, val in kept)
        node["description"] = f"{base}{suffix}"
        return
    formatted = "{" + ", ".join(f"{key}: {json.dumps(val, ensure_ascii=False)}" for key, val in kept) + "}"
    node["description"] = f"{base}\n\n{formatted}" if base else formatted


def _classify_schema_child(key: str, value: object, inside_schema_map: bool) -> Literal["schema", "map"] | None:
    if inside_schema_map:
        return "schema"
    normalized_key = _SNAKE_TO_CAMEL_RENAMES.get(key, key)
    if normalized_key in _SUBSCHEMA_MAP_KEYS:
        return "map"
    if normalized_key in _SUBSCHEMA_VALUE_KEYS or normalized_key in _SUBSCHEMA_ARRAY_KEYS:
        return "schema"
    if normalized_key in _BOOLEAN_OR_SCHEMA_VALUE_KEYS and isinstance(value, Mapping):
        return "schema"
    return None


def _push_unique(values: list[object], item: object) -> None:
    if not any(_json_values_equal(existing, item) for existing in values):
        values.append(item)


def strip_dollar_schema(schema: Mapping[str, object]) -> dict[str, object]:
    """Upgrade Draft-07 hints if needed and drop top-level/nested ``$schema`` annotations."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    return dict(upgraded) if isinstance(upgraded, Mapping) else {}
