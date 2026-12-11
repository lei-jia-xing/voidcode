"""Self-bootstrap: an agent-written plugin admitted live, and cross-version state migration."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, open_core_for_test
from tests.fixtures.reload_plugin import SERVICES_TOOL, write_reload_plugin
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.events import EventType

PLUGIN_ID = "reload-fixture"

_DOGFOOD_PLUGIN = """
import json

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class DogfoodEcho:
    definition = ToolDefinition(
        name="dogfood_echo",
        description="Echo a marker proving this plugin was admitted live.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.READ}),
    )

    def invoke(self, call, *, context, services):
        _ = services
        return ToolSuccess(
            call.tool_name,
            TextOutput(json.dumps({"dogfood": True, "revision": context.revision_id})),
        )


def create_plugin(config):
    _ = config
    return Plugin(tools=(DogfoodEcho(),))
"""

_MIGPROBE_V1 = """
import json

from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class MigWrite:
    definition = ToolDefinition(
        name="migprobe_write",
        description="Store count=41 in owner state.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.WRITE}),
    )

    def invoke(self, call, *, context, services):
        _state, version = services.get_state("session")
        services.replace_state({"count": 41}, expected_version=version, scope="session")
        return ToolSuccess(call.tool_name, TextOutput(json.dumps({"written": True})))


def create_plugin(config):
    _ = config
    return Plugin(
        tools=(MigWrite(),),
        state=StateSchema(
            version=1,
            schema={
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"],
                "additionalProperties": False,
            },
        ),
    )
"""

_MIGPROBE_V2 = """
import json

from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


def _migrate(payload):
    return {**payload, "migrated": True}


class MigRead:
    definition = ToolDefinition(
        name="migprobe_read",
        description="Read owner state back as JSON.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.READ}),
    )

    def invoke(self, call, *, context, services):
        state, _version = services.get_state("session")
        return ToolSuccess(call.tool_name, TextOutput(json.dumps(dict(state or {}), sort_keys=True)))


def create_plugin(config):
    _ = config
    return Plugin(
        tools=(MigRead(),),
        state=StateSchema(
            version=2,
            schema={
                "type": "object",
                "properties": {"count": {"type": "integer"}, "migrated": {"type": "boolean"}},
                "required": ["count", "migrated"],
                "additionalProperties": False,
            },
        ),
        migrate_state=_migrate,
    )
"""


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "s3 reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _tool_result(core: Core, session_id: str, tool_name: str) -> dict[str, object]:
    for event in reversed(core.events_after(session_id)):
        if event.event_type != EventType.TOOL_COMPLETED:
            continue
        call = event.payload.get("call")
        if not isinstance(call, Mapping) or call.get("tool_name") != tool_name:
            continue
        result = event.payload.get("result")
        if isinstance(result, Mapping):
            output = result.get("output")
            if isinstance(output, Mapping) and isinstance(output.get("text"), str):
                parsed = json.loads(str(output["text"]))
                assert isinstance(parsed, dict)
                return parsed
            if result.get("error"):
                raise AssertionError(f"tool {tool_name} failed: {result['error']}")
    raise AssertionError(f"no completed result for {tool_name}")


def _write_config(workspace: Path, server: OpenAILoopbackServer, plugins: dict[str, object]) -> None:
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
        "plugins": plugins,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def test_agent_writes_and_activates_its_own_plugin(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    replies = [
        _turn(_call("write-1", "write", path=".voidcode/plugins/dogfood/__init__.py", content=_DOGFOOD_PLUGIN)),
        _turn(_call("activate-1", SERVICES_TOOL, action="activate", text="add the dogfood plugin")),
        _turn(_call("echo-1", "dogfood_echo")),
        _turn(output="done"),
    ]
    with loopback_server(replies) as server:
        _write_config(
            tmp_path / "workspace",
            server,
            {**bundled_plugin_config("providers", "files"), PLUGIN_ID: {"path": str(source), "enabled": True}},
        )
        core = open_core_for_test(tmp_path)
        initial_revision = core.revision_id
        core.create_session("s")
        assert core.run("bootstrap a helper plugin", session_id="s").status == "completed"

    assert _tool_result(core, "s", SERVICES_TOOL) == {"activation_requested": True}
    echo = _tool_result(core, "s", "dogfood_echo")
    assert echo["dogfood"] is True
    assert echo["revision"] == core.revision_id
    assert core.revision_id != initial_revision


def test_migrate_state_transforms_stored_state_during_activation(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    mig_source = tmp_path / "migprobe"
    mig_source.mkdir(parents=True, exist_ok=True)
    (mig_source / "__init__.py").write_text(_MIGPROBE_V1, encoding="utf-8")
    replies = [
        _turn(_call("write-1", "migprobe_write")),
        _turn(output="stored"),
        _turn(_call("activate-1", SERVICES_TOOL, action="activate", text="upgrade migprobe")),
        _turn(_call("read-1", "migprobe_read")),
        _turn(output="read back"),
    ]
    with loopback_server(replies) as server:
        _write_config(
            tmp_path / "workspace",
            server,
            {
                **bundled_plugin_config("providers", "files"),
                PLUGIN_ID: {"path": str(source), "enabled": True},
                "migprobe": {"path": str(mig_source), "enabled": True},
            },
        )
        core = open_core_for_test(tmp_path)
        core.create_session("s")
        assert core.run("store state", session_id="s").status == "completed"
        assert _tool_result(core, "s", "migprobe_write") == {"written": True}

        # The agent edits its own plugin source to the v2 shape, then activates.
        (mig_source / "__init__.py").write_text(_MIGPROBE_V2, encoding="utf-8")
        assert core.run("upgrade and read back", session_id="s").status == "completed"

    assert _tool_result(core, "s", "migprobe_read") == {"count": 41, "migrated": True}
