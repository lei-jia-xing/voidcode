"""Wire-boundary JSON Schema normalization across native providers."""

from __future__ import annotations

from collections.abc import Mapping

from tests.fixtures.narrowing import as_mapping, as_sequence, at_path
from voidcode.capabilities.providers.native._schema import (
    adapt_schema_for_strict,
    normalize_schema_for_google,
    normalize_schema_for_moonshot,
    try_enforce_strict_schema,
)
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.capabilities.providers.native.google_native import GoogleGenAIProvider
from voidcode.capabilities.providers.native.openai_payload import build_tools
from voidcode.capabilities.providers.native.openai_responses import build_responses_payload
from voidcode.sdk.provider import ProviderMessage, ProviderTurnRequest
from voidcode.sdk.tools import ToolDefinition


def _node(value: object, *keys: str) -> Mapping[str, object]:
    """Follow schema keys with an explicit shape assertion at every level."""
    return as_mapping(at_path(value, *keys))


def test_normalize_schema_for_google_inlines_refs_splits_types_and_spills_constraints() -> None:
    raw = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": {
            "Item": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "pattern": "^[a-z]+$"},
                    "tag": {"anyOf": [{"const": "a"}, {"const": "b"}]},
                },
                "required": ["code"],
                "additionalProperties": False,
            },
            "Recursive": {
                "type": "object",
                "properties": {"next": {"$ref": "#/definitions/Recursive"}},
            },
        },
        "type": "object",
        "properties": {
            "item": {"$ref": "#/definitions/Item"},
            "nullable_count": {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}]},
            "target": {"type": ["string", "array"], "minLength": 2, "items": {"type": "string"}},
            "status_code": {"enum": [200, 404]},
            "node": {"$ref": "#/definitions/Recursive"},
            "empty_obj": {"type": "object"},
            "x": {"type": "string", "x-mcp-header": "X-Foo", "deprecated": True},
        },
        "required": ["item"],
        "additionalProperties": False,
    }

    normalized = normalize_schema_for_google(raw)

    assert "$schema" not in normalized
    assert "$defs" not in normalized
    assert "definitions" not in normalized
    assert "additionalProperties" not in normalized
    assert normalized["propertyOrdering"] == ["item", "nullable_count", "target", "status_code", "node", "empty_obj", "x"]

    item = _node(normalized, "properties", "item")
    assert item["type"] == "object"
    assert item["propertyOrdering"] == ["code", "tag"]
    code = _node(item, "properties", "code")
    assert "pattern" not in code
    assert 'pattern: "^[a-z]+$"' in str(code["description"])
    assert _node(item, "properties", "tag") == {"enum": ["a", "b"], "type": "string"}

    nullable_count = _node(normalized, "properties", "nullable_count")
    assert nullable_count["type"] == "integer"
    assert nullable_count["nullable"] is True
    assert "minimum: 1" in str(nullable_count["description"])

    target = _node(normalized, "properties", "target")
    branches = [as_mapping(branch) for branch in as_sequence(target["anyOf"])]
    assert [branch["type"] for branch in branches] == ["string", "array"]
    assert "items" in branches[1]
    assert "items" not in branches[0]

    # Google rejects non-string enums, so enum is omitted while type remains inferred/absent cleanly.
    assert "enum" not in _node(normalized, "properties", "status_code")
    assert _node(normalized, "properties", "empty_obj") == {"type": "object", "properties": {}}
    assert _node(normalized, "properties", "x") == {"type": "string"}


def test_normalize_schema_for_moonshot_mfjs_semantics() -> None:
    raw = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"Mode": {"const": "fast"}},
        "type": "object",
        "properties": {
            "mode": {"$ref": "#/$defs/Mode"},
            "choice": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            "optional_name": {"type": ["string", "null"], "minLength": 1, "default": "anon"},
            "tuple_vals": {"type": "array", "prefixItems": [{"type": "string"}]},
            "bool_enum": {"enum": [True, False]},
            "any_schema": False,
        },
        "additionalProperties": False,
    }

    mfjs = normalize_schema_for_moonshot(raw)

    assert mfjs["additionalProperties"] is False
    props = _node(mfjs, "properties")
    assert props["mode"] == {"enum": ["fast"], "type": "string"}
    assert props["choice"] == {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    optional_name = _node(props, "optional_name")
    assert optional_name["type"] == "string"
    assert "nullable" not in optional_name
    assert optional_name["default"] == "anon"
    assert "minLength: 1" in str(optional_name["description"])
    assert "prefixItems" not in _node(props, "tuple_vals")
    bool_enum = _node(props, "bool_enum")
    assert "enum" not in bool_enum
    assert bool_enum["type"] == "boolean"
    assert props["any_schema"] == {}


def test_try_enforce_strict_schema_closes_objects_and_degrades_open_maps() -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "encoding": {"type": "string", "description": "Text encoding", "default": "utf-8"},
        },
        "required": ["path"],
    }

    strict_schema, ok = try_enforce_strict_schema(schema)
    assert ok is True
    assert strict_schema["additionalProperties"] is False
    assert strict_schema["required"] == ["path", "encoding"]
    assert "minLength" not in _node(strict_schema, "properties", "path")
    encoding = _node(strict_schema, "properties", "encoding")
    assert encoding["description"] == "Text encoding (default: utf-8)"
    assert encoding["anyOf"] == [{"type": "string"}, {"type": "null"}]

    open_map = {
        "type": "object",
        "properties": {"env": {"type": "object", "additionalProperties": {"type": "string"}}},
    }
    degraded, degraded_ok = try_enforce_strict_schema(open_map)
    assert degraded_ok is False
    assert _node(degraded, "properties", "env")["additionalProperties"] == {"type": "string"}

    passthrough, non_strict = adapt_schema_for_strict(schema, strict=False)
    assert non_strict is False
    assert "$schema" not in passthrough


def test_wire_adapters_apply_provider_specific_tool_schema_normalization() -> None:
    tool = ToolDefinition(
        name="read_file",
        description="Read a file",
        input_schema={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"path": {"type": "string", "minLength": 1}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    req = ProviderTurnRequest(
        messages=(ProviderMessage("user", "hi"),),
        available_tools=(tool,),
        provider_name="openai",
        model_name="gpt-4o",
    )

    openai_tools = build_tools(req, provider_name="openai", model_name="gpt-4o")
    openai_function = _node(openai_tools[0], "function")
    assert openai_function["strict"] is True
    assert "minLength" not in _node(openai_function, "parameters", "properties", "path")

    moonshot_tools = build_tools(req, provider_name="moonshot", model_name="kimi-k2.5")
    moonshot_function = _node(moonshot_tools[0], "function")
    assert "strict" not in moonshot_function
    assert "minLength: 1" in str(_node(moonshot_function, "parameters", "properties", "path")["description"])

    responses_payload = build_responses_payload(
        req,
        provider_name="openai",
        model_name="gpt-4o",
        extra_request_headers={},
        stream=False,
    )
    assert as_mapping(as_sequence(responses_payload["tools"])[0])["strict"] is True

    anthropic_payload = AnthropicMessagesProvider()._payload(
        ProviderTurnRequest(
            messages=(ProviderMessage("user", "hi"),),
            available_tools=(tool,),
            provider_name="anthropic",
            model_name="claude-sonnet-4-5",
        ),
        stream=False,
    )
    anthropic_tool = as_mapping(as_sequence(anthropic_payload["tools"])[0])
    assert "$schema" not in as_mapping(anthropic_tool["input_schema"])

    google_config = GoogleGenAIProvider()._config(
        ProviderTurnRequest(
            messages=(ProviderMessage("user", "hi"),),
            available_tools=(tool,),
            provider_name="google",
            model_name="gemini-2.5-flash",
        ),
        system=None,
    )
    from google.genai import types as genai_types

    tools = google_config.tools
    assert tools
    google_tool = tools[0]
    assert isinstance(google_tool, genai_types.Tool), google_tool
    declarations = google_tool.function_declarations
    assert declarations
    decl_schema = declarations[0].parameters_json_schema
    assert decl_schema is not None
    assert "additionalProperties" not in decl_schema
    assert "minLength: 1" in str(_node(decl_schema, "properties", "path")["description"])


def test_top_level_combinator_schemas_flatten_across_all_native_providers() -> None:
    forbidden = {"oneOf", "anyOf", "allOf", "enum", "const", "not", "$ref", "discriminator"}
    union_tool = ToolDefinition(
        name="multi_edit",
        description="Union schema tool",
        input_schema={
            "type": "object",
            "$defs": {
                "Item": {"type": "object", "properties": {"v": {"type": "string"}}, "required": ["v"], "additionalProperties": False},
                "Single": {
                    "type": "object",
                    "properties": {"op": {"const": "single"}, "path": {"type": "string"}, "text": {"type": "string"}},
                    "required": ["op", "path", "text"],
                    "additionalProperties": False,
                },
                "Batch": {
                    "type": "object",
                    "properties": {
                        "op": {"const": "batch"},
                        "path": {"type": "string"},
                        "items": {"type": "array", "items": {"$ref": "#/$defs/Item"}},
                    },
                    "required": ["op", "path", "items"],
                    "additionalProperties": False,
                },
            },
            "discriminator": {"propertyName": "op"},
            "oneOf": [{"$ref": "#/$defs/Single"}, {"$ref": "#/$defs/Batch"}],
        },
    )
    conditional_tool = ToolDefinition(
        name="conditional_op",
        description="allOf if/then tool",
        input_schema={
            "type": "object",
            "properties": {"op": {"type": "string", "enum": ["start", "view"]}, "task": {"type": "string"}},
            "required": ["op"],
            "additionalProperties": False,
            "allOf": [{"if": {"properties": {"op": {"const": "start"}}}, "then": {"required": ["task"]}}],
        },
    )
    tools = (union_tool, conditional_tool)

    # OpenAI Chat (strict-capable model) + OpenAI-compatible (deepseek) + Moonshot
    for provider_name, model_name in (("openai", "gpt-4o"), ("deepseek", "deepseek-chat"), ("moonshot", "kimi-k2.5")):
        req = ProviderTurnRequest(
            messages=(ProviderMessage("user", "hi"),), available_tools=tools, provider_name=provider_name, model_name=model_name
        )
        built = build_tools(req, provider_name=provider_name, model_name=model_name)
        for entry in built:
            fn = _node(entry, "function")
            assert "strict" not in fn
            params = _node(fn, "parameters")
            assert params["type"] == "object"
            assert not (forbidden & set(params))
        multi = _node(built[0], "function", "parameters")
        assert _node(multi, "properties", "op") == {"type": "string", "enum": ["single", "batch"]}
        assert multi["required"] == ["op", "path"]
        if "$defs" in multi:
            assert sorted(_node(multi, "$defs")) == ["Item"]

    # OpenAI Responses (strict-capable model)
    resp_req = ProviderTurnRequest(messages=(ProviderMessage("user", "hi"),), available_tools=tools, provider_name="openai", model_name="gpt-4o")
    resp_payload = build_responses_payload(resp_req, provider_name="openai", model_name="gpt-4o", extra_request_headers={}, stream=True, store=False)
    for raw_tool in as_sequence(resp_payload["tools"]):
        tool_obj = as_mapping(raw_tool)
        assert "strict" not in tool_obj
        params = _node(tool_obj, "parameters")
        assert params["type"] == "object"
        assert not (forbidden & set(params))
    resp_multi = _node(as_sequence(resp_payload["tools"])[0], "parameters")
    assert _node(resp_multi, "properties", "op") == {"type": "string", "enum": ["single", "batch"]}
    assert resp_multi["required"] == ["op", "path"]
    assert sorted(_node(resp_multi, "$defs")) == ["Item"]
    assert "Mutually exclusive argument shapes" in str(resp_multi["description"])
    assert "op='single'" in str(resp_multi["description"]) and "op='batch'" in str(resp_multi["description"])

    # Anthropic Messages
    anth_payload = AnthropicMessagesProvider()._payload(
        ProviderTurnRequest(
            messages=(ProviderMessage("user", "hi"),), available_tools=tools, provider_name="anthropic", model_name="claude-sonnet-4-5"
        ),
        stream=False,
    )
    for raw_tool in as_sequence(anth_payload["tools"]):
        params = _node(raw_tool, "input_schema")
        assert params["type"] == "object"
        assert not (forbidden & set(params))
    assert _node(as_sequence(anth_payload["tools"])[0], "input_schema", "properties", "op") == {"type": "string", "enum": ["single", "batch"]}

    # Google Gemini / Vertex
    google_cfg = GoogleGenAIProvider()._config(
        ProviderTurnRequest(messages=(ProviderMessage("user", "hi"),), available_tools=tools, provider_name="google", model_name="gemini-2.5-flash"),
        system=None,
    )
    assert google_cfg.tools and google_cfg.tools[0].function_declarations
    for decl in google_cfg.tools[0].function_declarations:
        params = as_mapping(decl.parameters_json_schema)
        assert params["type"] == "object"
        assert not (forbidden & set(params))
    google_multi = as_mapping(google_cfg.tools[0].function_declarations[0].parameters_json_schema)
    assert _node(google_multi, "properties", "op") == {"type": "string", "enum": ["single", "batch"]}
    assert google_multi["required"] == ["op", "path"]
