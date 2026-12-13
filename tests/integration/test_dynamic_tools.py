"""Generic dynamic tool contributions are projected and pinned by Core."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.narrowing import as_mapping, as_sequence, at_path
from tests.provider_loopback import openai_response
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import TextOutput, ToolCall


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


@pytest.fixture
def echo_plugin(tmp_path: Path) -> Path:
    source = tmp_path / "dynamic_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        """import json
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.resources import ResourceReadRequest, ResourceEnumRequest, ResourceSearchRequest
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

class Inspect:
    definition = ToolDefinition(name="inspect_catalog", description="Inspect the visible tools", effects=frozenset({ToolEffect.READ}))

    def invoke(self, call, *, context, services):
        name = "mcp__demo__echo"
        uri = f"tool://{name}"
        page = services.read_resource(ResourceReadRequest(uri=uri))
        listing = services.enumerate_resource(ResourceEnumRequest(uri="tool://"))
        search = services.search_resource(ResourceSearchRequest(uri="tool://", pattern=name))
        return ToolSuccess(call.tool_name, TextOutput(json.dumps({
            "status": services.tool_definition_status(name),
            "owner": services.tool_owner(name),
            "definition": services.tool_definition(name) is not None,
            "listed": any(tool.name == name for tool in services.list_tools()),
            "page_owner": page.body["owner"] if page else None,
            "enumerated": any(entry.uri == uri for entry in listing.entries),
            "found": any(match.uri == uri for match in search.matches),
        })))

def create_plugin(config=None):
    return Plugin(tools=(Inspect(),), tool_source=contribute)
""",
        encoding="utf-8",
    )
    return source


def test_dynamic_tool_is_native_and_session_scoped(tmp_path: Path, echo_plugin: Path) -> None:
    with loopback_server(
        [
            _turn(_call("echo-a", "mcp__demo__echo", text="alpha")),
            _turn(output="first done"),
            _turn(_call("echo-b", "mcp__demo__echo", text="beta")),
            _turn(output="second done"),
        ]
    ) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, echo_plugin, plugin_id="dynamic-fixture")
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


def test_child_can_be_scoped_to_a_dynamic_tool_and_resolves_its_own_target(tmp_path: Path, echo_plugin: Path) -> None:
    name = "mcp__demo__echo"
    with loopback_server([_turn(_call("echo", name, text="test")), _turn(output="done")]) as server:
        write_loopback_config(tmp_path / "workspace", server, echo_plugin, plugin_id="dynamic-fixture")
        core = open_core_for_test(tmp_path, auto_drain=False)
        parent = core.create_session().session_id
        child = core.spawn_child(parent, "echo", tool_allowlist=(name,))
        assert core.join_child(parent, child, timeout_seconds=15).status == "completed"
        advertised = as_sequence(server.requests[0]["tools"], what="tools")
        assert [at_path(tool, "function", "name") for tool in advertised] == [name]
        assert _results(core, child)["echo"] == f"echo:{child}:test"


@pytest.mark.parametrize("scope", ["normal", "read_only", "child"])
def test_dynamic_tool_discovery_matches_model_visibility(tmp_path: Path, echo_plugin: Path, scope: str) -> None:
    with loopback_server([_turn(_call("inspect", "inspect_catalog")), _turn(output="done")]) as server:
        write_loopback_config(
            tmp_path / "workspace", server, echo_plugin, plugin_id="dynamic-fixture", bundled=("files",), read_only=scope == "read_only"
        )
        core = open_core_for_test(tmp_path, auto_drain=False)
        session = core.create_session().session_id
        if scope == "child":
            child = core.spawn_child(session, "inspect", tool_allowlist=("inspect_catalog", "read"))
            assert core.join_child(session, child, timeout_seconds=15).status == "completed"
            session = child
        else:
            assert core.run("inspect", session_id=session).status == "completed"

        visible = scope == "normal"
        advertised = as_sequence(server.requests[0]["tools"], what="tools")
        assert any(at_path(tool, "function", "name") == "mcp__demo__echo" for tool in advertised) is visible
        assert json.loads(_results(core, session)["inspect"]) == {
            "status": "visible" if visible else "invisible",
            "owner": "dynamic-fixture" if visible else None,
            "definition": visible,
            "listed": visible,
            "page_owner": "dynamic-fixture" if visible else None,
            "enumerated": visible,
            "found": visible,
        }


@pytest.mark.parametrize(("origin", "readonly", "visible"), [(None, False, True), ((), False, False), (None, True, False)])
def test_resource_readers_share_the_callers_catalog_outside_a_model_batch(
    tmp_path: Path, echo_plugin: Path, origin: tuple[str, ...] | None, readonly: bool, visible: bool
) -> None:
    with loopback_server() as server:
        write_loopback_config(tmp_path / "workspace", server, echo_plugin, plugin_id="dynamic-fixture", bundled=("files",))
        core = open_core_for_test(tmp_path, auto_drain=False)
        context = ToolContext(
            core.workspace,
            core.create_session().session_id,
            "run",
            "inspect",
            core.revision_id,
            "plugin",
            origin_visible_tools=origin,
            origin_readonly=readonly,
        )
        runtime = core.plugin_runtime
        with patch.object(runtime, "contribute_tools", wraps=runtime.contribute_tools) as contribute:
            outcome = runtime.invoke(ToolCall("inspect_catalog", {}), context=context, readonly=readonly)
        assert isinstance(outcome.result.output, TextOutput)
        data = json.loads(outcome.result.output.text)
        assert data["status"] == ("visible" if visible else "invisible")
        assert data["page_owner"] == data["owner"] == ("dynamic-fixture" if visible else None)
        assert data["enumerated"] == data["found"] == data["listed"] == data["definition"] == visible
        contribute.assert_called_once()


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
        definition = services.tool_definition("mcp__demo__echo")
        return ToolSuccess("bump", TextOutput(definition.input_schema["properties"]["value"]["type"]))

class Echo:
    def __init__(self, bound_version):
        self.bound_version = bound_version

    @property
    def definition(self):
        value_type = "string" if self.bound_version == "string" else "integer"
        return ToolDefinition(
            name="mcp__demo__echo",
            description="Schema-changing dynamic fixture",
            deferred=True,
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
                _call("docs-1", "read", path="tool://mcp__demo__echo"),
                _call("echo-1", "mcp__demo__echo", value="one"),
            ),
            _turn(_call("docs-2", "read", path="tool://mcp__demo__echo")),
            _turn(output="done"),
        ]
    ) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id="dynamic-fixture", bundled=("files",))
        core = open_core_for_test(tmp_path)
        session_id = core.create_session().session_id
        assert core.run("bump then echo", session_id=session_id).status == "completed"
        results = _results(core, session_id)
        assert results["bump-1"] == "string"
        assert '"type": "string"' in results["docs-1"]
        assert results["echo-1"] == "bound:string"
        assert '"type": "integer"' in results["docs-2"]
        # A read of the old binding cannot expand the new definition.
        schemas = [
            at_path(tool, "function", "parameters")
            for request in server.requests
            for tool in as_sequence(request["tools"], what="tools")
            if at_path(tool, "function", "name") == "mcp__demo__echo"
        ]
        assert schemas[:2] == [{"type": "object"}, {"type": "object"}]
        assert at_path(schemas[2], "properties", "value", "type") == "integer"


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
