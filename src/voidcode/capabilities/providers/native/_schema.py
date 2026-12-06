"""Provider-specific JSON Schema normalization at the wire export boundary.

Internal tool/argument validation remains Draft 2020-12 in ``sdk/``. Native
provider adapters call these helpers to translate schemas onto each wire's
accepted subset (Google ProtoJSON, Moonshot MFJS, OpenAI Responses, and OpenAI
strict mode) without mutating caller definitions.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class NormalizeSchemaOptions:
    unsupported_fields: Callable[[str], bool]
    coerce_boolean_subschemas: Literal["standard", "permissive"] | None = None
    normalize_field_names: bool = False
    collapse_null_fields: bool = False
    scalarize_type_arrays: bool = False
    strip_nullable_keyword: bool = False
    auto_property_ordering: bool = False
    ensure_object_properties: bool = False
    lift_stripped_to_description: bool = False
    infer_type_for_bare_enum: bool = False
    fold_one_of_into_any_of: bool = False
    drop_non_scalar_enum: bool = False
    string_enums_only: bool = False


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


def _apply_snake_case_renames(obj: dict[str, object]) -> dict[str, object]:
    if not any(key in _SNAKE_TO_CAMEL_RENAMES for key in obj):
        return obj
    out: dict[str, object] = {}
    for key, val in obj.items():
        renamed = _SNAKE_TO_CAMEL_RENAMES.get(key)
        if renamed is not None:
            out[renamed] = val
        elif key not in out:
            out[key] = val
    return out


def _split_type_array_into_any_of(obj: dict[str, object]) -> dict[str, object]:
    raw_type = obj.get("type")
    if not isinstance(raw_type, list) or isinstance(obj.get("anyOf"), list):
        return obj
    types: list[str] = []
    for item in raw_type:
        if isinstance(item, str) and item != "null" and item not in types:
            types.append(item)
    if len(types) < 2:
        return obj
    branches: list[tuple[dict[str, object], frozenset[str]]] = [({"type": item}, TYPE_SPECIFIC_SCHEMA_KEYS.get(item, frozenset())) for item in types]
    out: dict[str, object] = {}
    for key, val in obj.items():
        if key == "type":
            continue
        if key not in ALL_TYPE_SPECIFIC_SCHEMA_KEYS:
            out[key] = val
            continue
        for branch_schema, allowed in branches:
            if key in allowed:
                branch_schema[key] = val
    if "null" in raw_type:
        out["nullable"] = True
    out["anyOf"] = [branch_schema for branch_schema, _allowed in branches]
    return out


def _pre_handle_null_fields(obj: dict[str, object]) -> dict[str, object]:
    if obj.get("type") == "null":
        out = {k: v for k, v in obj.items() if k != "type"}
        out["nullable"] = True
        return out
    variants = obj.get("anyOf")
    if not isinstance(variants, list):
        return obj
    saw_null = False
    kept: list[object] = []
    for entry in variants:
        if isinstance(entry, Mapping) and entry.get("type") == "null":
            saw_null = True
            continue
        kept.append(entry)
    if not saw_null:
        return obj
    out = dict(obj)
    out["nullable"] = True
    if not kept:
        out.pop("anyOf", None)
    elif len(kept) == 1 and isinstance(kept[0], Mapping):
        out.pop("anyOf", None)
        for key, val in kept[0].items():
            key_str = str(key)
            if key_str not in out:
                out[key_str] = val
    else:
        out["anyOf"] = kept
    return out


def _has_unrepresentable_google_enum_constraint(
    value: object,
    *,
    inside_schema_map: bool = False,
    seen: set[int] | None = None,
) -> bool:
    if seen is None:
        seen = set()
    if isinstance(value, list):
        if id(value) in seen:
            return False
        seen.add(id(value))
        return any(_has_unrepresentable_google_enum_constraint(entry, inside_schema_map=False, seen=seen) for entry in value)
    if not isinstance(value, Mapping):
        return False
    if id(value) in seen:
        return False
    seen.add(id(value))
    if inside_schema_map:
        return any(_has_unrepresentable_google_enum_constraint(entry, inside_schema_map=False, seen=seen) for entry in value.values())
    enum_values = value.get("enum")
    if isinstance(enum_values, list) and (not enum_values or any(not isinstance(item, str) for item in enum_values)):
        return True
    if "const" in value and not isinstance(value["const"], str):
        return True
    for key, entry in value.items():
        child_kind = _classify_schema_child(str(key), entry, False)
        if child_kind is not None and _has_unrepresentable_google_enum_constraint(entry, inside_schema_map=(child_kind == "map"), seen=seen):
            return True
    return False


def _push_unique(values: list[object], item: object) -> None:
    if not any(_json_values_equal(existing, item) for existing in values):
        values.append(item)


def _normalize_node(
    value: object,
    options: NormalizeSchemaOptions,
    *,
    inside_schema_map: bool,
    boolean_is_subschema: bool,
    active: set[int],
) -> object:
    if isinstance(value, bool):
        if boolean_is_subschema and options.coerce_boolean_subschemas is not None:
            if options.coerce_boolean_subschemas == "permissive" or value:
                return {}
            return {"not": {}}
        return value
    if isinstance(value, list):
        return [_normalize_node(item, options, inside_schema_map=False, boolean_is_subschema=True, active=active) for item in value]
    if not isinstance(value, Mapping):
        return value
    obj_id = id(value)
    if obj_id in active:
        return {}
    active.add(obj_id)
    try:
        return _normalize_object_node(
            {str(k): v for k, v in value.items()},
            options,
            inside_schema_map=inside_schema_map,
            boolean_is_subschema=boolean_is_subschema,
            active=active,
        )
    finally:
        active.remove(obj_id)


def _copy_schema_keyword(
    result: dict[str, object],
    key: str,
    entry: object,
    spill: list[tuple[str, object]],
    options: NormalizeSchemaOptions,
    *,
    inside_schema_map: bool,
    active: set[int],
) -> None:
    if not inside_schema_map and options.unsupported_fields(key):
        if options.lift_stripped_to_description and key in LIFTABLE_TO_DESCRIPTION_FIELDS:
            spill.append((key, entry))
        return
    if options.strip_nullable_keyword and key == "nullable":
        return
    if options.string_enums_only and not inside_schema_map and key == "not" and _has_unrepresentable_google_enum_constraint(entry):
        return
    child_kind = _classify_schema_child(key, entry, inside_schema_map)
    if child_kind is not None:
        result[key] = _normalize_node(
            entry,
            options,
            inside_schema_map=(child_kind == "map"),
            boolean_is_subschema=(child_kind == "schema"),
            active=active,
        )
    else:
        result[key] = entry


def _post_process_node(schema: dict[str, object], options: NormalizeSchemaOptions, *, boolean_is_subschema: bool) -> dict[str, object]:
    if options.fold_one_of_into_any_of and isinstance(schema.get("oneOf"), list):
        one_of = schema.pop("oneOf")
        assert isinstance(one_of, list)
        existing = schema.get("anyOf")
        merged = list(existing) if isinstance(existing, list) else []
        merged.extend(one_of)
        schema["anyOf"] = merged
    if options.drop_non_scalar_enum and isinstance(schema.get("enum"), list):
        enum_vals = schema["enum"]
        assert isinstance(enum_vals, list)
        if not all(isinstance(v, str | int | float) and type(v) is not bool for v in enum_vals):
            schema.pop("enum", None)
    if options.string_enums_only and boolean_is_subschema and isinstance(schema.get("enum"), list):
        enum_vals = schema["enum"]
        assert isinstance(enum_vals, list)
        if not enum_vals or not all(isinstance(v, str) for v in enum_vals):
            schema.pop("enum", None)
    return schema


def _normalize_object_node(
    raw_obj: dict[str, object],
    options: NormalizeSchemaOptions,
    *,
    inside_schema_map: bool,
    boolean_is_subschema: bool,
    active: set[int],
) -> dict[str, object]:
    obj = _apply_snake_case_renames(raw_obj) if options.normalize_field_names and not inside_schema_map else raw_obj
    if options.scalarize_type_arrays and not inside_schema_map:
        obj = _split_type_array_into_any_of(obj)
    if options.collapse_null_fields and not inside_schema_map:
        obj = _pre_handle_null_fields(obj)

    result: dict[str, object] = {}
    spill: list[tuple[str, object]] = []

    for combiner in _JSON_SCHEMA_COMBINERS:
        variants = obj.get(combiner)
        if not isinstance(variants, list) or not variants:
            continue
        if not all(isinstance(v, Mapping) and "const" in v for v in variants):
            continue
        deduped_enum: list[object] = []
        for variant in variants:
            assert isinstance(variant, Mapping)
            _push_unique(deduped_enum, variant["const"])
        result["enum"] = deduped_enum
        explicit_types = [v["type"] for v in variants if isinstance(v, Mapping) and isinstance(v.get("type"), str)]
        if len(explicit_types) == len(variants) and len(set(explicit_types)) == 1:
            result["type"] = explicit_types[0]
        else:
            inferred = [t for v in deduped_enum if (t := _infer_json_type(v)) is not None]
            unique_inferred = list(dict.fromkeys(inferred))
            if len(unique_inferred) == 1:
                result["type"] = unique_inferred[0]
            else:
                non_null = [t for t in unique_inferred if t != "null"]
                if "null" in unique_inferred and len(non_null) == 1:
                    result["type"] = non_null[0]
                    if not options.strip_nullable_keyword:
                        result["nullable"] = True
        for key, entry in obj.items():
            if key == combiner or key in result:
                continue
            _copy_schema_keyword(result, key, entry, spill, options, inside_schema_map=inside_schema_map, active=active)
        if options.lift_stripped_to_description:
            spill_to_description(result, spill)
        return _post_process_node(result, options, boolean_is_subschema=boolean_is_subschema)

    has_const = False
    const_value: object = None
    for key, entry in obj.items():
        if key == "const":
            if inside_schema_map or not options.unsupported_fields(key):
                has_const = True
                const_value = entry
            elif options.lift_stripped_to_description and key in LIFTABLE_TO_DESCRIPTION_FIELDS:
                spill.append((key, entry))
            continue
        _copy_schema_keyword(result, key, entry, spill, options, inside_schema_map=inside_schema_map, active=active)

    if options.scalarize_type_arrays and isinstance((raw_type_after := result.get("type")), list):
        type_list = [t for t in raw_type_after if isinstance(t, str)]
        non_null_types = [t for t in type_list if t != "null"]
        if "null" in type_list and not options.strip_nullable_keyword:
            result["nullable"] = True
        if non_null_types or type_list:
            chosen = non_null_types[0] if non_null_types else type_list[0]
            result["type"] = chosen
            allowed = TYPE_SPECIFIC_SCHEMA_KEYS.get(chosen, frozenset())
            for foreign in list(result):
                if foreign in ALL_TYPE_SPECIFIC_SCHEMA_KEYS and foreign not in allowed:
                    result.pop(foreign, None)

    if has_const:
        raw_existing_enum = result.get("enum")
        existing_enum = list(raw_existing_enum) if isinstance(raw_existing_enum, list) else []
        _push_unique(existing_enum, const_value)
        result["enum"] = existing_enum
        if not result.get("type"):
            inferred_const_type = _infer_json_type(const_value)
            if inferred_const_type is not None:
                result["type"] = inferred_const_type

    raw_enum_after = result.get("enum")
    if (
        options.infer_type_for_bare_enum
        and not result.get("type")
        and not isinstance(result.get("anyOf"), list)
        and not isinstance(result.get("oneOf"), list)
        and isinstance(raw_enum_after, list)
        and raw_enum_after
    ):
        enum_types = [_infer_json_type(item) for item in raw_enum_after]
        if all(t is not None for t in enum_types) and len(set(enum_types)) == 1:
            result["type"] = enum_types[0]

    raw_props_after = result.get("properties")
    if (
        options.auto_property_ordering
        and result.get("type") == "object"
        and "propertyOrdering" not in result
        and isinstance(raw_props_after, Mapping)
    ):
        prop_keys = [str(k) for k in raw_props_after]
        if len(prop_keys) > 1:
            result["propertyOrdering"] = prop_keys

    if options.ensure_object_properties and result.get("type") == "object" and "properties" not in result:
        result["properties"] = {}

    if options.lift_stripped_to_description:
        spill_to_description(result, spill)
    return _post_process_node(result, options, boolean_is_subschema=boolean_is_subschema)


def normalize_schema(schema: object, options: NormalizeSchemaOptions) -> dict[str, object]:
    upgraded = upgrade_json_schema_to_202012(schema)
    dereferenced = dereference_json_schema(upgraded)
    normalized = _normalize_node(
        dereferenced,
        options,
        inside_schema_map=False,
        boolean_is_subschema=True,
        active=set(),
    )
    return dict(normalized) if isinstance(normalized, Mapping) else {}


def normalize_schema_for_google(schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a JSON Schema for Google Gemini / Vertex ProtoJSON tool declarations."""
    return normalize_schema(
        json_wire_object(schema),
        NormalizeSchemaOptions(
            coerce_boolean_subschemas="standard",
            unsupported_fields=GOOGLE_UNSUPPORTED_FIELDS.__contains__,
            normalize_field_names=True,
            collapse_null_fields=True,
            scalarize_type_arrays=True,
            strip_nullable_keyword=False,
            auto_property_ordering=True,
            ensure_object_properties=True,
            lift_stripped_to_description=True,
            infer_type_for_bare_enum=True,
            drop_non_scalar_enum=False,
            string_enums_only=True,
            fold_one_of_into_any_of=False,
        ),
    )


def normalize_schema_for_moonshot(schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a JSON Schema for Moonshot Flavored JSON Schema (MFJS)."""
    return normalize_schema(
        json_wire_object(schema),
        NormalizeSchemaOptions(
            coerce_boolean_subschemas="permissive",
            unsupported_fields=lambda k: k != "default" and (k in NON_STRUCTURAL_SCHEMA_KEYS or k == "prefixItems"),
            normalize_field_names=False,
            collapse_null_fields=False,
            scalarize_type_arrays=True,
            strip_nullable_keyword=True,
            auto_property_ordering=False,
            ensure_object_properties=False,
            lift_stripped_to_description=True,
            infer_type_for_bare_enum=True,
            drop_non_scalar_enum=True,
            fold_one_of_into_any_of=True,
        ),
    )


def normalize_schema_for_openai_responses(schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a schema for OpenAI Responses without closing open shapes unless strict."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    return _normalize_responses_node(upgraded, inside_schema_map=False, active=set())


def _normalize_responses_node(value: object, *, inside_schema_map: bool, active: set[int]) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    obj_id = id(value)
    if obj_id in active:
        return {}
    active.add(obj_id)
    try:
        out: dict[str, object] = {}
        for key, entry in value.items():
            key_str = str(key)
            if not inside_schema_map and key_str in {"$schema", "nullable"}:
                continue
            if not inside_schema_map and key_str == "oneOf" and isinstance(entry, list):
                existing = out.get("anyOf")
                merged = list(existing) if isinstance(existing, list) else []
                merged.extend(_normalize_responses_entry(item, inside_schema_map=False, active=active) for item in entry)
                out["anyOf"] = merged
                continue
            child_kind = _classify_schema_child(key_str, entry, inside_schema_map)
            if child_kind == "map" and isinstance(entry, Mapping):
                out[key_str] = {str(name): _normalize_responses_entry(sub, inside_schema_map=False, active=active) for name, sub in entry.items()}
            elif child_kind == "schema":
                if isinstance(entry, list):
                    out[key_str] = [_normalize_responses_entry(item, inside_schema_map=False, active=active) for item in entry]
                else:
                    out[key_str] = _normalize_responses_entry(entry, inside_schema_map=False, active=active)
            else:
                out[key_str] = entry
        if not inside_schema_map and value.get("nullable") is True:
            out = {"anyOf": [out, {"type": "null"}]}
        return out
    finally:
        active.remove(obj_id)


def _normalize_responses_entry(value: object, *, inside_schema_map: bool, active: set[int]) -> object:
    if isinstance(value, bool):
        return {} if value else {"not": {}}
    if isinstance(value, Mapping):
        return _normalize_responses_node(value, inside_schema_map=inside_schema_map, active=active)
    return value


def strip_dollar_schema(schema: Mapping[str, object]) -> dict[str, object]:
    """Upgrade Draft-07 hints if needed and drop top-level/nested ``$schema`` annotations."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    return dict(upgraded) if isinstance(upgraded, Mapping) else {}


def _is_bare_open_object(schema: Mapping[str, object]) -> bool:
    if schema.get("type") != "object":
        return False
    if isinstance(schema.get("properties"), Mapping):
        return False
    if schema.get("additionalProperties") is not None:
        return False
    if isinstance(schema.get("$ref"), str) or isinstance(schema.get("not"), Mapping):
        return False
    return not any(isinstance(schema.get(k), list) for k in _COMBINATOR_KEYS)


def _is_unrepresentable_strict_branch(value: object) -> bool:
    return isinstance(value, bool) or (isinstance(value, Mapping) and len(value) == 0)


def _has_unrepresentable_strict_shape(schema: Mapping[str, object], seen: set[int] | None = None) -> bool:
    if seen is None:
        seen = set()
    if id(schema) in seen:
        return False
    seen.add(id(schema))

    pattern_props = schema.get("patternProperties")
    if isinstance(pattern_props, Mapping) and len(pattern_props) > 0:
        return True
    add_props = schema.get("additionalProperties")
    if add_props is True or isinstance(add_props, Mapping):
        return True
    if _is_bare_open_object(schema):
        return True

    props = schema.get("properties")
    if isinstance(props, Mapping):
        for sub in props.values():
            if _is_unrepresentable_strict_branch(sub):
                return True
            if isinstance(sub, Mapping) and _has_unrepresentable_strict_shape(sub, seen):
                return True

    items = schema.get("items")
    if _is_unrepresentable_strict_branch(items):
        return True
    if isinstance(items, Mapping):
        if _has_unrepresentable_strict_shape(items, seen):
            return True
    elif isinstance(items, list):
        for entry in items:
            if _is_unrepresentable_strict_branch(entry) or (isinstance(entry, Mapping) and _has_unrepresentable_strict_shape(entry, seen)):
                return True

    prefix_items = schema.get("prefixItems")
    if isinstance(prefix_items, list):
        for entry in prefix_items:
            if _is_unrepresentable_strict_branch(entry) or (isinstance(entry, Mapping) and _has_unrepresentable_strict_shape(entry, seen)):
                return True

    for key in _COMBINATOR_KEYS:
        variants = schema.get(key)
        if isinstance(variants, list):
            for variant in variants:
                if _is_unrepresentable_strict_branch(variant) or (isinstance(variant, Mapping) and _has_unrepresentable_strict_shape(variant, seen)):
                    return True

    for defs_key in ("$defs", "definitions"):
        defs = schema.get(defs_key)
        if isinstance(defs, Mapping):
            for sub in defs.values():
                if _is_unrepresentable_strict_branch(sub) or (isinstance(sub, Mapping) and _has_unrepresentable_strict_shape(sub, seen)):
                    return True
    return False


def _infer_strict_primitive_type(node: Mapping[str, object]) -> str | None:
    raw_enum = node.get("enum")
    if isinstance(raw_enum, list):
        values = raw_enum
    elif "const" in node:
        values = [node["const"]]
    else:
        return None
    if not values:
        return None
    inferred: str | None = None
    for val in values:
        t = _strict_primitive_type(val)
        if t is None:
            return None
        if inferred is None:
            inferred = t
        elif inferred != t:
            return None
    return inferred


def _narrow_enum_to_type(variant: dict[str, object], variant_type: str) -> bool:
    raw_enum = variant.get("enum")
    if not isinstance(raw_enum, list):
        return True
    matching = [entry for entry in raw_enum if _matches_schema_type(entry, variant_type)]
    if not matching:
        return False
    variant["enum"] = matching
    return True


def _matches_schema_type(value: object, schema_type: str) -> bool:
    if schema_type == "null":
        return value is None
    if schema_type == "boolean":
        return type(value) is bool
    if schema_type == "integer":
        return type(value) is int
    if schema_type == "number":
        return isinstance(value, int | float) and type(value) is not bool
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "object":
        return isinstance(value, Mapping)
    return True


def sanitize_schema_for_strict_mode(
    schema: Mapping[str, object],
    *,
    root: Mapping[str, object] | None = None,
    visiting: set[int] | None = None,
) -> dict[str, object]:
    """Prepare a schema for OpenAI strict mode (`additionalProperties: false`, required all props)."""
    if visiting is None:
        visiting = set()
    if root is None:
        root = schema
    if id(schema) in visiting:
        return {}
    visiting.add(id(schema))
    try:
        raw_ref = schema.get("$ref")
        if isinstance(raw_ref, str) and len(schema) > 1:
            resolved = _resolve_local_ref(raw_ref, root)
            if resolved is not None:
                merged = dict(resolved)
                for k, v in schema.items():
                    if k != "$ref":
                        merged[str(k)] = v
                return sanitize_schema_for_strict_mode(merged, root=root, visiting=visiting)

        all_of = schema.get("allOf")
        if isinstance(all_of, list) and len(all_of) == 1 and isinstance(all_of[0], Mapping):
            merged = {str(k): v for k, v in schema.items() if k != "allOf"}
            merged.update({str(k): v for k, v in all_of[0].items()})
            return sanitize_schema_for_strict_mode(merged, root=root, visiting=visiting)

        type_val = schema.get("type")
        if isinstance(type_val, list):
            type_variants = [entry for entry in type_val if isinstance(entry, str)]
            without_type = {str(k): v for k, v in schema.items() if k != "type"}
            sanitized_base = sanitize_schema_for_strict_mode(without_type, root=root, visiting=visiting)
            if not type_variants:
                return sanitized_base
            description = sanitized_base.get("description")
            variant_base = {k: v for k, v in sanitized_base.items() if k != "description"}
            variants: list[dict[str, object]] = []
            for v_type in type_variants:
                branch = dict(variant_base)
                branch["type"] = v_type
                if v_type != "object":
                    branch.pop("properties", None)
                    branch.pop("required", None)
                    branch.pop("additionalProperties", None)
                if v_type != "array":
                    branch.pop("items", None)
                if not _narrow_enum_to_type(branch, v_type):
                    continue
                variants.append(sanitize_schema_for_strict_mode(branch, root=root, visiting=visiting))
            if not variants:
                return sanitized_base
            if len(variants) == 1:
                sole = variants[0]
                if isinstance(description, str) and "description" not in sole:
                    sole["description"] = description
                return sole
            wrapped: dict[str, object] = {"anyOf": variants}
            if isinstance(description, str):
                wrapped["description"] = description
            return wrapped

        sanitized: dict[str, object] = {}
        for key, value in schema.items():
            key_str = str(key)
            if key_str in NON_STRUCTURAL_SCHEMA_KEYS or key_str in {"type", "const", "nullable", "additionalProperties"}:
                continue
            if key_str == "properties" and isinstance(value, Mapping):
                sanitized["properties"] = {
                    str(name): sanitize_schema_for_strict_mode(sub, root=root, visiting=visiting) if isinstance(sub, Mapping) else sub
                    for name, sub in value.items()
                }
                continue
            if key_str == "items":
                if isinstance(value, Mapping):
                    sanitized["items"] = sanitize_schema_for_strict_mode(value, root=root, visiting=visiting)
                elif isinstance(value, list):
                    sanitized["items"] = [
                        sanitize_schema_for_strict_mode(entry, root=root, visiting=visiting) if isinstance(entry, Mapping) else entry
                        for entry in value
                    ]
                else:
                    sanitized["items"] = value
                continue
            if key_str == "prefixItems" and isinstance(value, list):
                sanitized["prefixItems"] = [
                    sanitize_schema_for_strict_mode(entry, root=root, visiting=visiting) if isinstance(entry, Mapping) else entry for entry in value
                ]
                continue
            if key_str in _COMBINATOR_KEYS and isinstance(value, list):
                sanitized[key_str] = [
                    sanitize_schema_for_strict_mode(entry, root=root, visiting=visiting) if isinstance(entry, Mapping) else entry for entry in value
                ]
                continue
            if key_str in {"$defs", "definitions"} and isinstance(value, Mapping):
                sanitized[key_str] = {
                    str(name): sanitize_schema_for_strict_mode(sub, root=root, visiting=visiting) if isinstance(sub, Mapping) else sub
                    for name, sub in value.items()
                }
                continue
            if key_str == "description" and isinstance(value, str) and "default" in schema:
                default_val = schema["default"]
                formatted = default_val if isinstance(default_val, str) else json.dumps(default_val, ensure_ascii=False)
                sanitized["description"] = value if "(default:" in value else f"{value} (default: {formatted})"
                continue
            sanitized[key_str] = value

        if "const" in schema:
            const_val = schema["const"]
            raw_sanitized_enum = sanitized.get("enum")
            existing_enum = list(raw_sanitized_enum) if isinstance(raw_sanitized_enum, list) else []
            _push_unique(existing_enum, const_val)
            sanitized["enum"] = existing_enum

        if isinstance(type_val, str):
            sanitized["type"] = type_val
        if "type" not in sanitized and isinstance(sanitized.get("properties"), Mapping):
            sanitized["type"] = "object"
        if "type" not in sanitized and ("items" in sanitized or "prefixItems" in sanitized):
            sanitized["type"] = "array"
        if "type" not in sanitized:
            inferred = _infer_strict_primitive_type(sanitized)
            if inferred is not None:
                sanitized["type"] = inferred

        if schema.get("nullable") is True:
            description = sanitized.pop("description", None)
            wrapper: dict[str, object] = {"anyOf": [sanitized, {"type": "null"}]}
            if isinstance(description, str):
                wrapper["description"] = description
            return wrapper
        return sanitized
    finally:
        visiting.remove(id(schema))


def _is_pure_any_of(value: object) -> bool:
    return isinstance(value, Mapping) and isinstance(value.get("anyOf"), list) and all(k in {"anyOf", "description"} for k in value)


def enforce_strict_schema(schema: Mapping[str, object], *, active: set[int] | None = None) -> dict[str, object]:
    """Enforce OpenAI strict mode invariants; raise ValueError if non-representable."""
    if active is None:
        active = set()
    if id(schema) in active:
        raise ValueError("Schema contains a circular object graph; cannot enforce strict mode")
    active.add(id(schema))
    try:
        result = {str(k): v for k, v in schema.items()}
        if result.get("type") == "object":
            result["additionalProperties"] = False
            raw_props = result.get("properties")
            props = raw_props if isinstance(raw_props, Mapping) else {}
            raw_req = result.get("required")
            original_required = {item for item in raw_req if isinstance(item, str)} if isinstance(raw_req, list) else set()
            strict_props: dict[str, object] = {}
            for key, value in props.items():
                key_str = str(key)
                processed: object = enforce_strict_schema(value, active=active) if isinstance(value, Mapping) else value
                if key_str not in original_required:
                    if (
                        isinstance(processed, Mapping)
                        and isinstance((existing_any_of := processed.get("anyOf")), list)
                        and any(isinstance(v, Mapping) and v.get("type") == "null" for v in existing_any_of)
                    ):
                        strict_props[key_str] = processed
                    elif _is_pure_any_of(processed):
                        assert isinstance(processed, Mapping)
                        branches = processed["anyOf"]
                        assert isinstance(branches, list)
                        strict_props[key_str] = {**{str(k): v for k, v in processed.items()}, "anyOf": [*branches, {"type": "null"}]}
                    elif isinstance(processed, Mapping) and isinstance(processed.get("description"), str):
                        description = processed["description"]
                        without_desc = {str(k): v for k, v in processed.items() if k != "description"}
                        strict_props[key_str] = {"anyOf": [without_desc, {"type": "null"}], "description": description}
                    else:
                        strict_props[key_str] = {"anyOf": [processed, {"type": "null"}]}
                else:
                    strict_props[key_str] = processed
            result["properties"] = strict_props
            result["required"] = list(strict_props.keys())

        items = result.get("items")
        if isinstance(items, Mapping):
            result["items"] = enforce_strict_schema(items, active=active)
        elif isinstance(items, list):
            result["items"] = [enforce_strict_schema(e, active=active) if isinstance(e, Mapping) else e for e in items]

        raw_prefix = result.get("prefixItems")
        if isinstance(raw_prefix, list):
            result["prefixItems"] = [enforce_strict_schema(e, active=active) if isinstance(e, Mapping) else e for e in raw_prefix]

        for key in _COMBINATOR_KEYS:
            raw_comb = result.get(key)
            if isinstance(raw_comb, list):
                result[key] = [enforce_strict_schema(e, active=active) if isinstance(e, Mapping) else e for e in raw_comb]

        raw_any_of = result.get("anyOf")
        if isinstance(raw_any_of, list) and any(_is_pure_any_of(branch) for branch in raw_any_of):
            flattened: list[object] = []
            for branch in raw_any_of:
                if not _is_pure_any_of(branch):
                    flattened.append(branch)
                    continue
                assert isinstance(branch, Mapping)
                inner = branch["anyOf"]
                assert isinstance(inner, list)
                flattened.extend(inner)
                if isinstance(branch.get("description"), str) and "description" not in result:
                    result["description"] = branch["description"]
            result["anyOf"] = flattened

        for defs_key in ("$defs", "definitions"):
            defs = result.get(defs_key)
            if isinstance(defs, Mapping):
                result[defs_key] = {
                    str(name): enforce_strict_schema(sub, active=active) if isinstance(sub, Mapping) else sub for name, sub in defs.items()
                }

        if "type" not in result:
            inferred = _infer_strict_primitive_type(result)
            if inferred is not None:
                result["type"] = inferred

        if (
            "type" not in result
            and "$ref" not in result
            and not any(isinstance(result.get(k), list) for k in _COMBINATOR_KEYS)
            and not isinstance(result.get("not"), Mapping)
        ):
            raise ValueError("Schema node has no type, combinator, or $ref; cannot enforce strict mode")
        return result
    finally:
        active.remove(id(schema))


def try_enforce_strict_schema(schema: Mapping[str, object]) -> tuple[dict[str, object], bool]:
    """Attempt OpenAI strict mode adaptation; fall back cleanly to upgraded non-strict schema."""
    upgraded_obj = upgrade_json_schema_to_202012(json_wire_object(schema))
    upgraded = dict(upgraded_obj) if isinstance(upgraded_obj, Mapping) else {}
    if _has_unrepresentable_strict_shape(upgraded):
        return upgraded, False
    try:
        sanitized = sanitize_schema_for_strict_mode(upgraded)
        return enforce_strict_schema(sanitized), True
    except ValueError:
        return upgraded, False


def adapt_schema_for_strict(schema: Mapping[str, object], *, strict: bool) -> tuple[dict[str, object], bool]:
    """Upgrade schema and conditionally enforce OpenAI strict mode."""
    upgraded = strip_dollar_schema(schema)
    if not strict:
        return upgraded, False
    return try_enforce_strict_schema(upgraded)


__all__ = [
    "adapt_schema_for_strict",
    "dereference_json_schema",
    "enforce_strict_schema",
    "normalize_schema_for_google",
    "normalize_schema_for_moonshot",
    "normalize_schema_for_openai_responses",
    "sanitize_schema_for_strict_mode",
    "spill_to_description",
    "strip_dollar_schema",
    "try_enforce_strict_schema",
    "upgrade_json_schema_to_202012",
]
