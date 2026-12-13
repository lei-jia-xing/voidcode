"""Self-bootstrap: an agent-written plugin admitted live, and cross-version state migration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, open_core_for_test
from tests.fixtures.reload_plugin import SERVICES_TOOL, write_reload_plugin
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.events import EventType
from voidcode.core.storage.store import SqliteStore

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


def test_manual_example_runs_from_the_model_visible_text(tmp_path: Path) -> None:
    replies: list[dict[str, object]] = []
    with loopback_server(replies) as server:
        _write_config(tmp_path / "workspace", server, bundled_plugin_config("providers", "files"))
        core = open_core_for_test(tmp_path)
        core.create_session("manual")

        def use(tool: str, **arguments: object) -> str:
            identifier = f"manual-{len(server.requests)}"
            replies.extend((_turn(_call(identifier, tool, **arguments)), _turn(output="done")))
            assert core.run(f"Use {tool}", session_id="manual").status == "completed"
            messages = server.requests[-1]["messages"]
            assert isinstance(messages, list)
            report = next(message for message in reversed(messages) if message["role"] == "tool")
            projection = json.loads(report["content"])
            assert projection["status"] == "ok", projection
            text = projection["text"]
            assert isinstance(text, str)
            return text

        home = use("read", path="info://")
        assert "info://plugin" in home and "tool://" in home
        manual = use("read", path="info://plugin")
        source = manual.split("```python\n", 1)[1].split("```", 1)[0]
        assert "loopback-secret" not in use("read", path="info://config")
        initial = core.revision_id
        use("write", path=".voidcode/plugins/hello/__init__.py", content=source)
        use("reload")
        assert core.revision_id != initial
        listing = use("glob", path="tool://", pattern="hel*")
        assert "tool://write" not in listing
        uri = next(line for line in listing.splitlines() if line == "tool://hello")
        detail = use("read", path=uri)
        assert "owner: hello" in detail and "input_schema" in detail
        assert "Hello from the workspace." in use("hello")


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


_HELLO_V1 = """
import json

from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class HelloAdd:
    definition = ToolDefinition(
        name="hello_add",
        description="Add delta to this session's hello counter.",
        input_schema={
            "type": "object",
            "properties": {"delta": {"type": "integer"}},
            "required": ["delta"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.SESSION}),
    )

    def invoke(self, call, *, context, services):
        _ = context
        state, version = services.get_state("session")
        count = int((state or {}).get("count", 0)) + int(call.arguments["delta"])
        services.replace_state({"count": count}, expected_version=version, scope="session")
        return ToolSuccess(call.tool_name, TextOutput(json.dumps({"count": count})))


def create_plugin(config):
    _ = config
    return Plugin(
        tools=(HelloAdd(),),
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

_HELLO_V2 = """
import json

from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


def _migrate(payload):
    return {"total": int(payload.get("count", 0)), "label": "hello"}


def _prepare_deactivate(state, scope, scope_key, tip_sequence):
    _ = (scope, scope_key, tip_sequence)
    return {**dict(state), "archived": True}


class HelloAdd:
    definition = ToolDefinition(
        name="hello_add",
        description="Add delta to this session's hello counter.",
        input_schema={
            "type": "object",
            "properties": {"delta": {"type": "integer"}},
            "required": ["delta"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.SESSION}),
    )

    def invoke(self, call, *, context, services):
        _ = context
        state, version = services.get_state("session")
        total = int((state or {}).get("total", 0)) + int(call.arguments["delta"])
        services.replace_state({"total": total, "label": "hello"}, expected_version=version, scope="session")
        return ToolSuccess(call.tool_name, TextOutput(json.dumps({"total": total, "label": "hello"})))


def create_plugin(config):
    _ = config
    return Plugin(
        tools=(HelloAdd(),),
        state=StateSchema(
            version=2,
            schema={
                "type": "object",
                "properties": {
                    "total": {"type": "integer"},
                    "label": {"type": "string"},
                    "archived": {"type": "boolean"},
                },
                "required": ["total", "label"],
                "additionalProperties": False,
            },
        ),
        migrate_state=_migrate,
        prepare_deactivate=_prepare_deactivate,
    )
"""

_HELLO_BROKEN = "def broken(:\n    pass\n"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _advertised_tool_names(request: Mapping[str, object]) -> set[str]:
    tools = request.get("tools")
    assert isinstance(tools, list)
    names: set[str] = set()
    for tool in tools:
        assert isinstance(tool, dict)
        function = tool.get("function")
        assert isinstance(function, dict)
        names.add(str(function["name"]))
    return names


def test_agent_self_bootstrap_full_lifecycle_discovered_plugin(tmp_path: Path) -> None:
    """The whole loop through the agent-native path: discover, reload, use, migrate,
    refuse a broken rewrite without losing the live generation, then disable."""
    workspace = tmp_path / "workspace"
    plugin_file = workspace / ".voidcode" / "plugins" / "hello-counter" / "__init__.py"
    config_file = workspace / "voidcode.toml"
    replies: list[dict[str, object]] = []
    with loopback_server(replies) as server:
        _write_config(workspace, server, bundled_plugin_config("providers", "files"))
        core = open_core_for_test(tmp_path)
        core.create_session("s")
        revision0 = core.revision_id

        replies += [
            _turn(_call("w1", "write", path=".voidcode/plugins/hello-counter/__init__.py", content=_HELLO_V1)),
            _turn(_call("r1", "reload", reason="admit hello-counter")),
            _turn(output="v1 admitted"),
        ]
        assert core.run("write and admit the hello plugin", session_id="s").status == "completed"

        replies += [
            _turn(_call("a1", "hello_add", delta=2)),
            _turn(_call("a2", "hello_add", delta=3)),
            _turn(output="counted"),
        ]
        assert core.run("use the hello plugin", session_id="s").status == "completed"
        assert _tool_result(core, "s", "hello_add") == {"count": 5}
        revision_v1 = core.revision_id
        assert revision_v1 != revision0

        replies += [
            _turn(
                _call(
                    "w2",
                    "write",
                    path=".voidcode/plugins/hello-counter/__init__.py",
                    content=_HELLO_V2,
                    expectedHash=_sha256(plugin_file),
                )
            ),
            _turn(_call("r2", "reload", reason="upgrade hello-counter state")),
            _turn(output="v2 admitted"),
        ]
        assert core.run("upgrade the hello plugin", session_id="s").status == "completed"

        replies += [_turn(_call("a3", "hello_add", delta=1)), _turn(output="migrated")]
        assert core.run("read migrated state", session_id="s").status == "completed"
        assert _tool_result(core, "s", "hello_add") == {"total": 6, "label": "hello"}
        revision_v2 = core.revision_id
        assert revision_v2 != revision_v1

        replies += [
            _turn(
                _call(
                    "w3",
                    "write",
                    path=".voidcode/plugins/hello-counter/__init__.py",
                    content=_HELLO_BROKEN,
                    expectedHash=_sha256(plugin_file),
                )
            ),
            _turn(_call("r3", "reload", reason="admit broken rewrite")),
            _turn(output="broken rewrite refused"),
        ]
        assert core.run("break the hello plugin", session_id="s").status == "completed"

        replies += [_turn(_call("a4", "hello_add", delta=1)), _turn(output="still alive")]
        assert core.run("confirm old generation survives", session_id="s").status == "completed"
        assert _tool_result(core, "s", "hello_add") == {"total": 7, "label": "hello"}
        assert core.revision_id == revision_v2
        refused = [event for event in core.events_after("s") if event.event_type == EventType.ACTIVATION_FAILED]
        assert refused and refused[-1].payload.get("error")

        disabled_config = {
            "schema_version": 1,
            "model": {"model": "endpoint/exact-model"},
            "policy": {"approval_mode": "yolo", "read_only": False},
            "providers": {
                "endpoint": {
                    "api_key": "loopback-secret-not-for-storage",
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                }
            },
            "plugins": {**bundled_plugin_config("providers", "files"), "hello-counter": {"enabled": False}},
        }
        replies += [
            _turn(
                _call(
                    "w4",
                    "write",
                    path="voidcode.toml",
                    content=dumps_toml(disabled_config),
                    expectedHash=_sha256(config_file),
                )
            ),
            _turn(_call("r4", "reload", reason="disable hello-counter")),
            _turn(output="disabled"),
        ]
        assert core.run("disable the hello plugin", session_id="s").status == "completed"

        replies += [_turn(_call("a5", "hello_add", delta=1)), _turn(output="gone")]
        assert core.run("confirm the tool is gone", session_id="s").status == "completed"
        assert core.revision_id != revision_v2
        assert "hello_add" not in _advertised_tool_names(server.requests[-1])

    with SqliteStore(tmp_path / "state" / "voidcode.db") as store:
        rows = [row for row in store.plugin_state_rows("session", "s") if row.owner == "hello-counter"]
        assert len(rows) == 1
        assert rows[0].schema_version == 2
        assert rows[0].payload == {"total": 7, "label": "hello", "archived": True}
