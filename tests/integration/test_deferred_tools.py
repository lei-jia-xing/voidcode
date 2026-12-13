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


def test_restricted_child_without_resource_reader_receives_full_deferred_contract(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "__init__.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")

    def _route(payload: dict[str, object], _idx: int) -> dict[str, object]:
        tools = {
            str(as_mapping(as_mapping(entry, what="tool").get("function", entry), what="function").get("name"))
            for entry in as_sequence(payload.get("tools", ()), what="tools")
        }
        msgs = as_sequence(payload.get("messages", ()), what="messages")
        done_ids = {str(as_mapping(msg, what="message").get("tool_call_id")) for msg in msgs if as_mapping(msg, what="message").get("role") == "tool"}
        # Child with probe_tool only (no resource reader): must be able to invoke probe_tool directly.
        if tools == {"probe_tool"}:
            if "child-probe" not in done_ids:
                return _turn(_call("child-probe", "probe_tool", word="scoped"))
            return _turn(output="child-probe-done")
        # Child with both read and probe_tool: reads tool://probe_tool first, then invokes probe_tool.
        if tools == {"read", "probe_tool"}:
            if "child-read-doc" not in done_ids:
                return _turn(_call("child-read-doc", "read", path="tool://probe_tool"))
            if "child-probe-2" not in done_ids:
                return _turn(_call("child-probe-2", "probe_tool", word="via-doc"))
            return _turn(output="child-with-read-done")
        return _turn(output="parent-ready")

    with loopback_server() as server:
        server.before_reply = _route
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
        core.create_session("parent")

        # 1. Restricted child without read: tool:// reader is admitted globally, yet child has no resource reader,
        #    so probe_tool must be advertised with its full schema on the very first request.
        no_reader_child = core.spawn_child("parent", "call probe directly", tool_allowlist=("probe_tool",))
        outcome = core.join_child("parent", no_reader_child, timeout_seconds=10.0)
        assert outcome.status == "completed", outcome.as_payload()
        assert outcome.output == "child-probe-done"

        first_no_reader_req = next(
            idx
            for idx, req in enumerate(server.requests)
            if {
                str(as_mapping(as_mapping(entry, what="tool").get("function", entry), what="function").get("name"))
                for entry in as_sequence(as_mapping(req, what="request").get("tools", ()), what="tools")
            }
            == {"probe_tool"}
        )
        full_def = _advertised(server, first_no_reader_req, "probe_tool")
        full_props = as_mapping(as_mapping(full_def.get("parameters"), what="parameters").get("properties"), what="properties")
        assert "word" in full_props
        assert "tool://probe_tool" not in str(full_def.get("description", ""))

        # 2. Restricted child WITH read still sees the deferred stub until it reads tool://probe_tool.
        with_reader_child = core.spawn_child("parent", "load doc then probe", tool_allowlist=("read", "probe_tool"))
        outcome2 = core.join_child("parent", with_reader_child, timeout_seconds=10.0)
        assert outcome2.status == "completed", outcome2.as_payload()
        assert outcome2.output == "child-with-read-done"

        reader_child_reqs = [
            idx
            for idx, req in enumerate(server.requests)
            if {
                str(as_mapping(as_mapping(entry, what="tool").get("function", entry), what="function").get("name"))
                for entry in as_sequence(as_mapping(req, what="request").get("tools", ()), what="tools")
            }
            == {"read", "probe_tool"}
        ]
        assert len(reader_child_reqs) >= 2
        stub_def = _advertised(server, reader_child_reqs[0], "probe_tool")
        assert as_mapping(stub_def.get("parameters"), what="parameters") == {"type": "object"}
        assert "tool://probe_tool" in str(stub_def.get("description", ""))
        loaded_def = _advertised(server, reader_child_reqs[1], "probe_tool")
        loaded_props = as_mapping(as_mapping(loaded_def.get("parameters"), what="parameters").get("properties"), what="properties")
        assert "word" in loaded_props
