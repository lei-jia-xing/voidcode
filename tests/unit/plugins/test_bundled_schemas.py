"""Validate bundled plugin tool, command, and state schemas in tests instead of on every startup."""

from __future__ import annotations

import importlib

from voidcode.bootstrap import bundled_sources
from voidcode.sdk._schema_cache import check_draft202012_schema
from voidcode.sdk.commands import PydanticCommand
from voidcode.sdk.json_values import json_wire_object


def test_bundled_plugin_schemas_are_valid_draft202012() -> None:
    for plugin_id in sorted(bundled_sources()):
        module = importlib.import_module(f"voidcode.plugins.{plugin_id.replace('-', '_')}")
        plugin = module.create_plugin({})
        if plugin.state is not None and plugin.state.schema is not None:
            check_draft202012_schema(json_wire_object(plugin.state.schema))
        for tool in plugin.tools:
            definition = tool.definition
            if definition.input_schema:
                check_draft202012_schema(json_wire_object(definition.input_schema))
            if definition.output_schema:
                check_draft202012_schema(json_wire_object(definition.output_schema))
        for command in plugin.commands:
            schema = command.argument_schema() if isinstance(command, PydanticCommand) else command.definition.argument_schema
            if schema:
                check_draft202012_schema(json_wire_object(schema))
