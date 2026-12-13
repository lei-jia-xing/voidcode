"""Google ProtoJSON, Moonshot MFJS, and OpenAI Responses JSON Schema adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from voidcode.sdk.json_values import json_wire_object

from ._schema_common import (
    _JSON_SCHEMA_COMBINERS,
    _SNAKE_TO_CAMEL_RENAMES,
    ALL_TYPE_SPECIFIC_SCHEMA_KEYS,
    GOOGLE_UNSUPPORTED_FIELDS,
    LIFTABLE_TO_DESCRIPTION_FIELDS,
    NON_STRUCTURAL_SCHEMA_KEYS,
    TYPE_SPECIFIC_SCHEMA_KEYS,
    _classify_schema_child,
    _infer_json_type,
    _json_values_equal,
    _parse_local_ref,
    _push_unique,
    _resolve_local_ref,
    dereference_json_schema,
    spill_to_description,
    upgrade_json_schema_to_202012,
)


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
    flatten_top_level_object: bool = False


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
    if options.flatten_top_level_object and isinstance(dereferenced, Mapping):
        dereferenced, _ = flatten_top_level_object_schema(dereferenced)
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
            flatten_top_level_object=True,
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
            flatten_top_level_object=True,
        ),
    )


#: Top-level JSON Schema keywords OpenAI function tools forbid on ``parameters``.
_OPENAI_FORBIDDEN_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"oneOf", "anyOf", "allOf", "enum", "const", "not"})
_LITERAL_ONLY_KEYS: frozenset[str] = frozenset({"type", "const", "enum", "title", "description", "default"})


def _resolve_top_level_ref(node: Mapping[str, object], root: Mapping[str, object]) -> Mapping[str, object]:
    current: Mapping[str, object] = node
    seen: set[str] = set()
    while isinstance((ref := current.get("$ref")), str) and ref not in seen:
        seen.add(ref)
        target = _resolve_local_ref(ref, root)
        if target is None:
            break
        if len(current) > 1:
            merged = dict(target)
            for k, v in current.items():
                if k != "$ref":
                    merged[str(k)] = v
            current = merged
        else:
            current = target
    return current


def _collect_union_branches(
    items: list[object],
    root: Mapping[str, object],
    *,
    seen_ids: set[int] | None = None,
) -> list[Mapping[str, object]]:
    seen = set() if seen_ids is None else seen_ids
    branches: list[Mapping[str, object]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        resolved = _resolve_top_level_ref(item, root)
        obj_id = id(resolved)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        nested = resolved.get("anyOf") if isinstance(resolved.get("anyOf"), list) else resolved.get("oneOf")
        if isinstance(nested, list) and "properties" not in resolved:
            branches.extend(_collect_union_branches(nested, root, seen_ids=seen))
        else:
            branches.append(resolved)
    return branches


def _merge_property_variants(variants: list[object]) -> object:
    unique: list[object] = []
    for variant in variants:
        if not any(_json_values_equal(variant, existing) for existing in unique):
            unique.append(variant)
    if len(unique) == 1:
        return unique[0]

    # Collapse literal const/enum variants (e.g. discriminated op/mode fields) into one enum.
    if all(isinstance(v, Mapping) and ("const" in v or isinstance(v.get("enum"), list)) and set(v).issubset(_LITERAL_ONLY_KEYS) for v in unique):
        values: list[object] = []
        descriptions: list[str] = []
        for variant in unique:
            assert isinstance(variant, Mapping)
            if "const" in variant:
                _push_unique(values, variant["const"])
            elif isinstance((enum_vals := variant.get("enum")), list):
                for item in enum_vals:
                    _push_unique(values, item)
            desc = variant.get("description")
            if isinstance(desc, str) and desc and desc not in descriptions:
                descriptions.append(desc)
        merged_literal: dict[str, object] = {"enum": values}
        inferred_types = [_infer_json_type(v) for v in values]
        if inferred_types and all(t is not None for t in inferred_types) and len(set(inferred_types)) == 1:
            merged_literal["type"] = inferred_types[0]
        if len(descriptions) == 1:
            merged_literal["description"] = descriptions[0]
        return merged_literal

    flattened: list[object] = []
    for variant in unique:
        if isinstance(variant, Mapping) and isinstance(variant.get("anyOf"), list) and set(variant).issubset({"anyOf", "description"}):
            for inner in variant["anyOf"]:
                if not any(_json_values_equal(inner, existing) for existing in flattened):
                    flattened.append(inner)
        else:
            flattened.append(variant)
    return {"anyOf": flattened}


def _prune_unused_defs(schema: dict[str, object]) -> None:
    raw_defs = schema.get("$defs")
    if not isinstance(raw_defs, Mapping):
        return
    referenced: set[str] = set()

    def scan(value: object, *, skip_defs: bool) -> None:
        if isinstance(value, list):
            for entry in value:
                scan(entry, skip_defs=False)
            return
        if not isinstance(value, Mapping):
            return
        ref = value.get("$ref")
        if isinstance(ref, str):
            pointer = _parse_local_ref(ref)
            if pointer and len(pointer) >= 2 and pointer[0] == "$defs" and pointer[1] not in referenced:
                referenced.add(pointer[1])
                target = raw_defs.get(pointer[1])
                if target is not None:
                    scan(target, skip_defs=False)
        for key, entry in value.items():
            if skip_defs and key == "$defs":
                continue
            scan(entry, skip_defs=False)

    scan(schema, skip_defs=True)
    if referenced:
        schema["$defs"] = {str(name): sub for name, sub in raw_defs.items() if str(name) in referenced}
    else:
        schema.pop("$defs", None)


def _describe_union_branches(object_branches: list[Mapping[str, object]]) -> str:
    """Summarize mutually exclusive flattened union branches so models do not mix keys."""
    if len(object_branches) < 2:
        return ""
    summaries: list[str] = []
    for branch in object_branches:
        raw_props = branch.get("properties")
        props = raw_props if isinstance(raw_props, Mapping) else {}
        raw_req = branch.get("required")
        req_set = {r for r in raw_req if isinstance(r, str)} if isinstance(raw_req, list) else set()
        # Highlight any discriminator const value (e.g. mode='range', op='start').
        tag_parts: list[str] = []
        key_parts: list[str] = []
        for name, sub in props.items():
            key_str = str(name)
            if isinstance(sub, Mapping) and "const" in sub and isinstance(sub["const"], str):
                tag_parts.append(f"{key_str}={sub['const']!r}")
            key_parts.append(key_str if key_str in req_set else f"{key_str}?")
        keys_text = ", ".join(key_parts)
        prefix = f"{', '.join(tag_parts)}: " if tag_parts else ""
        summaries.append(f"({prefix}{{{keys_text}}})")
    return "Mutually exclusive argument shapes — pass ONLY keys from one shape (do not mix fields across shapes): " + "; ".join(summaries) + "."


def flatten_top_level_object_schema(schema: Mapping[str, object]) -> tuple[dict[str, object], bool]:
    """Ensure a function tool schema has top-level ``type: "object"`` with no top-level combinators.

    OpenAI rejects function parameter schemas carrying top-level ``oneOf``,
    ``anyOf``, ``allOf``, ``enum``, ``const``, or ``not``. Internal Draft
    2020-12 validation still enforces the full declared schema on arguments.
    Returns ``(normalized_schema, flattened)`` where ``flattened`` is True when
    top-level combinators or refs were collapsed.
    """
    working = dict(schema)
    if not (_OPENAI_FORBIDDEN_TOP_LEVEL_KEYS & working.keys()) and "$ref" not in working:
        return working, False

    resolved_root = _resolve_top_level_ref(working, working)
    if resolved_root is not working:
        merged_root = dict(resolved_root)
        if "$defs" in working and "$defs" not in merged_root:
            merged_root["$defs"] = working["$defs"]
        working = merged_root

    out: dict[str, object] = {
        str(k): v for k, v in working.items() if str(k) not in _OPENAI_FORBIDDEN_TOP_LEVEL_KEYS and str(k) not in {"$ref", "discriminator"}
    }
    prop_variants: dict[str, list[object]] = {}
    if isinstance((existing_props := working.get("properties")), Mapping):
        for prop_name, prop_schema in existing_props.items():
            prop_variants.setdefault(str(prop_name), []).append(prop_schema)

    required: list[str] = []
    if isinstance((existing_req := working.get("required")), list):
        for name in existing_req:
            if isinstance(name, str) and name not in required:
                required.append(name)

    if isinstance((all_of := working.get("allOf")), list):
        for entry in all_of:
            if not isinstance(entry, Mapping):
                continue
            branch = _resolve_top_level_ref(entry, working)
            if "if" in branch:
                continue
            if isinstance((branch_props := branch.get("properties")), Mapping):
                for prop_name, prop_schema in branch_props.items():
                    prop_variants.setdefault(str(prop_name), []).append(prop_schema)
            if isinstance((branch_req := branch.get("required")), list):
                for name in branch_req:
                    if isinstance(name, str) and name not in required:
                        required.append(name)

    raw_union = working.get("anyOf") if isinstance(working.get("anyOf"), list) else working.get("oneOf")
    if isinstance(raw_union, list):
        branches = _collect_union_branches(raw_union, working)
        object_branches = [b for b in branches if isinstance(b.get("properties"), Mapping) or b.get("type") == "object"]
        branch_required_sets: list[list[str]] = []
        all_closed = bool(object_branches)
        for branch in object_branches:
            if isinstance((branch_props := branch.get("properties")), Mapping):
                for prop_name, prop_schema in branch_props.items():
                    prop_variants.setdefault(str(prop_name), []).append(prop_schema)
            raw_branch_req = branch.get("required")
            branch_req = [r for r in raw_branch_req if isinstance(r, str)] if isinstance(raw_branch_req, list) else []
            branch_required_sets.append(branch_req)
            if branch.get("additionalProperties") is not False:
                all_closed = False
        if branch_required_sets:
            common_sets = [set(req) for req in branch_required_sets[1:]]
            for name in branch_required_sets[0]:
                if all(name in other for other in common_sets) and name not in required:
                    required.append(name)
        if "additionalProperties" not in out and all_closed:
            out["additionalProperties"] = False
        branch_hint = _describe_union_branches(object_branches)
        if branch_hint:
            existing_desc = out.get("description")
            out["description"] = f"{existing_desc}\n{branch_hint}" if isinstance(existing_desc, str) and existing_desc else branch_hint

    out["type"] = "object"
    out["properties"] = {name: _merge_property_variants(variants) for name, variants in prop_variants.items()}
    if required:
        out["required"] = required
    else:
        out.pop("required", None)
    _prune_unused_defs(out)
    return out, True


def normalize_schema_for_anthropic(schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a tool schema for Anthropic Messages (top-level object, no combinators)."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    base = dict(upgraded) if isinstance(upgraded, Mapping) else {}
    flattened, _ = flatten_top_level_object_schema(base)
    if "type" not in flattened:
        flattened["type"] = "object"
    return flattened


def normalize_schema_for_openai_chat(schema: Mapping[str, object]) -> tuple[dict[str, object], bool]:
    """Normalize a tool schema for OpenAI Chat Completions and compatible gateways."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    base = dict(upgraded) if isinstance(upgraded, Mapping) else {}
    flattened, was_flattened = flatten_top_level_object_schema(base)
    if "type" not in flattened:
        flattened["type"] = "object"
    return flattened, was_flattened


def normalize_schema_for_openai_responses_checked(schema: Mapping[str, object]) -> tuple[dict[str, object], bool]:
    """Normalize a schema for OpenAI Responses and report whether top-level combinators were flattened."""
    upgraded = upgrade_json_schema_to_202012(json_wire_object(schema))
    normalized = _normalize_responses_node(upgraded, inside_schema_map=False, active=set())
    flattened, was_flattened = flatten_top_level_object_schema(normalized)
    if "type" not in flattened:
        flattened["type"] = "object"
    return flattened, was_flattened


def normalize_schema_for_openai_responses(schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a schema for OpenAI Responses without closing open shapes unless strict."""
    return normalize_schema_for_openai_responses_checked(schema)[0]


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
