"""End-to-end deferred loading through the existing tool:// documentation read."""

from __future__ import annotations

import json
from pathlib import Path

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, open_core_for_test
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml

PLUGIN_ID = "deferred-fixture"

_PLUGIN_SOURCE = '''"""Fixture: one deferred probe tool loaded via tool:// documentation."""

from __future__ import annotations

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class _Probe:
    definition = ToolDefinition(
        name="probe_tool",
        description="Probe with a word.",
        input_schema={
            "type": "object",
            "properties": {"word": {"type": "string"}},
            "required": ["word"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.READ}),
        deferred=True,
    )

    def invoke(self, call, *, context, services):
        _ = context, services
        return ToolSuccess(call.tool_name, TextOutput(f"probe:{call.arguments['word']}"))


def create_plugin(config=None):
    _ = config
    return Plugin(tools=(_Probe(),))
'''


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _advertised(server: OpenAILoopbackServer, request_index: int, tool_name: str) -> dict[str, object]:
    request = as_mapping(server.requests[request_index], what="request")
    tools = as_sequence(request.get("tools"), what="tools")
    for entry in tools:
        tool = as_mapping(entry, what="tool")
        function = as_mapping(tool.get("function", tool), what="function")
        if function.get("name") == tool_name:
            return function
    raise AssertionError(f"tool {tool_name!r} not advertised in request {request_index}")


def test_deferred_definition_loads_via_tool_documentation_read(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "__init__.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
    replies = [
        _turn(_call("c1", "read", path="tool://probe_tool")),
        _turn(_call("c2", "probe_tool", word="loaded")),
        _turn(output="done"),
    ]
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        config = {
            "schema_version": 1,
            "model": {"model": "endpoint/exact-model"},
            "policy": {"approval_mode": "yolo", "read_only": False},
            "providers": {
                "endpoint": {
                    "api_key": "loopback-secret-not-for-storage",
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                }
            },
            "plugins": {
                **bundled_plugin_config("providers", "files"),
                PLUGIN_ID: {"path": str(source), "enabled": True},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        core = open_core_for_test(tmp_path)
        core.create_session("sess-deferred")
        result = core.run("probe something", session_id="sess-deferred")
        assert result.status == "completed", result.error

        # First dispatch: only the index stub (empty schema, pointer at tool://).
        stub = _advertised(server, 0, "probe_tool")
        assert as_mapping(stub.get("parameters"), what="parameters") == {"type": "object"}
        assert "tool://probe_tool" in str(stub.get("description", ""))

        # After the read, the next dispatch advertises the full definition.
        loaded = _advertised(server, 1, "probe_tool")
        parameters = as_mapping(loaded.get("parameters"), what="parameters")
        properties = as_mapping(parameters.get("properties"), what="properties")
        assert "word" in properties
        assert "tool://probe_tool" not in str(loaded.get("description", ""))

        completed = [e for e in core.events_after("sess-deferred") if e.event_type == "core.tool_completed"]
        assert len(completed) == 2
        assert completed[1].payload["call"]["tool_name"] == "probe_tool"
