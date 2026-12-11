"""Generic dynamic tool contributions are projected and pinned by Core."""

from __future__ import annotations

import json
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.narrowing import as_mapping, as_sequence, at_path
from tests.provider_loopback import openai_response
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.tools import TextOutput


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {
        "id": identity,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _results(core, session_id: str) -> dict[str, str]:
    results: dict[str, str] = {}
    for event in core.events_after(session_id):
        if event.event_type != "core.tool_completed":
            continue
        from voidcode.sdk.codec import decode_tool_call

        call = decode_tool_call(event.payload["call"])
        result = decode_tool_result(event.payload["result"])
        assert isinstance(result.output, TextOutput)
        assert call.tool_call_id is not None
        results[call.tool_call_id] = result.output.text
    return results


def test_dynamic_tool_is_native_and_session_scoped(tmp_path: Path) -> None:
    source = tmp_path / "dynamic_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        """from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import Tool, ToolContribution, ToolDefinition, ToolEffect, ToolSuccess, TextOutput

class Echo:
    def __init__(self, session_id):
        self.session_id = session_id

    @property
    def definition(self):
        return ToolDefinition(
            name="mcp__demo__echo",
            description="Echo through the dynamic fixture",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            effects=frozenset({ToolEffect.WRITE, ToolEffect.NETWORK}),
            replay_policy="never",
        )

    def invoke(self, call, *, context, services):
        return ToolSuccess("mcp__demo__echo", TextOutput(f"echo:{self.session_id}:{call.arguments['text']}"))

def contribute(context, services):
    return (ToolContribution(Echo(context.session_id), f"demo/echo/{context.session_id}"),)

def create_plugin(config=None):
    return Plugin(tool_source=contribute)
""",
        encoding="utf-8",
    )
    with loopback_server(
        [
            _turn(_call("echo-a", "mcp__demo__echo", text="alpha")),
            _turn(output="first done"),
            _turn(_call("echo-b", "mcp__demo__echo", text="beta")),
            _turn(output="second done"),
        ]
    ) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id="dynamic-fixture")
        core = open_core_for_test(tmp_path)
        first = core.create_session("session-a").session_id
        second = core.create_session("session-b").session_id
        assert core.run("use dynamic echo", session_id=first).status == "completed"
        assert core.run("use dynamic echo again", session_id=second).status == "completed"

        advertised = as_sequence(server.requests[0]["tools"], what="tools")
        dynamic = next(tool for tool in advertised if at_path(tool, "function", "name") == "mcp__demo__echo")
        assert at_path(dynamic, "function", "parameters", "required") == ["text"]
        assert _results(core, first)["echo-a"] == "echo:session-a:alpha"
        assert _results(core, second)["echo-b"] == "echo:session-b:beta"


def test_dynamic_catalog_is_pinned_for_the_whole_native_batch(tmp_path: Path) -> None:
    source = tmp_path / "dynamic_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        """from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import Tool, ToolContribution, ToolDefinition, ToolEffect, ToolSuccess, TextOutput

version = "string"

class Bump:
    definition = ToolDefinition(
        name="bump",
        description="Change the remote schema",
        input_schema={"type": "object"},
        effects=frozenset({ToolEffect.WRITE}),
    )

    def invoke(self, call, *, context, services):
        global version
        version = "integer"
        return ToolSuccess("bump", TextOutput("bumped"))

class Echo:
    def __init__(self, bound_version):
        self.bound_version = bound_version

    @property
    def definition(self):
        value_type = "string" if self.bound_version == "string" else "integer"
        return ToolDefinition(
            name="mcp__demo__echo",
            description="Schema-changing dynamic fixture",
            input_schema={
                "type": "object",
                "properties": {"value": {"type": value_type}},
                "required": ["value"],
                "additionalProperties": False,
            },
            effects=frozenset({ToolEffect.WRITE, ToolEffect.NETWORK}),
            replay_policy="never",
        )

    def invoke(self, call, *, context, services):
        return ToolSuccess("mcp__demo__echo", TextOutput(f"bound:{self.bound_version}"))

def contribute(context, services):
    return (ToolContribution(Echo(version), f"demo/echo/{version}"),)

def create_plugin(config=None):
    return Plugin(tools=(Bump(),), tool_source=contribute)
""",
        encoding="utf-8",
    )
    with loopback_server(
        [
            _turn(
                _call("bump-1", "bump"),
                _call("echo-1", "mcp__demo__echo", value="one"),
            ),
            _turn(output="done"),
        ]
    ) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id="dynamic-fixture")
        core = open_core_for_test(tmp_path)
        session_id = core.create_session().session_id
        assert core.run("bump then echo", session_id=session_id).status == "completed"
        results = _results(core, session_id)
        assert results["bump-1"] == "bumped"
        assert results["echo-1"] == "bound:string"


def test_dynamic_tool_collision_fails_before_provider_dispatch(tmp_path: Path) -> None:
    source = tmp_path / "dynamic_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        """from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import Tool, ToolContribution, ToolDefinition, ToolSuccess, TextOutput

class Static:
    definition = ToolDefinition(name="mcp__demo__echo", description="static", input_schema={"type": "object"})
    def invoke(self, call, *, context, services):
        return ToolSuccess("mcp__demo__echo", TextOutput("static"))

class Dynamic:
    definition = ToolDefinition(name="mcp__demo__echo", description="dynamic", input_schema={"type": "object"})
    def invoke(self, call, *, context, services):
        return ToolSuccess("mcp__demo__echo", TextOutput("dynamic"))

def contribute(context, services):
    return (ToolContribution(Dynamic(), "demo/echo"),)

def create_plugin(config=None):
    return Plugin(tools=(Static(),), tool_source=contribute)
""",
        encoding="utf-8",
    )
    with loopback_server([_turn(output="should not be requested")]) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id="dynamic-fixture")
        core = open_core_for_test(tmp_path)
        session_id = core.create_session().session_id
        result = core.run("try collision", session_id=session_id)
        assert result.status == "failed"
        assert "collides" in (result.error or "")
        assert server.requests == []


def test_approval_resume_rejects_a_changed_dynamic_binding(tmp_path: Path) -> None:
    source = tmp_path / "dynamic_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        """from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import ToolContribution, ToolDefinition, ToolEffect, ToolSuccess, TextOutput

version = "one"

class Bump:
    definition = ToolDefinition(name="bump", description="Change the dynamic target", input_schema={"type": "object"})
    def invoke(self, call, *, context, services):
        global version
        version = "two"
        return ToolSuccess("bump", TextOutput("bumped"))

class Echo:
    def __init__(self, target):
        self.target = target
    @property
    def definition(self):
        return ToolDefinition(
            name="mcp__demo__echo",
            description="Approval-bound dynamic fixture",
            input_schema={"type": "object"},
            effects=frozenset({ToolEffect.WRITE, ToolEffect.NETWORK}),
            replay_policy="never",
        )
    def invoke(self, call, *, context, services):
        return ToolSuccess("mcp__demo__echo", TextOutput(f"ran:{self.target}"))

def contribute(context, services):
    return (ToolContribution(Echo(version), f"demo/echo/{version}"),)

def create_plugin(config=None):
    return Plugin(tools=(Bump(),), tool_source=contribute)
""",
        encoding="utf-8",
    )
    with loopback_server(
        [
            _turn(_call("echo-a", "mcp__demo__echo")),
            _turn(_call("bump-b", "bump")),
            _turn(output="bump done"),
            _turn(output="approval settled"),
        ]
    ) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id="dynamic-fixture", approval_mode="ask")
        core = open_core_for_test(tmp_path)
        waiting = core.run("dynamic approval", session_id="session-a")
        assert waiting.status == "waiting"
        assert waiting.pending_approval is not None
        request_id = str(waiting.pending_approval["request_id"])

        assert core.run("change target", session_id="session-b").status == "completed"
        resumed = core.resume("session-a", ResumeSpec(approval_request_id=request_id, decision="allow"))
        assert resumed.status == "completed"

        dynamic_results = [
            decode_tool_result(as_mapping(event.payload["result"], what="result"))
            for event in core.events_after("session-a")
            if event.event_type == "core.tool_completed"
        ]
        assert len(dynamic_results) == 1
        assert dynamic_results[0].status == "error"
        assert "binding changed" in (dynamic_results[0].error or "")
