"""OpenAI strict JSON Schema sanitizer and invariant enforcement."""

from __future__ import annotations

import json
from collections.abc import Mapping

from voidcode.sdk.json_values import json_wire_object

from ._schema_common import (
    _COMBINATOR_KEYS,
    NON_STRUCTURAL_SCHEMA_KEYS,
    _push_unique,
    _resolve_local_ref,
    _strict_primitive_type,
    strip_dollar_schema,
    upgrade_json_schema_to_202012,
)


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
